#!/usr/bin/env bash
# auth.xosting.net end to end, in a real browser.
#
#   look: every page x {dark, light} x {1440 px, 390 px}: screenshot, browser errors,
#         axe-core WCAG AA (colour contrast included), horizontal overflow
#   use:  form validation, sign up -> dashboard, an existing session goes straight to the
#         dashboard, wrong password, ?next= kept and foreign ?next= refused, language and
#         theme chosen here carried to my.xosting.net, duplicate email, password reset by
#         the emailed link (made in auth-service like the email does), dead reset link
#
#   SHOTS=<dir> deploy/tests/auth-e2e.sh      (root on the ISPmanager host; ONLY=look|use)
#
# Creates customers e2e-auth-*@example.com and deletes them at the end (KEEP=1 keeps them).
set -Euo pipefail
cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/../.."

API="${API:-https://api.xosting.net}"
MY_ORIGIN="${MY_ORIGIN:-https://my.xosting.net}"
AUTH_ORIGIN="${AUTH_ORIGIN:-https://auth.xosting.net}"
DC=(deploy/xostingctl compose)
PLAYWRIGHT_IMAGE="${PLAYWRIGHT_IMAGE:-mcr.microsoft.com/playwright:v1.58.0-noble}"
SHOTS="${SHOTS:?set SHOTS=<dir>}"
mkdir -p "$SHOTS"
WORK="$(mktemp -d)"
TS=$(date +%s)
PREFIX="e2e-auth-$TS"

sql() { "${DC[@]}" exec -T postgres psql -U postgres -d "$1" -v ON_ERROR_STOP=1 -Atc "$2" < /dev/null; }

cleanup() {
  local rc=$?
  if [ "${KEEP:-0}" != 1 ]; then
    local ids
    ids=$(sql auth_db "select string_agg(quote_literal(id::text), ',') from accounts_user where email like '$PREFIX%'")
    if [ -n "$ids" ]; then
      sql billing_db "delete from billing_wallet where user_id in ($ids)" > /dev/null
      sql auth_db "begin;
        delete from token_blacklist_blacklistedtoken where token_id in
          (select id from token_blacklist_outstandingtoken where user_id::text in ($ids));
        delete from token_blacklist_outstandingtoken where user_id::text in ($ids);
        delete from accounts_user where id::text in ($ids);
        commit;" > /dev/null
      echo "test customers deleted"
    fi
  fi
  rm -rf "$WORK"
  exit $rc
}
trap cleanup EXIT

# a reset link for one e2e customer, made exactly as the reset email makes it
cat > "$WORK/reset-link.sh" <<SH
#!/bin/sh
cd "$PWD" && deploy/xostingctl compose exec -T -e E="\$1" auth-service python manage.py shell -c '
import os
from django.contrib.auth import get_user_model
from django.contrib.auth.tokens import default_token_generator
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode
u = get_user_model().objects.get(email=os.environ["E"])
assert u.email.startswith("e2e-auth-")
print(urlsafe_base64_encode(force_bytes(u.pk)) + " " + default_token_generator.make_token(u))
' < /dev/null 2>/dev/null | tail -1
SH
chmod +x "$WORK/reset-link.sh"

cat > "$WORK/look.js" <<'JS'
const { chromium } = require('playwright');
const fs = require('fs');
const AXE = fs.readFileSync(require.resolve('axe-core/axe.min.js'), 'utf8');
const E = process.env;
const report = [];
(async () => {
  const b = await chromium.launch();
  for (const [vp, size] of [['desktop', { width: 1440, height: 900 }], ['phone', { width: 390, height: 844 }]]) {
    for (const theme of ['dark', 'light']) {
      const ctx = await b.newContext({ viewport: size });
      await ctx.addCookies([{ name: 'xosting-theme', value: theme, url: E.AUTH }]);
      const p = await ctx.newPage();
      let errors = [];
      p.on('pageerror', (e) => errors.push(e.message.slice(0, 160)));
      for (const [name, path] of [['login', '/'], ['register', '/register'], ['forgot', '/forgot-password'], ['reset', '/reset-password?uid=x&token=y'], ['reset-dead', '/reset-password']]) {
        errors = [];
        await p.goto(E.AUTH + path, { waitUntil: 'networkidle' });
        // show the validation messages too
        if (name === 'register' || name === 'login') await p.locator('button[type=submit]').click();
        await p.waitForTimeout(900);
        const key = `${vp}-${theme}-${name}`;
        await p.screenshot({ path: `/out/${key}.png`, fullPage: true });
        await p.addScriptTag({ content: AXE });
        const axe = await p.evaluate(async () => (await window.axe.run(document, { runOnly: { type: 'tag', values: ['wcag2a', 'wcag2aa'] } })).violations.map((v) => ({ id: v.id, count: v.nodes.length, nodes: v.nodes.slice(0, 4).map((n) => (n.failureSummary || '').split('\n')[1] + ' | ' + n.html.slice(0, 120)) })));
        const overflow = await p.evaluate(() => document.documentElement.scrollWidth > window.innerWidth + 1);
        report.push({ key, axe, overflow, errors });
      }
      await ctx.close();
    }
  }
  await b.close();
  fs.writeFileSync('/out/look.json', JSON.stringify(report, null, 1));
  const bad = report.filter((r) => r.axe.length || r.overflow || r.errors.length);
  for (const r of bad) console.log('LOOK', r.key, JSON.stringify(r.axe), r.overflow ? 'OVERFLOW' : '', r.errors.join(' '));
  console.log(`look: ${report.length - bad.length}/${report.length} clean`);
})().catch((e) => { console.log('crash', e.message); process.exit(1); });
JS

cat > "$WORK/use.js" <<'JS'
const { chromium } = require('playwright');
const fs = require('fs');
const E = process.env;
const results = [];
const check = (name, ok, detail = '') => { results.push({ name, ok: !!ok }); console.log(`${ok ? 'PASS' : 'FAIL'} ${name}${detail ? ' — ' + detail : ''}`); };
const onMy = (p) => new URL(p.url()).origin === E.MY;
// the browser container has no database: the shell marks the address confirmed
const markVerified = async (addr) => {
  fs.writeFileSync('/w/verify-request', addr);
  for (let i = 0; i < 60 && fs.existsSync('/w/verify-request'); i++) await new Promise((r) => setTimeout(r, 500));
};
const waitMy = (p) => p.waitForURL((u) => new URL(u).origin === E.MY, { timeout: 30000 });
const PW = 'Xosting-e2e-' + Date.now();
const email = (n) => `${E.PREFIX}-${n}@example.com`;

(async () => {
  const b = await chromium.launch();
  const fresh = async () => { const c = await b.newContext({ viewport: { width: 1280, height: 860 } }); const p = await c.newPage(); return [c, p]; };
  const step = async (name, fn) => { try { await fn(); } catch (e) { check(name, false, e.message.split('\n')[0].slice(0, 220)); } };
  const signUp = async (p, who, next = '') => {
    await p.goto(E.AUTH + '/register' + next, { waitUntil: 'networkidle' });
    await p.fill('#fullName', 'Aziz Karimov');
    await p.fill('#email', who);
    await p.fill('#phone', '901234567');
    await p.fill('#password', PW);
    await p.fill('#confirmPassword', PW);
    await p.check('#terms');
    await p.click('button[type=submit]');
  };
  const signIn = async (p, who, pw, next = '') => {
    await p.goto(E.AUTH + '/' + next, { waitUntil: 'networkidle' });
    await p.fill('#email', who);
    await p.fill('#password', pw);
    await p.click('button[type=submit]');
  };

  let [ctx, p] = await fresh();

  await step('empty forms explain every required field', async () => {
    await p.goto(E.AUTH + '/register', { waitUntil: 'networkidle' });
    await p.click('button[type=submit]');
    const invalid = await p.locator('[aria-invalid=true]').count();
    await p.fill('#password', 'short');
    await p.fill('#confirmPassword', 'other');
    await p.click('button[type=submit]');
    const text = await p.locator('form').innerText();
    check('empty forms explain every required field', invalid >= 5 && /10 ta belgi/.test(text) && /mos kelmadi/.test(text), `${invalid} fields marked`);
  });

  await step('password strength follows what is typed', async () => {
    await p.fill('#password', 'aaaaaaaaaa');
    const weak = await p.locator('#password-strength').innerText();
    await p.fill('#password', 'Kuchli-Parol-2026!');
    const strong = await p.locator('#password-strength').innerText();
    check('password strength follows what is typed', /zaif/i.test(weak) && /Kuchli/.test(strong), `${weak.split('\n')[0]} -> ${strong.split('\n')[0]}`);
  });

  await step('sign up opens the dashboard', async () => {
    await signUp(p, email('a'));
    // a new account first lands on the e-mail code page; "later" goes on to the dashboard
    await p.waitForURL(/\/verify-email/, { timeout: 20000 });
    await p.getByText('Emailingizni tasdiqlang').first().waitFor({ timeout: 15000 });
    check('sign up asks for the e-mail code', /\/verify-email/.test(p.url()), p.url());
    // an unconfirmed customer cannot use the dashboard: it sends them back to the code page
    await p.goto(E.MY + '/dashboard', { waitUntil: 'commit' });
    await p.waitForURL((u) => new URL(u).origin === E.AUTH && /\/verify-email/.test(u), { timeout: 30000 });
    check('the dashboard sends an unconfirmed customer to the code page', /next=/.test(p.url()), p.url());
    // signing in again also lands on the code page, not the dashboard
    await p.goto(E.AUTH + '/', { waitUntil: 'commit' });
    await p.waitForURL(/\/verify-email/, { timeout: 30000 });
    check('an unconfirmed session skips to the code page', true, p.url());
    await markVerified(email('a'));
    await p.goto(E.MY + '/dashboard', { waitUntil: 'commit' });
    await p.getByText('Xush kelibsiz').first().waitFor({ timeout: 20000 });
    check('sign up opens the dashboard', onMy(p), p.url());
  });

  await step('an existing session skips the sign-in form', async () => {
    await p.goto(E.AUTH + '/', { waitUntil: 'commit' });
    await waitMy(p);
    check('an existing session skips the sign-in form', onMy(p), p.url());
  });

  await step('the same email cannot sign up twice', async () => {
    const [c2, p2] = await fresh();
    await signUp(p2, email('a'));
    await p2.locator('#email-error').waitFor({ timeout: 15000 });
    check('the same email cannot sign up twice', /allaqachon mavjud/.test(await p2.locator('#email-error').innerText()));
    await c2.close();
  });
  await ctx.close();

  [ctx, p] = await fresh();
  await step('wrong password is refused with a clear message', async () => {
    await signIn(p, email('a'), PW + 'x');
    const alert = p.locator('[role=alert]').filter({ hasText: /noto'g'ri/ });
    await alert.waitFor({ timeout: 15000 });
    check('wrong password is refused with a clear message', !onMy(p));
  });

  await step('?next= brings the customer back where they were', async () => {
    await signIn(p, email('a'), PW, '?next=' + encodeURIComponent(E.MY + '/dashboard/billing'));
    await p.waitForURL((u) => u.href.includes('/dashboard/billing'), { timeout: 30000 });
    check('?next= brings the customer back where they were', true, p.url());
  });
  await ctx.close();

  [ctx, p] = await fresh();
  await step('a foreign ?next= is ignored', async () => {
    await signIn(p, email('a'), PW, '?next=' + encodeURIComponent('https://evil.example/steal'));
    await waitMy(p);
    check('a foreign ?next= is ignored', onMy(p), p.url());
  });
  await ctx.close();

  [ctx, p] = await fresh();
  await step('language chosen here is kept and used by the dashboard', async () => {
    await p.goto(E.AUTH + '/', { waitUntil: 'networkidle' });
    await p.selectOption('select', 'en');
    const heading = await p.locator('h1').innerText();
    await p.reload({ waitUntil: 'networkidle' });
    const after = await p.locator('h1').innerText();
    const lang = await p.evaluate(() => document.documentElement.lang);
    await p.fill('#email', email('a'));
    await p.fill('#password', PW);
    await p.click('button[type=submit]');
    await p.waitForURL((u) => u.href.startsWith(E.MY + '/en/'), { timeout: 30000 });
    check('language chosen here is kept and used by the dashboard', heading === 'Welcome back' && after === heading && lang === 'en', `${heading} / ${lang} / ${p.url()}`);
  });

  await step('theme chosen here is used by the dashboard', async () => {
    await p.goto(E.AUTH + '/forgot-password', { waitUntil: 'networkidle' });
    await p.locator('header button[aria-label]').click();
    const here = await p.evaluate(() => document.documentElement.getAttribute('data-theme'));
    await p.goto(E.MY + '/en/dashboard', { waitUntil: 'networkidle' });
    const there = await p.evaluate(() => document.documentElement.getAttribute('data-theme'));
    check('theme chosen here is used by the dashboard', here === 'light' && there === 'light', `auth ${here}, dashboard ${there}`);
  });
  await ctx.close();

  [ctx, p] = await fresh();
  await step('password reset by the emailed link', async () => {
    await p.goto(E.AUTH + '/forgot-password', { waitUntil: 'networkidle' });
    await p.fill('#email', email('a'));
    await p.click('button[type=submit]');
    await p.getByText('Emailingizni tekshiring').waitFor({ timeout: 15000 }).catch(() => { throw new Error('no sent notice: ' + p.url()); });
    // the host makes the link (auth-service) when asked through /w: see reset-link.sh
    fs.writeFileSync('/w/reset-request', email('a'));
    let line = '';
    for (let i = 0; i < 60 && !line; i++) { await p.waitForTimeout(1000); if (fs.existsSync('/w/reset-answer')) line = fs.readFileSync('/w/reset-answer', 'utf8').trim(); }
    const [uid, token] = line.split(' ');
    if (!token) throw new Error('no reset link from the host: ' + JSON.stringify(line));
    await p.goto(`${E.AUTH}/reset-password?uid=${uid}&token=${token}`, { waitUntil: 'networkidle' });
    const hidden = !p.url().includes('token=');
    const next = PW + '-New';
    await p.fill('#password', next);
    await p.fill('#confirmPassword', next);
    await p.click('button[type=submit]');
    await p.getByText("Yangi parol o'rnatildi").waitFor({ timeout: 15000 }).catch(async () => { throw new Error('not saved: ' + (await p.locator('main').innerText()).slice(0, 200)); });
    const status = async (pw) => (await p.request.post(E.API + '/api/v1/auth/token', { headers: { Origin: E.AUTH }, data: { email: email('a'), password: pw, client: 'customer' } })).status();
    const [n, o] = [await status(next), await status(PW)];
    // the link works once
    await p.goto(`${E.AUTH}/reset-password?uid=${uid}&token=${token}`, { waitUntil: 'networkidle' });
    await p.fill('#password', next + '2');
    await p.fill('#confirmPassword', next + '2');
    const refused = p.getByText(/muddati o'tgan/);
    for (let attempt = 0; attempt < 2; attempt++) {
      await p.click('button[type=submit]');
      await p.getByText(/muddati o'tgan|Juda ko'p urinish/).first().waitFor({ timeout: 15000 });
      if (await refused.count()) break;
      // reset requests are limited to 5 a minute per address: the page says so; wait it out
      await p.waitForTimeout(61000);
    }
    if (!(await refused.count())) throw new Error('second use: ' + (await p.locator('main').innerText()).replace(/\s+/g, ' ').slice(0, 240));
    check('password reset by the emailed link', hidden && n === 200 && o !== 200, `token hidden ${hidden}, new ${n}, old ${o}, second use refused`);
  });

  await step('reset page without a link explains what to do', async () => {
    await p.goto(E.AUTH + '/reset-password', { waitUntil: 'networkidle' });
    check('reset page without a link explains what to do', (await p.getByRole('link', { name: 'Yangi havola olish' }).count()) === 1);
  });

  await ctx.close();
  [ctx, p] = await fresh();
  await step('keyboard: tab order reaches the form and submits with Enter', async () => {
    await p.goto(E.AUTH + '/', { waitUntil: 'networkidle' });
    await p.waitForTimeout(800);
    const focused = await p.evaluate(() => document.activeElement && document.activeElement.id);
    await p.keyboard.type(email('a'));
    await p.keyboard.press('Tab');
    await p.keyboard.type('nope-nope-nope');
    await p.keyboard.press('Enter');
    await p.locator('[role=alert]').first().waitFor({ timeout: 15000 });
    check('keyboard: tab order reaches the form and submits with Enter', focused === 'email', `focus on ${focused}`);
  });
  await ctx.close();

  await b.close();
  fs.writeFileSync('/out/use.json', JSON.stringify(results, null, 1));
  const failed = results.filter((r) => !r.ok).length;
  console.log(`use: ${results.length - failed}/${results.length} passed`);
  process.exit(failed ? 1 : 0);
})().catch((e) => { console.log('crash', e.message); process.exit(1); });
JS

# answers the browser's request for a reset link (the browser container has no docker)
( while [ -d "$WORK" ]; do
    if [ -f "$WORK/reset-request" ] && [ ! -f "$WORK/reset-answer" ]; then
      "$WORK/reset-link.sh" "$(cat "$WORK/reset-request")" > "$WORK/reset-answer.tmp" && mv "$WORK/reset-answer.tmp" "$WORK/reset-answer"
    fi
    if [ -f "$WORK/verify-request" ]; then
      addr=$(tr -cd 'a-z0-9@._-' < "$WORK/verify-request")
      sql auth_db "update accounts_user set email_verified=true where email='$addr'" > /dev/null
      rm -f "$WORK/verify-request"
    fi
    sleep 1
  done ) &
HELPER=$!

docker run --rm --network host -v "$WORK:/w" -v "$SHOTS:/out" -w /w \
  -e API="$API" -e MY="$MY_ORIGIN" -e AUTH="$AUTH_ORIGIN" -e PREFIX="$PREFIX" -e ONLY="${ONLY:-}" "$PLAYWRIGHT_IMAGE" \
  sh -c 'npm i -s playwright@1.58.0 axe-core@4 > /dev/null 2>&1
         [ "$ONLY" = use ] || node look.js
         [ "$ONLY" = look ] || node use.js' < /dev/null 2>&1
RC=$?
kill $HELPER 2>/dev/null
exit $RC
