#!/usr/bin/env node
// Opens the main page of each Papa app in a real browser, logged in as somebody who may only look, and looks for what a
// person would notice: blocked or missing pictures, files that don't load, errors in the page, a part that stays empty.
//   node check.js             prints JSON for outside.py
//   node check.js --show DIR  also saves a picture of every page in DIR
'use strict';
const fs = require('fs'), os = require('os'), path = require('path'), crypto = require('crypto'), { chromium } = require('playwright');
const HOME = os.homedir(), account = JSON.parse(fs.readFileSync(process.env.PAGECHECK_ACCOUNT || path.join(HOME, '.config/papamonitor/pagecheck.json'), 'utf8'));
const show = process.argv.includes('--show') ? process.argv[process.argv.indexOf('--show') + 1] : null;
const HOST = new URL(account.login).hostname, at = (port, p = '/') => `http://${HOST}${port === 80 ? '' : `:${port}`}${p}`;

// fine: what may be missing (a song without a cover) · ready: what must be on the page and have something in it · outside: pictures that must come from there
const PAGES = process.env.PAGECHECK_PAGES ? JSON.parse(process.env.PAGECHECK_PAGES) : [
  { id: 'papalogin', dir: 'papalogin', app: 'PapaLogin', what: 'The first page', url: `${account.login}/papa/`, ready: '.apps li' },
  { id: 'papastuff', dir: 'papastuff', app: 'PapaStuff', what: 'The start page', url: at(80), ready: '.server-map-label', outside: { host: 'tile.openstreetmap.org', what: 'The map' } },
  { id: 'papastreams', dir: 'papastreams', app: 'PapaStreams', what: 'The player', url: at(3000), ready: '#statSongs:text-matches("[0-9]")', fine: ['/api/artwork'] },
  { id: 'papabookmarks', dir: 'papabookmarks', app: 'PapaBookmarks', what: 'The bookmarks', url: at(6001), ready: '#table-body tr, #first:not([hidden])' },
  { id: 'paparecipes', dir: 'paparecipes', app: 'PapaRecipes', what: 'The first page', url: at(6002), ready: 'main a' },
  { id: 'papabackup', dir: 'papabackup', app: 'PapaBackup', what: 'The backups', url: at(9999), ready: '#jobsGrid > *' },
  { id: 'papasecurity', dir: 'papasecurity', app: 'PapaSecurity', what: 'The overview', url: at(9998), ready: 'a[href^="/server/"]' },
  { id: 'papamonitor', dir: 'papamonitor', app: 'PapaMonitor', what: 'The dashboard', url: at(8088), ready: '#services tr' },
].filter(p => fs.existsSync(path.join(HOME, p.dir)));

const short = u => { const x = new URL(u); return x.hostname === HOST ? x.pathname : x.hostname + x.pathname.slice(0, 60); };
const LOGIN = url => url.startsWith(`${account.login}/papa/`);

async function look(context, p) {
  const page = await context.newPage(), problems = [], details = [], outside = new Map(), jobs = [];
  let going = true;
  const bad = (text, detail) => { if (going) { if (!problems.includes(text)) problems.push(text); if (detail && !details.includes(detail)) details.push(detail); } };
  // It only looks: nothing is changed, and no radio is started.
  await page.route('**/*', r => { const q = r.request(), u = new URL(q.url()); return !['GET', 'HEAD'].includes(q.method()) || q.resourceType() === 'media' || u.pathname.startsWith('/stream') ? r.abort('aborted') : r.continue(); });
  page.on('pageerror', e => bad('There is an error in the page.', String(e).slice(0, 200)));
  page.on('requestfailed', q => { const why = q.failure()?.errorText || ''; if (!/ABORTED/.test(why)) bad(`Something doesn’t load: ${short(q.url())}`, why); });
  page.on('response', r => {
    const u = new URL(r.url()), h = r.headers(), s = r.status();
    if (h['x-blocked']) return bad(`${u.hostname} refuses our requests.`, h['x-blocked']);
    if (s === 404 && (p.fine || []).includes(u.pathname)) return;
    if (s >= 400 && !/\/favicon\.ico$/.test(u.pathname)) return bad(s === 401 || s === 403 ? `Refused: ${short(r.url())}` : `Something doesn’t load: ${short(r.url())}`, `HTTP ${s}`);
    if (u.hostname !== HOST && r.request().resourceType() === 'image' && s === 200) jobs.push(r.body().then(b => { const l = outside.get(u.hostname) || new Map(); l.set(r.url(), crypto.createHash('sha1').update(b).digest('hex')); outside.set(u.hostname, l); }).catch(() => {}));
  });
  try {
    const answer = await page.goto(p.url, { waitUntil: 'load', timeout: 30000 });
    if (LOGIN(page.url()) && !LOGIN(p.url)) bad('The page asks for a login although we are logged in.', page.url().split('?')[0]);
    else if (answer && answer.status() < 400) {
      await page.locator(p.ready).first().waitFor({ state: 'attached', timeout: 15000 }).catch(() => bad('A part of the page stays empty.', `nothing at "${p.ready}"`));
      if (p.outside) await page.locator(p.ready).first().scrollIntoViewIfNeeded({ timeout: 5000 }).catch(() => {});
      await page.waitForTimeout(3500);
      const broken = await page.evaluate(() => [...document.images].filter(i => i.complete && i.currentSrc && !i.naturalWidth && i.getClientRects().length).map(i => i.currentSrc.slice(0, 200)));
      for (const b of broken.slice(0, 5)) bad(`A picture is missing: ${b.startsWith('data:') ? 'inside the page' : short(b)}`);
    }
    await Promise.all(jobs);
    // Many different addresses and always the same picture: that is a notice, not a map.
    for (const [host, l] of outside) if (l.size >= 3 && new Set(l.values()).size === 1) bad(`${host} sends the same picture for everything, probably a notice.`, `${l.size} pictures`);
    if (p.outside && !outside.has(p.outside.host)) bad(`${p.outside.what} stays empty.`, `no picture from ${p.outside.host}`);
  } catch (e) { bad('The page doesn’t open.', String(e.message).split('\n')[0].slice(0, 200)); }
  going = false;
  if (show) await page.screenshot({ path: path.join(show, `${p.id}.png`), fullPage: false }).catch(() => {});
  await page.close();
  return { id: p.id, app: p.app, what: p.what, problems, details };
}

(async () => {
  const browser = await chromium.launch();
  try {
    // The name of an ordinary browser: some services treat a test browser differently, and people don't use one.
    const context = await browser.newContext({ viewport: { width: 1280, height: 900 }, userAgent: `Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/${browser.version().split('.')[0]}.0.0.0 Safari/537.36` });
    const page = await context.newPage();
    await page.goto(`${account.login}/papa/login`, { timeout: 20000 });
    await page.fill('[name=username]', account.user); await page.fill('[name=password]', account.password);
    await Promise.all([page.waitForURL(u => u.pathname !== '/papa/login', { timeout: 15000 }), page.click('form[action="/papa/login"] button')]).catch(() => { throw new Error('The login of the page check didn’t work. Run account.js again.'); });
    const found = [];
    for (const p of PAGES) found.push(await look(context, p)); // one after the other, to stay light
    await page.goto(`${account.login}/papa/`); await page.locator('form[action="/papa/logout"] button').first().click(); await page.waitForURL('**/papa/bye', { timeout: 10000 }).catch(() => {});
    console.log(JSON.stringify({ pages: found }));
  } finally { await browser.close(); }
})().catch(e => { console.error(String(e.message).split('\n')[0]); process.exit(1); });
