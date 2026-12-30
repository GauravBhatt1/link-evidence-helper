import { lookup } from "node:dns/promises";
import { isIP } from "node:net";

import { BrowserWorkerError, type BrowserSearchTask, type CapturedHlsHeaders } from "./contracts.js";

export const MAX_HLS_MANIFEST_BYTES = 2 * 1024 * 1024;
const HLS_MAGIC_HEADER = "#EXTM3U";
const INSPECTABLE_RESOURCE_TYPES = new Set([
  "document",
  "xhr",
  "fetch",
  "media",
  "other",
  "stylesheet",
  "script",
  "image",
]);

export function isHlsManifestBody(body: string | Buffer | Uint8Array): boolean {
  const sample = typeof body === "string"
    ? body.slice(0, 64)
    : Buffer.from(body.subarray(0, 64)).toString("utf8");
  const normalized = sample.replace(/^\uFEFF/u, "").trimStart();
  return normalized.startsWith(HLS_MAGIC_HEADER);
}

export function shouldInspectForHlsManifest(
  contentType: string,
  resourceType: string,
  status: number,
  contentLengthHeader?: string,
): boolean {
  if (status < 200 || status >= 300) {
    return false;
  }
  const normalizedType = resourceType.trim().toLowerCase();
  if (normalizedType && !INSPECTABLE_RESOURCE_TYPES.has(normalizedType)) {
    return false;
  }
  const length = contentLengthHeader ? Number.parseInt(contentLengthHeader, 10) : Number.NaN;
  if (Number.isFinite(length) && (length < HLS_MAGIC_HEADER.length || length > MAX_HLS_MANIFEST_BYTES)) {
    return false;
  }
  const mediaType = contentType.split(";", 1)[0]?.trim().toLowerCase() ?? "";
  // Disguised playlists commonly use text/html, text/css, application/javascript,
  // image/*, text/plain, application/octet-stream, or omit Content-Type entirely.
  if (!mediaType) return true;
  if (
    mediaType === "application/vnd.apple.mpegurl" ||
    mediaType === "application/x-mpegurl" ||
    mediaType === "audio/mpegurl" ||
    mediaType === "audio/x-mpegurl" ||
    mediaType === "application/octet-stream" ||
    mediaType === "text/plain" ||
    mediaType === "text/html" ||
    mediaType === "text/css" ||
    mediaType.includes("javascript") ||
    mediaType.startsWith("image/")
  ) {
    return true;
  }
  return false;
}

export function extractCapturedHeaders(headers: Record<string, string>): CapturedHlsHeaders {
  const normalized = new Map<string, string>();
  for (const [key, value] of Object.entries(headers)) {
    const cleanKey = key.trim().toLowerCase();
    const cleanVal = value.trim();
    if (!cleanVal || cleanVal.length > 2_048 || /[\r\n\u0000]/u.test(cleanVal)) {
      continue;
    }
    normalized.set(cleanKey, cleanVal);
  }
  const referer = sanitizeHeaderURL(normalized.get("referer"));
  const origin = sanitizeHeaderURL(normalized.get("origin"));
  const userAgent = normalized.get("user-agent");
  return Object.freeze({
    ...(referer ? { referer } : {}),
    ...(origin ? { origin } : {}),
    ...(userAgent ? { userAgent } : {}),
  });
}

export function validateCapturedManifestURL(rawURL: string, policy: PreparedNetworkPolicy): string {
  const parsed = assertAllowedResourceURL(rawURL, policy);
  parsed.hash = "";
  return parsed.toString();
}

function sanitizeHeaderURL(value: string | undefined): string | undefined {
  if (!value) return undefined;
  try {
    const parsed = new URL(value);
    if ((parsed.protocol !== "http:" && parsed.protocol !== "https:") || parsed.username || parsed.password) {
      return undefined;
    }
    return parsed.toString();
  } catch {
    return undefined;
  }
}

export type ResolvedAddress = { readonly address: string; readonly family: 4 | 6 };
export type DNSResolver = (hostname: string) => Promise<readonly ResolvedAddress[]>;

export type PreparedNetworkPolicy = {
  readonly endpointOrigin: string;
  readonly endpointHost: string;
  readonly resourceHosts: ReadonlySet<string>;
  readonly resultHosts: ReadonlySet<string>;
  readonly chromiumArguments: readonly string[];
};

const defaultResolver: DNSResolver = async (hostname) => {
  const addresses = await lookup(hostname, { all: true, verbatim: true });
  return addresses.map(({ address, family }) => ({ address, family: family as 4 | 6 }));
};

export async function prepareNetworkPolicy(
  task: BrowserSearchTask,
  allowPrivate: boolean,
  resolver: DNSResolver = defaultResolver,
): Promise<PreparedNetworkPolicy> {
  const endpoint = new URL(task.endpoint);
  const endpointHost = canonicalHost(endpoint.hostname);
  const resourceHosts = new Set(task.allowedResourceHosts.map(canonicalHost));
  const resultHosts = new Set(task.allowedResultHosts.map(canonicalHost));
  const allApprovedHosts = new Set([...resourceHosts, ...resultHosts]);
  const resolvedByHost = new Map<string, readonly ResolvedAddress[]>();

  for (const host of allApprovedHosts) {
    const literalFamily = isIP(host);
    const addresses = literalFamily
      ? [{ address: host, family: literalFamily as 4 | 6 }]
      : await resolveHost(host, resolver);
    if (!allowPrivate && addresses.some(({ address }) => isUnsafeAddress(address))) {
      throw new BrowserWorkerError("unsafe_endpoint", "An approved browser host resolved to a blocked network address.");
    }
    resolvedByHost.set(host, addresses);
  }

  const mappings: string[] = [];
  for (const host of resourceHosts) {
    if (isIP(host)) continue;
    const addresses = resolvedByHost.get(host);
    if (!addresses?.length) {
      throw new BrowserWorkerError("unsafe_endpoint", "A browser resource host could not be pinned safely.");
    }
    mappings.push(`MAP ${host} ${formatResolverAddress(addresses[0]!.address)}`);
  }

  return Object.freeze({
    endpointOrigin: endpoint.origin,
    endpointHost,
    resourceHosts,
    resultHosts,
    chromiumArguments: Object.freeze([
      "--disable-background-networking",
      "--disable-component-update",
      "--disable-default-apps",
      "--disable-domain-reliability",
      "--disable-features=MediaRouter,OptimizationHints,Translate",
      "--disable-sync",
      "--metrics-recording-only",
      "--no-first-run",
      `--host-resolver-rules=${mappings.join(",")}`,
    ]),
  });
}

export function buildSearchURL(task: BrowserSearchTask): URL {
  const target = new URL(task.endpoint);
  target.searchParams.set(task.queryParameter, task.query);
  return target;
}

export function assertAllowedResourceURL(rawURL: string, policy: PreparedNetworkPolicy): URL {
  return assertAllowedURL(
    rawURL,
    policy.resourceHosts,
    policy.endpointHost,
    policy.endpointOrigin,
    "A browser request was blocked by the resource host policy.",
  );
}

export function normalizeResultURL(rawURL: string, baseURL: URL, policy: PreparedNetworkPolicy): string {
  let resolved: URL;
  try {
    resolved = new URL(rawURL, baseURL);
  } catch {
    throw new BrowserWorkerError("selector_failed", "A browser result contained an invalid URL.");
  }
  assertAllowedURL(
    resolved.toString(),
    policy.resultHosts,
    policy.endpointHost,
    policy.endpointOrigin,
    "A browser result URL was blocked by policy.",
  );
  resolved.hash = "";
  return resolved.toString();
}

export function isUnsafeAddress(address: string): boolean {
  const family = isIP(address);
  if (family === 4) {
    const octets = address.split(".").map(Number);
    if (octets.length !== 4 || octets.some((value) => !Number.isInteger(value) || value < 0 || value > 255)) {
      return true;
    }
    const [a, b, c] = octets as [number, number, number, number];
    return (
      a === 0 ||
      a === 10 ||
      a === 127 ||
      (a === 100 && b >= 64 && b <= 127) ||
      (a === 169 && b === 254) ||
      (a === 172 && b >= 16 && b <= 31) ||
      (a === 192 && b === 0) ||
      (a === 192 && b === 168) ||
      (a === 192 && b === 0 && c === 2) ||
      (a === 198 && (b === 18 || b === 19)) ||
      (a === 198 && b === 51 && c === 100) ||
      (a === 203 && b === 0 && c === 113) ||
      a >= 224
    );
  }
  if (family === 6) {
    const normalized = address.toLowerCase().replace(/^\[|\]$/gu, "");
    if (normalized === "::" || normalized === "::1") return true;
    if (normalized.startsWith("fc") || normalized.startsWith("fd") || normalized.startsWith("ff")) return true;
    const first = Number.parseInt(normalized.split(":", 1)[0] || "0", 16);
    if ((first & 0xffc0) === 0xfe80) return true;
    if (normalized.startsWith("2001:db8:")) return true;
    const mapped = normalized.match(/::ffff:(\d+\.\d+\.\d+\.\d+)$/u)?.[1];
    return mapped ? isUnsafeAddress(mapped) : false;
  }
  return true;
}

function assertAllowedURL(
  rawURL: string,
  allowedHosts: ReadonlySet<string>,
  endpointHost: string,
  endpointOrigin: string,
  message: string,
): URL {
  let parsed: URL;
  try {
    parsed = new URL(rawURL);
  } catch {
    throw new BrowserWorkerError("unsafe_endpoint", message);
  }
  const host = canonicalHost(parsed.hostname);
  const endpointAuthorityAllowed = host === endpointHost && parsed.origin === endpointOrigin;
  const explicitHostAllowed = host !== endpointHost && allowedHosts.has(host) && usesDefaultPort(parsed);
  if (
    (parsed.protocol !== "http:" && parsed.protocol !== "https:") ||
    parsed.username ||
    parsed.password ||
    (!endpointAuthorityAllowed && !explicitHostAllowed)
  ) {
    throw new BrowserWorkerError("unsafe_endpoint", message);
  }
  return parsed;
}

async function resolveHost(host: string, resolver: DNSResolver): Promise<readonly ResolvedAddress[]> {
  let addresses: readonly ResolvedAddress[];
  try {
    addresses = await resolver(host);
  } catch (error) {
    throw new BrowserWorkerError("unsafe_endpoint", "An approved browser host could not be resolved safely.", {
      cause: error,
    });
  }
  if (!addresses.length || addresses.some(({ address, family }) => isIP(address) !== family)) {
    throw new BrowserWorkerError("unsafe_endpoint", "An approved browser host returned invalid DNS data.");
  }
  return addresses;
}

function usesDefaultPort(parsed: URL): boolean {
  return parsed.port === "" ||
    (parsed.protocol === "http:" && parsed.port === "80") ||
    (parsed.protocol === "https:" && parsed.port === "443");
}

function canonicalHost(value: string): string {
  return value.trim().toLowerCase().replace(/\.$/u, "").replace(/^\[|\]$/gu, "");
}

function formatResolverAddress(address: string): string {
  return isIP(address) === 6 ? `[${address}]` : address;
}
