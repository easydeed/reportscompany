// Local UI fixtures only. No API or Stripe requests escape the browser.
// Run with a production Next server already on 127.0.0.1:3138.
const { chromium } = require('@playwright/test');
const { mkdirSync, writeFileSync } = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');
const base = process.env.LR014_WEB_BASE || 'http://127.0.0.1:3138';
assert.equal(new URL(base).hostname, '127.0.0.1', 'Local fixture renders only');
const out = path.resolve('docs/renders/lr-014');
const b64 = value => Buffer.from(JSON.stringify(value)).toString('base64url');
const token = b64({ alg: 'HS256' }) + '.' + b64({ account_id: 'fixture', user_id: 'fixture',
  account_type: 'REGULAR', exp: Math.floor(Date.now()/1000)+3600 }) + '.local-ui-fixture';

(async () => {
  mkdirSync(out, { recursive: true });
  const browser = await chromium.launch({ channel: 'chrome', headless: true });
  const results = [];
  try {
    for (const width of [390, 1440]) {
      for (const state of ['new-purchase', 'subscriber', 'past-due']) {
        const context = await browser.newContext({ viewport: { width, height: 900 } });
        await context.addCookies([{ name: 'mr_token', value: token, url: base }]);
        const page = await context.newPage();
        const errors = [];
        page.on('pageerror', error => errors.push(error.message));
        const subscribed = state !== 'new-purchase';
        const account = { id: 'fixture', name: 'UI fixture', account_type: 'REGULAR',
          plan_slug: subscribed ? 'starter' : 'free', has_stripe_customer: subscribed,
          billing_status: state === 'past-due' ? 'past_due' : subscribed ? 'active' : null,
          checkout_available: true, in_past_due_grace: state === 'past-due' };
        const caps = subscribed ? [25, 3, 5] : [3, 1, 1];
        const limits = Object.fromEntries(['market_reports', 'schedules', 'property_reports'].map(
          (key, i) => [key, { used: 0, limit: caps[i], status: 'ok', can_proceed: true }]));
        await page.route('**/*', async route => {
          const url = new URL(route.request().url());
          if (url.origin !== new URL(base).origin) return route.abort();
          if (!url.pathname.startsWith('/api/')) return route.continue();
          let json = {};
          if (url.pathname.endsWith('/account/plan-usage')) json = { account,
            plan: { plan_slug: account.plan_slug, plan_name: subscribed ? 'Growth' : 'Free',
              market_reports_limit: caps[0], schedules_limit: caps[1], property_reports_limit: caps[2] },
            usage: { market_reports_used: 0, schedules_active: 0, property_reports_used: 0 }, limits };
          else if (url.pathname.endsWith('/users/me')) json = {
            id: 'fixture', first_name: 'UI', last_name: 'Fixture', email: 'fixture@example.test' };
          else if (url.pathname.endsWith('/account/accounts')) json = {
            accounts: [{ account_id: 'fixture', name: 'UI fixture', account_type: 'REGULAR', role: 'OWNER' }], count: 1 };
          return route.fulfill({ status: 200, json });
        });
        const response = await page.goto(base + '/app/settings/billing');
        assert.equal(response.status(), 200);
        await page.getByRole('heading', { name: 'Billing', exact: true }).waitFor();
        await page.getByText('Available Plans', { exact: true }).waitFor();
        if (subscribed) assert.ok(await page.getByRole('button', { name: 'Manage plan', exact: true }).count());
        else assert.ok(await page.getByRole('button', { name: 'Upgrade', exact: true }).count());
        await page.evaluate(() => document.fonts.ready);
        assert.equal(new URL(page.url()).pathname, '/app/settings/billing');
        assert.deepEqual(errors, []);
        const overflow = await page.evaluate(() => document.documentElement.scrollWidth > innerWidth);
        assert.equal(overflow, false, 'No horizontal overflow');
        const file = `${state}-${width}.png`;
        await page.screenshot({ path: path.join(out, file), fullPage: true });
        results.push({ state, width, file, fixtureOnly: true, errors, overflow });
        await context.close();
      }
    }
    writeFileSync(path.join(out, 'manifest.json'), JSON.stringify(results, null, 2) + '\n');
    console.log(`Rendered ${results.length} local billing fixtures`);
  } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exitCode = 1; });
