import fs from 'node:fs'; import path from 'node:path'; import assert from 'node:assert/strict';
import { spawn } from 'node:child_process'; import { fileURLToPath } from 'node:url';
import { PLAYER_STATUSES as P, DefaultLogger, PlaylistRequestHandler } from 'yt-cast-receiver';
import { Mpv, MpvPlayer, Neighbours, Resolver } from '../receiver.mjs';
// Changing songs, against a stand-in mpv and yt-dlp: the old song is never heard once a new one is picked, the
// link is found alongside the library's lookup, and the next song's link is ready beforehand.
const HERE = path.dirname(fileURLToPath(import.meta.url));
const dir = fs.mkdtempSync('/tmp/nexus-switch-');
const HEARD = process.env.FAKE_HEARD = path.join(dir, 'heard'); process.env.FAKE_DUR = '30';
const wait = (ms) => new Promise((r) => setTimeout(r, ms));
const until = async (fn, what) => { for (let i = 0; i < 300; i++) { if (fn()) return; await wait(10); } assert.fail('timed out: ' + what); };
const heard = () => { try { return fs.readFileSync(HEARD, 'utf8').trim().split('\n').filter(Boolean); } catch { return []; } };
const FRESH = 900, WAKE = 1200; const LOOKUP = 600, LINK = 400, OPEN = 300;          // ms: the library's lookup, yt-dlp, fake mpv opening a song

// yt-dlp: ids starting with "gone" are unavailable, "refused" gives a link mpv can't open,
// "fresh" one that only works after FRESH ms
const asked = []; let killed = 0;
const execFn = (bin, args, opts, cb) => {
  const id = args.at(-1).split('v=')[1]; asked.push(id);
  const t = setTimeout(() => id.startsWith('gone') ? cb(Object.assign(new Error('x'), { code: 1, killed: false }), '')
    : cb(null, JSON.stringify({ url: `https://r1.googlevideo.com/${id}?expire=${Math.round(Date.now() / 1000) + 21600}`
      + (id.startsWith('fresh') ? `&until=${Date.now() + FRESH}` : ''),
      http_headers: { 'User-Agent': 'UA' } }).replaceAll('deadfast', args.includes('--js-runtimes') ? 'slow' : 'refused')), LINK);
  return { kill() { killed++; clearTimeout(t); cb(Object.assign(new Error('killed'), { code: null, killed: true }), ''); } };
};
const mpv = new Mpv({ bin: path.join(HERE, 'fake_mpv.py'), sock: path.join(dir, 'mpv.sock'), ytdlp: '/x/yt-dlp', jsRuntime: '',
  spawnFn: (bin, args, o) => spawn('python3', [bin, ...args], o) });
const nowFile = path.join(dir, 'now.json'), now = () => JSON.parse(fs.readFileSync(nowFile, 'utf8'));
const resolver = new Resolver({ ytdlp: '/x/yt-dlp', execFn, wakeMs: WAKE,
  fetchFn: async (url) => ({ ok: !url.includes('refused') }) });
const player = new MpvPlayer(mpv, { nowFile, volumeFile: path.join(dir, 'vol.json'), resolver, prefetchDelay: 50,
  meta: async () => null, volume: { get: async () => ({ level: 40, muted: false }), set: async () => {} } });
const lg = new DefaultLogger(); lg.setLevel?.('none'); player.setLogger(lg); player.queue.setLogger(lg);
const client = { key: 'YTMUSIC', name: 'YouTube Music' };
class Lookup extends PlaylistRequestHandler {
  async getPreviousNextVideos(t, list) {
    await wait(LOOKUP);
    const i = t.context.index, at = (n) => list.videoIds[n] ? { id: list.videoIds[n], client, context: { index: n, playlistId: 'L' } } : null;
    return { previous: at(i - 1), next: at(i + 1) };
  }
}
const lookup = new Lookup(); lookup.setLogger(lg); player.queue.setRequestHandler(lookup);
// what YouTubeApp does with a setPlaylist message (yt-cast-receiver 2.1.0)
async function pick(ids, index = 0, currentTime = '0') {
  const before = player.queue.getState();
  await player.queue.updateByMessage({ name: 'setPlaylist', payload: { listId: 'L', videoIds: ids.join(','), videoId: ids[index],
    currentIndex: String(index), currentTime } }, client);
  const after = player.queue.getState();
  if (before.current?.id === after.current?.id && before.current?.context?.index === after.current?.context?.index) return;
  if (player.status !== P.STOPPED) await player.stop();
  if (after.current) await player.play(after.current, Number(currentTime));
}
const since = async (fn) => { const n = heard().length, t = performance.now(); let first = null;
  const watch = setInterval(() => { if (first === null && heard().length > n) first = performance.now() - t; }, 10);
  await fn(); await wait(150); clearInterval(watch); return { heard: heard().slice(n), first }; };
const only = (r, id, what) => { assert.ok(r.heard.length && r.heard.every((u) => u.includes(id)), `${what}: heard ${r.heard}`); };
try {
  let r = await since(() => pick(['old1', 'next1'])); only(r, 'old1', 'first song'); assert.equal(player.status, P.PLAYING);
  assert.ok(r.first < LOOKUP + LINK + OPEN - 100, 'the lookups run side by side: ' + Math.round(r.first) + ' ms');
  await until(() => resolver.has('next1'), 'the next song is looked up ahead');

  await player.pause();
  r = await since(() => player.next()); only(r, 'next1', 'paused, then Next'); assert.equal(player.status, P.PLAYING);
  assert.ok(r.first < OPEN + 250, 'a prepared song starts without waiting: ' + Math.round(r.first) + ' ms');
  assert.equal(asked.filter((id) => id === 'next1').length, 1, 'its link is looked up once');

  await player.pause();
  r = await since(() => Promise.all([pick(['new1']), wait(50).then(() => player.resume())]));
  only(r, 'new1', 'paused, another song picked, and the phone sends play'); assert.equal(player.status, P.PLAYING);

  r = await since(async () => { const p = pick(['new2']); await wait(100);
    assert.equal(await mpv.get('time-pos', null), null, 'the old song is cut at once'); assert.equal(now().status, 'Loading'); await p; });
  only(r, 'new2', 'playing, another song picked'); assert.equal(now().id, 'new2'); assert.equal(now().status, 'Playing');

  const before = killed;
  r = await since(() => Promise.all([pick(['quickA']), wait(100).then(() => pick(['quickB']))]));
  only(r, 'quickB', 'two quick picks'); assert.equal(r.heard.length, 1, 'the second song starts once: ' + r.heard);
  assert.equal(killed, before + 1, 'the first lookup is stopped'); assert.equal(player.status, P.PLAYING);

  await player.pause(); r = await since(() => player.resume()); only(r, 'quickB', 'plain pause and resume');
  r = await since(() => pick(['refused1'])); assert.equal(player.status, P.STOPPED);
  r = await since(() => pick(['late1'], 0, '12')); only(r, 'late1', 'joining mid-song');
  const at = await player.getPosition(); assert.ok(at >= 12 && at < 14, 'position ' + at);

  // adding to the queue while nothing plays must not start anything; stop stays stopped
  await player.stop(); assert.equal(now().status, 'Stopped');
  r = await since(() => player.queue.updateByMessage({ name: 'updatePlaylist', payload: { listId: 'L', videoIds: 'late1,more1' } }, client));
  assert.deepEqual(r.heard, []); assert.equal(player.pending, null);

  // the phone leaves while a picked song is being looked up: it must not play on by itself
  r = await since(async () => { const p = pick(['left1']); await wait(50); await player.reset(); await p; await wait(600); });
  assert.deepEqual(r.heard, [], 'nothing plays after a reset'); assert.equal(now().status, 'Stopped'); assert.equal(player.pending, null);

  r = await since(() => pick(['fresh1'])); only(r, 'googlevideo.com/fresh1', 'a link too fresh to work yet');
  assert.equal(asked.filter((id) => id === 'fresh1').length, 1, 'it is tried again, not looked up again');
  r = await since(async () => { const p = pick(['fresh2']); await wait(LOOKUP + LINK); await pick(['after1']); await p; await wait(FRESH); });
  only(r, 'after1', 'a song left while its link was too fresh');

  const t = performance.now(); await pick(['gone1']); assert.equal(player.status, P.STOPPED);
  assert.ok(performance.now() - t < LOOKUP + LINK + 200, 'an unavailable song fails once, not twice');

  // a link mpv can't open: mpv finds the song itself, as before
  resolver.links.set(Resolver.key('fall1', {}), { url: 'https://r1.googlevideo.com/refused', userAgent: '', expires: 9e9 });
  r = await since(() => pick(['fall1'])); only(r, 'watch?v=fall1', 'falls back to the page'); assert.equal(player.status, P.PLAYING);
  resolver.links.set(Resolver.key('stale1', {}), { url: 'https://r1.googlevideo.com/old', userAgent: '', expires: Date.now() / 1000 + 60 });
  r = await since(() => pick(['stale1'])); only(r, 'stale1', 'an expiring link is looked up again');

  // two ways to look a song up: the fast one's link can be dead while the slower one's works
  const js = { 'js-runtimes': 'node:/n' }; mpv.ytdlModes = [{}, js];
  for (const i of [1, 2]) {
    r = await since(() => pick(['deadfast' + i])); only(r, 'googlevideo.com/slow' + i, 'the other link');
    assert.deepEqual(mpv.ytdlModes[0], {}, 'the fast way still leads after ' + i);
  }
  r = await since(() => pick(['deadfast3'])); only(r, 'slow3', 'the other link'); assert.equal(mpv.ytdlModes[0], js, 'three in a row change the order');
  mpv.ytdlModes = [{}, js];
  await pick(['song5', 'deadfast6']); await until(() => resolver.has('deadfast6', js), 'a dead link is noticed ahead');
  assert.equal(resolver.has('deadfast6', {}), false);
  r = await since(() => player.next()); only(r, 'slow6', 'Next with the other link'); assert.ok(r.first < OPEN + 250, 'at once: ' + r.first);

  const n = new Neighbours(); n.setLogger(lg);
  Object.getPrototypeOf(Neighbours.prototype).getPreviousNextVideos = async () => { throw new Error('offline'); };
  assert.deepEqual(await n.getPreviousNextVideos({ id: 'x' }, {}), { previous: null, next: null }, 'a failed lookup keeps the song');
  console.log('ALL SWITCH CHECKS PASSED');
} finally { mpv.quit(); fs.rmSync(dir, { recursive: true, force: true }); }
process.exit(0);
