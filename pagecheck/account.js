#!/usr/bin/env node
// Makes the account that opens the pages for the daily check: it may only look, in every app. Run it once on the server
// where PapaLogin is; running it again gives the account a new password. Nothing is printed: the password only goes
// into a private file that the check reads.
'use strict';
const fs = require('fs'), os = require('os'), path = require('path'), crypto = require('crypto');
const login = process.env.PAPALOGIN_DIR || path.join(os.homedir(), 'papalogin'), { Store } = require(path.join(login, 'lib/store.js'));
const file = process.env.PAGECHECK_ACCOUNT || path.join(os.homedir(), '.config/papamonitor/pagecheck.json'), USER = 'pagecheck', ROLE = 'pagecheck';
(async () => {
  const store = new Store(process.env.PAPALOGIN_DATA || path.join(login, 'data')), config = store.read('config.json', {});
  store.saveRole(ROLE, { name: 'Page check (looks only)', apps: Object.fromEntries(Object.keys(store.groups()).map(g => [g, 'view'])) });
  const u = store.user(USER) || store.addUser({ username: USER, name: 'Page check', role: ROLE }), password = crypto.randomBytes(24).toString('base64url');
  if (u.role !== ROLE) throw new Error(`The account "${USER}" has another role: not touched.`);
  await store.setPassword(u, password);
  fs.mkdirSync(path.dirname(file), { recursive: true, mode: 0o700 });
  fs.writeFileSync(`${file}.tmp`, JSON.stringify({ user: USER, password, login: `http://${config.hosts?.[0] || os.hostname()}:${config.port || 9997}` }) + '\n', { mode: 0o600 });
  fs.renameSync(`${file}.tmp`, file);
  console.log(`The account "${USER}" may look at ${Object.keys(store.groups()).length} apps. Its password is in ${file}`);
})().catch(e => { console.error(e.message); process.exit(1); });
