/**
 * LR-026: where the browser journeys may point. Loopback only.
 *
 * The journeys sign up, create reports, send email and text, and drive Stripe.
 * Pointed at a real deployment they would write to real accounts. So there is
 * no default host, no credential fallback, and anything that is not this
 * machine's loopback interface is refused before a single test is collected.
 * The isolated stack (scripts/e2e/, LR-026 PR 3) also has no route out at all;
 * this guard is the first wall, not the only one.
 */
const LOOPBACK_HOSTS = new Set(["127.0.0.1", "localhost", "[::1]", "::1"]);

export class UnsafeTargetError extends Error {}

export function loopbackUrl(name: string, value: string | undefined): string {
  if (!value || !value.trim()) {
    throw new UnsafeTargetError(
      `${name} is not set. The journeys run only against the isolated local stack ` +
        `(scripts/e2e/); there is no default host.`,
    );
  }
  let url: URL;
  try {
    url = new URL(value.trim());
  } catch {
    throw new UnsafeTargetError(`${name} is not a URL.`);
  }
  if (url.protocol !== "http:" && url.protocol !== "https:") {
    throw new UnsafeTargetError(`${name} must be http(s).`);
  }
  if (url.username || url.password) {
    throw new UnsafeTargetError(`${name} must not carry credentials.`);
  }
  if (!LOOPBACK_HOSTS.has(url.hostname)) {
    throw new UnsafeTargetError(
      `${name} must point at this machine's loopback interface (127.0.0.1, localhost or ::1), ` +
        `not ${url.hostname}. The journeys write data and must never reach a deployment.`,
    );
  }
  return url.toString().replace(/\/$/, "");
}
