// LR-026 §4: read what the vendor doubles received (scripts/e2e/fake_vendors.py).
import { expect, type APIRequestContext } from "@playwright/test";

export type Message = {
  seq: number; vendor: "sendgrid" | "twilio" | "simplyrets" | "unserved";
  to: string[] | string | null; subject?: string | null; html?: string | null; text?: string | null;
  body?: string | null; path?: string; query?: Record<string, string | string[]>;
};

const inboxUrl = (): string => {
  const url = process.env.E2E_INBOX_URL;
  if (!url) throw new Error("E2E_INBOX_URL is not set: run the journeys through scripts/e2e/stack.py");
  return url;
};

export async function resetInbox(request: APIRequestContext): Promise<void> {
  expect((await request.post(`${inboxUrl()}/__inbox/reset`)).status()).toBe(204);
}

const addressedTo = (m: Message, to: string) =>
  Array.isArray(m.to) ? m.to.includes(to) : m.to === to;

/**
 * Wait until exactly `count` matching messages have arrived (bounded), then return
 * them. `count: 0` waits briefly and asserts that none did.
 */
export async function inbox(
  request: APIRequestContext,
  { vendor, to, subject, count, timeoutMs = 20_000 }:
    { vendor: Message["vendor"]; to?: string; subject?: RegExp; count: number; timeoutMs?: number },
): Promise<Message[]> {
  const read = async () => {
    const res = await request.get(`${inboxUrl()}/__inbox`, { params: { vendor } });
    const all = (await res.json()) as Message[];
    return all.filter((m) => (to === undefined || addressedTo(m, to)) && (!subject || subject.test(m.subject ?? "")));
  };
  // count 0 reads what has arrived so far (with no `to`: every message of that vendor).
  if (count === 0) return read();
  let got: Message[] = [];
  await expect.poll(async () => (got = await read()).length, {
    timeout: timeoutMs, message: `${count} ${vendor} message(s) to ${to}`,
  }).toBeGreaterThanOrEqual(count);
  expect(got.length, `exactly ${count} ${vendor} message(s) to ${to}`).toBe(count);
  return got;
}

/** The first link in an email that starts with `prefix`, decoded. */
export function linkFrom(html: string | null | undefined, prefix: string): string {
  const links = [...(html ?? "").matchAll(/href="([^"]+)"/g)].map((m) => m[1].replace(/&amp;/g, "&"));
  const link = links.find((l) => l.startsWith(prefix));
  expect(link, `a link starting ${prefix} (links: ${links.join(", ")})`).toBeTruthy();
  return link!;
}
