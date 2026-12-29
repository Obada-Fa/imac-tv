// lounge.mjs checks against a stand-in YouTube that, like the real one since December 2026, refuses every request
// without the screen's secret. The last part runs yt-cast-receiver's own session through it (needs node_modules).
import assert from 'node:assert/strict';
import { loungeFetch, ScreenStore, screenTooOld, MAX_AGE_MS } from '../lounge.mjs';

const BASE = 'https://www.youtube.com/api/lounge/';
const secrets = new Map(), tokenOf = new Map(), other = [];
let n = 0;
async function youtube(input, init = {}) {
  const url = new URL(input), call = url.pathname.split('/').pop(), body = new URLSearchParams(init.body);
  const good = (id, p) => secrets.has(id) && p.get('screenIdSecret') === secrets.get(id)
    && p.get('enforce_screen_id_secret_validation') === 'true';
  const refuse = () => new Response('<TITLE>Invalid or missing screen id secret.</TITLE>', { status: 403 });
  if (call === 'generate_screen_id') {
    const screenId = `screen${++n}`;
    if (url.searchParams.get('enable_screen_id_secret_generation') !== 'true') return new Response(screenId);
    secrets.set(screenId, `secret+/${n}=`);
    return Response.json({ screenId, screenIdSecret: secrets.get(screenId) });
  }
  if (call === 'get_lounge_token_batch') {
    const screenId = body.get('screen_ids'), loungeToken = `token${++n}`;
    tokenOf.set(loungeToken, screenId);
    return Response.json({ screens: [{ screenId, loungeToken, refreshIntervalInMillis: 1e9 }] });
  }
  if (call === 'bind') {
    if (!good(tokenOf.get(url.searchParams.get('loungeIdToken')), url.searchParams)) return refuse();
    if (url.searchParams.get('RID') === 'rpc') return new Response(new ReadableStream({}));      // stays open
    return new Response('60\n[[0,["c","sid","",8]],[1,["S","gsid"]]]');
  }
  if (/pairing_code$/.test(call)) return good(body.get('screen_id'), body) ? new Response('123456789012') : refuse();
  other.push(input);
  return new Response('other');
}
const memory = (data = {}) => ({ data, async get(k) { return data[k] ?? null; }, async set(k, v) { data[k] = v; }, async clear() {} });
const post = (f, path, params) => f(BASE + path, { method: 'POST', body: new URLSearchParams(params) });

const rejected = [];
const f = loungeFetch(youtube, (id) => rejected.push(id));
const id = await (await f(BASE + 'pairing/generate_screen_id')).text();
assert.equal(id, 'screen1', 'the library gets only the ID');
const token = (await (await post(f, 'pairing/get_lounge_token_batch', { screen_ids: id })).json()).screens[0].loungeToken;
assert.equal((await post(f, `bc/bind?loungeIdToken=${token}&RID=1`, { count: 0 })).status, 200);
assert.equal(await (await post(f, 'pairing/get_pairing_code?ctx=pair', { screen_id: id })).text(), '123456789012');
assert.equal((await post(f, 'pairing/register_pairing_code', { screen_id: id, pairing_code: 'x' })).status, 200);
await assert.rejects(post(f, 'pairing/get_pairing_code?ctx=pair', { screen_id: 'unknown' }), /403/, 'an error page is no code');
await f('https://www.youtube.com/oembed?x=1');
assert.deepEqual(other, ['https://www.youtube.com/oembed?x=1'], 'other requests are left alone');

// Saved with its secret; without one, or too old, only the device ID is used again.
const disk = memory(), store = new ScreenStore(disk);
await store.set('mdxContext.m', { deviceId: 'dev', screenId: id });
assert.equal(disk.data['mdxContext.m'].screenIdSecret, secrets.get(id));
assert.deepEqual(await store.get('mdxContext.m'), { deviceId: 'dev', screenId: id });
await store.set('app.pid', 'pid');
assert.equal(await store.get('app.pid'), 'pid');
disk.data['mdxContext.cl'] = { deviceId: 'dev', screenId: 'from2.1.0' };
assert.deepEqual(await store.get('mdxContext.cl'), { deviceId: 'dev' });
disk.data['mdxContext.cl'] = { deviceId: 'dev', screenId: 'old', screenIdSecret: 's', screenIdAt: Date.now() - MAX_AGE_MS - 1 };
assert.deepEqual(await store.get('mdxContext.cl'), { deviceId: 'dev' });
assert.equal(screenTooOld(), false);
assert.equal(screenTooOld(Date.now() + MAX_AGE_MS + 1000), true);

// An answer without a token counts as a failure (the library then asks for a new ID).
for (const answer of [{ screens: [] }, {}, { screens: [{ screenId: id }] }]) {
  await assert.rejects(post(loungeFetch(async () => Response.json(answer)), 'pairing/get_lounge_token_batch',
    { screen_ids: id }), /no lounge token/);
}

// The refused ID is off the disk before the library sees the answer.
let saved = false;
const slow = loungeFetch(youtube, async () => { await new Promise((r) => setTimeout(r, 20)); saved = true; });
const id2 = await (await slow(BASE + 'pairing/generate_screen_id')).text();
const token2 = (await (await post(slow, 'pairing/get_lounge_token_batch', { screen_ids: id2 })).json()).screens[0].loungeToken;
secrets.set(id2, 'changed');
await post(slow, `bc/bind?loungeIdToken=${token2}&RID=1`, { count: 0 });
assert.equal(saved, true);

// YouTube stops accepting it.
secrets.set(id, 'changed');
assert.equal((await post(f, `bc/bind?loungeIdToken=${token}&RID=2`, { count: 0 })).status, 403);
assert.deepEqual(rejected, [id]);
await store.forget(id);
assert.deepEqual(await store.get('mdxContext.m'), { deviceId: 'dev' });

let Session, CLIENTS;
try {
  ({ default: Session } = await import('../node_modules/yt-cast-receiver/dist/lib/app/Session.js'));
  ({ CLIENTS } = await import('../node_modules/yt-cast-receiver/dist/lib/Constants.js'));
} catch (e) { console.log('SKIP library part:', e.message); }
if (Session) {
  const quiet = { error() {}, warn() {}, info() {}, debug() {} };
  const session = () => new Session({ client: CLIENTS.YTMUSIC, screenName: 'Nexus TV', screenApp: 'ytcr', brand: 'Nexus',
    model: 'Nexus TV', dataStore: new ScreenStore(disk), logger: quiet });
  globalThis.fetch = youtube;
  await assert.rejects(session().begin(), 'without lounge.mjs the library cannot start');
  globalThis.fetch = f;
  await session().begin();
  const saved = disk.data['mdxContext.m'];
  assert.equal(saved.screenIdSecret, secrets.get(saved.screenId));
  await session().begin();
  assert.equal(disk.data['mdxContext.m'].screenId, saved.screenId, 'the next start keeps the screen, so linked phones stay linked');
  // YouTube answers the saved screen without a token: a new ID at once, not a receiver that fails at every start.
  globalThis.fetch = loungeFetch(async (input, init) => (String(input).endsWith('get_lounge_token_batch')
    && new URLSearchParams(init.body).get('screen_ids') === saved.screenId ? Response.json({ screens: [] })
    : youtube(input, init)));
  await session().begin();
  assert.notEqual(disk.data['mdxContext.m'].screenId, saved.screenId);
}
console.log('ALL LOUNGE CHECKS PASSED');
process.exit(0);
