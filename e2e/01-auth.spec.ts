// LR-026 J1 (design §6): a visitor signs up, verifies their email, logs out,
// forgets their password and resets it. Every email is read from the SendGrid
// double and its link is followed in the browser; no token is minted and no
// database is read. Never waived (§2.6): no test.fail() in this file.
import { randomUUID } from "node:crypto";
import type { APIRequestContext, Page } from "@playwright/test";
import { test, expect, knownDefect } from "./support/test";
import { apiUrl, loginToApi } from "./support/identities";
import { inbox, linkFrom, resetInbox } from "./support/inbox";

const base = () => process.env.E2E_BASE_URL as string;

async function emailVerified(request: APIRequestContext, email: string): Promise<boolean> {
  // The platform admin's own user list: how a person would check.
  const admin = await loginToApi(request, "admin");
  const res = await request.get(`${apiUrl()}/v1/admin/users`, {
    params: { search: email }, headers: { Authorization: `Bearer ${admin}` },
  });
  expect(res.status()).toBe(200);
  const body = await res.json();
  const rows: Array<{ email: string; email_verified: boolean }> = body.users ?? body;
  const row = rows.find((u) => u.email === email);
  expect(row, `admin list shows ${email}`).toBeTruthy();
  return row!.email_verified;
}

async function sessionToken(page: Page): Promise<string> {
  const cookie = (await page.context().cookies()).find((c) => c.name === "mr_token");
  expect(cookie, "a session cookie after login").toBeTruthy();
  return cookie!.value;
}

async function apiStatusWith(request: APIRequestContext, token: string): Promise<number> {
  const res = await request.get(`${apiUrl()}/v1/me`, {
    headers: { Authorization: `Bearer ${token}` }, failOnStatusCode: false,
  });
  return res.status();
}

test("J1: sign up, verify, log out, forgot and reset password", async ({ page, request }) => {
  const id = randomUUID().slice(0, 8);
  const first = `Journey${id}`;
  const email = `e2e+j1-${id}@test-tenant.example.com`;
  const password = `e2e-${randomUUID()}`;
  const newPassword = `e2e-${randomUUID()}`;
  await resetInbox(request);

  await test.step("sign up through /register", async () => {
    await page.goto("/register");
    await page.locator("#first-name").fill(first);
    await page.locator("#last-name").fill("Tester");
    await page.locator("#reg-email").fill(email);
    await page.locator("#reg-password").fill(password);
    await page.locator('button[type="submit"]').click();
    await page.waitForURL((u) => u.pathname.startsWith("/app"), { timeout: 30_000 });
  });

  let verifyLink = "";
  await test.step("the verification email arrives at the double, linking to this web origin", async () => {
    const [mail] = await inbox(request, { vendor: "sendgrid", to: email, subject: /confirm your email/i, count: 1 });
    verifyLink = linkFrom(mail.html, `${base()}/verify-email?token=`);
    expect(await emailVerified(request, email)).toBe(false);
  });

  await test.step("following the link verifies the address", async () => {
    await page.goto(verifyLink);
    await expect(page.getByText(/verified/i).first()).toBeVisible({ timeout: 15_000 });
    expect(await emailVerified(request, email)).toBe(true);
    const again = await request.post(`${apiUrl()}/v1/auth/verify-email`, {
      data: { token: new URL(verifyLink).searchParams.get("token") }, failOnStatusCode: false,
    });
    expect(again.status(), "reusing the verify link changes nothing").toBeLessThan(500);
  });

  let oldSession = "";
  await test.step("log out from the user menu: the session ends", async () => {
    await page.goto("/app");
    oldSession = await sessionToken(page);
    expect(await apiStatusWith(request, oldSession)).toBe(200);
    // The menu trigger is found by its role label: the name typed at sign-up is not
    // shown there yet (D-336, isolated below).
    await page.getByRole("button", { name: / Agent$/ }).click();
    await page.getByRole("menuitem", { name: "Log out" }).click();
    await page.waitForURL(/\/login(\?|$)/);
    await page.goto("/app");
    await expect(page).toHaveURL(/\/login(\?|$)/);
    expect(await apiStatusWith(request, oldSession), "the logged-out token is refused").toBe(401);
  });

  let sessionBeforeReset = "";
  await test.step("a second session exists before the reset", async () => {
    const res = await request.post(`${apiUrl()}/v1/auth/login`, { data: { email, password } });
    expect(res.status()).toBe(200);
    sessionBeforeReset = (await res.json()).access_token;
    expect(await apiStatusWith(request, sessionBeforeReset)).toBe(200);
  });

  let resetLink = "";
  await test.step("forgot password: the reset email arrives at the double", async () => {
    await page.goto("/forgot-password");
    await page.locator("#email").fill(email);
    await page.locator('button[type="submit"]').click();
    const [mail] = await inbox(request, { vendor: "sendgrid", to: email, subject: /reset|password/i, count: 1 });
    resetLink = linkFrom(mail.html, `${base()}/reset-password?token=`);
  });

  await test.step("reset through the link: new password works, old one and old session do not", async () => {
    await page.goto(resetLink);
    await page.locator("#password").fill(newPassword);
    await page.locator("#confirmPassword").fill(newPassword);
    await page.locator('button[type="submit"]').click();
    await page.waitForURL((u) => u.pathname.startsWith("/app") || u.pathname.startsWith("/login"), { timeout: 30_000 });

    const oldPw = await request.post(`${apiUrl()}/v1/auth/login`, {
      data: { email, password }, failOnStatusCode: false });
    expect(oldPw.status(), "old password").toBe(401);
    const newPw = await request.post(`${apiUrl()}/v1/auth/login`, { data: { email, password: newPassword } });
    expect(newPw.status(), "new password").toBe(200);
    expect(await apiStatusWith(request, sessionBeforeReset), "a session from before the reset").toBe(401);
    expect(await apiStatusWith(request, (await newPw.json()).access_token), "a session after the reset").toBe(200);
  });

  await test.step("the reset link cannot be used twice", async () => {
    const reuse = await request.post(`${apiUrl()}/v1/auth/reset-password`, {
      data: { token: new URL(resetLink).searchParams.get("token"), new_password: `e2e-${randomUUID()}` },
      failOnStatusCode: false,
    });
    expect(reuse.status()).toBe(400);
  });
});

test("J1: forgot password for an unknown address sends nothing and reveals nothing", async ({ page, request }) => {
  await resetInbox(request);
  const email = `e2e+nobody-${randomUUID().slice(0, 8)}@test-tenant.example.com`;
  const res = await request.post(`${apiUrl()}/v1/auth/forgot-password`, { data: { email } });
  expect(res.status()).toBe(200);
  await page.waitForTimeout(1500);
  expect(await inbox(request, { vendor: "sendgrid", to: email, count: 0 })).toEqual([]);
});

test("J1: a made-up verification token is refused", async ({ request }) => {
  const res = await request.post(`${apiUrl()}/v1/auth/verify-email`, {
    data: { token: randomUUID() }, failOnStatusCode: false,
  });
  expect(res.status()).toBe(400);
});

// §2.6: a known open defect, isolated. Only this test's last assertion is waived
// (knownDefect, after sign-up succeeded); J1 above passes without depending on it. When D-336 is fixed this turns red, and the
// marker comes off.
test("D-336: the name typed at sign-up is shown as the user's name", async ({ page }) => {
  const id = randomUUID().slice(0, 8);
  const first = `Named${id}`;
  await page.goto("/register");
  await page.locator("#first-name").fill(first);
  await page.locator("#last-name").fill("Person");
  await page.locator("#reg-email").fill(`e2e+d336-${id}@test-tenant.example.com`);
  await page.locator("#reg-password").fill(`e2e-${randomUUID()}`);
  await page.locator('button[type="submit"]').click();
  await page.waitForURL((u) => u.pathname.startsWith("/app"), { timeout: 30_000 });
  // Signed up and signed in: only the defect's own assertion is waived.
  await expect(page.getByRole("button", { name: / Agent$/ })).toBeVisible();
  await knownDefect("D-336", "POST /auth/register stores the name only as the account name", async () => {
    await expect(page.getByRole("button", { name: new RegExp(`${first} Person`) })).toBeVisible({ timeout: 5_000 });
  });
});
