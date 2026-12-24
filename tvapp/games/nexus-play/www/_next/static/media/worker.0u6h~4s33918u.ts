// Makes the beat list of one song next to the game, so the TV picture never stops.
import { analyse, fingerprint } from "./analyse.ts";

const port = self as unknown as { onmessage: ((e: MessageEvent<{ mono: Float32Array; rate: number }>) => void) | null; postMessage(data: unknown): void };
port.onmessage = ({ data: { mono, rate } }) => {
  try {
    const print = fingerprint(mono), analysis = analyse(mono, rate, part => port.postMessage({ part }));
    port.postMessage({ done: { print, analysis } });
  } catch (e) { port.postMessage({ failed: String(e) }); }
};
