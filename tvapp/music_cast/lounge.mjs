// The "screen ID secret" YouTube asks for since December 2026. Without it every bc/bind request gets
// 403 "Invalid or missing screen id secret", so yt-cast-receiver 2.1.0 never finishes starting and "Nexus TV"
// is in no cast menu. The library doesn't know the secret yet (its issue 11), so we add it on the way out:
//   - generate_screen_id is asked for an ID with a secret; the library still gets just the ID;
//   - bc/bind, get_pairing_code and register_pairing_code carry the secret of their screen;
//   - `ScreenStore` keeps the secret beside the screen ID the library saves.
// Remove this file once the library does it by itself.
const LOUNGE = 'https://www.youtube.com/api/lounge/';
// YouTube stops accepting a secret after some time (somebody saw 14 days): a new ID well before that.
export const MAX_AGE_MS = 7 * 24 * 3600 * 1000;

const screens = new Map();      // screen ID -> { secret, at }
const tokens = new Map();       // lounge token -> screen ID (bc/bind names only the token)

export function screenTooOld(now = Date.now()) {
  return [...screens.values()].some((s) => now - s.at > MAX_AGE_MS);
}

// `onRejected(screenId)`: YouTube refused a secret we sent; that ID is of no use any more.
export function loungeFetch(realFetch, onRejected = () => {}) {
  return async function (input, init) {
    const href = typeof input === 'string' ? input : input instanceof URL ? input.href : '';
    if (!href.startsWith(LOUNGE)) return realFetch(input, init);
    const url = new URL(href);
    const call = url.pathname.split('/').pop();
    const add = (params, id) => {
      const screen = screens.get(id);
      if (!screen) return;
      params.set('screenIdSecret', screen.secret);
      params.set('enforce_screen_id_secret_validation', 'true');
    };
    if (call === 'generate_screen_id') {
      url.searchParams.set('enable_screen_id_secret_generation', 'true');
      const res = await realFetch(url.href, init);
      const text = await res.text();
      if (!res.ok) throw new Error(`YouTube gave no screen ID (${res.status})`);
      let made;
      try { made = JSON.parse(text); } catch { return new Response(text); }      // a plain ID, as before
      if (!made?.screenId || !made.screenIdSecret) throw new Error('YouTube gave no screen ID secret');
      screens.set(made.screenId, { secret: made.screenIdSecret, at: Date.now() });
      return new Response(made.screenId);
    }
    if (call === 'get_lounge_token_batch') {
      const res = await realFetch(input, init);
      const answer = await res.clone().json().catch(() => null);
      // No token: the library would fail on it at every start. Thrown, it takes a new ID instead of a saved one.
      if (res.ok && answer && !answer.screens?.[0]?.loungeToken) throw new Error('YouTube gave no lounge token');
      for (const s of answer?.screens || []) {
        for (const [token, id] of tokens) if (id === s.screenId) tokens.delete(token);
        if (s.loungeToken) tokens.set(s.loungeToken, s.screenId);
      }
      return res;
    }
    if (call === 'bind') {
      const id = tokens.get(url.searchParams.get('loungeIdToken'));
      add(url.searchParams, id);
      const res = await realFetch(url.href, init);
      if (res.status === 403 && screens.has(id) && /screen id secret/i.test(await res.clone().text())) await onRejected(id);     // saved before the library gives up
      return res;
    }
    if (call === 'get_pairing_code' || call === 'register_pairing_code') {
      const body = new URLSearchParams(init?.body);
      add(body, body.get('screen_id'));
      const res = await realFetch(input, { ...init, body });
      // The library would show the error page as the code.
      if (!res.ok && call === 'get_pairing_code') throw new Error(`YouTube gave no TV code (${res.status})`);
      return res;
    }
    return realFetch(input, init);
  };
}

// The library's data store around `store` (get, set, clear). A saved screen without a secret, or with an old one, is
// given back without its ID: the library then asks YouTube for a new one and the TV keeps its device ID.
export class ScreenStore {
  constructor(store) { this.store = store; }
  setLogger() {}
  clear() { return this.store.clear(); }
  async set(key, value) {
    const screen = key.startsWith('mdxContext.') && screens.get(value?.screenId);
    return this.store.set(key, screen ? { ...value, screenIdSecret: screen.secret, screenIdAt: screen.at } : value);
  }
  async get(key) {
    const value = await this.store.get(key);
    if (!key.startsWith('mdxContext.') || !value) return value;
    const { screenId, screenIdSecret: secret, screenIdAt: at, ...rest } = value;
    if (!screenId || !secret || !(Math.abs(Date.now() - at) < MAX_AGE_MS)) return rest;
    screens.set(screenId, { secret, at });
    return { ...rest, screenId };
  }
  // Never use this screen ID again.
  async forget(id) {
    for (const key of ['mdxContext.cl', 'mdxContext.m']) {
      const value = await this.store.get(key);
      if (value?.screenId === id) await this.store.set(key, { deviceId: value.deviceId });
    }
  }
}
