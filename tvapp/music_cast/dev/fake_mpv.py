#!/usr/bin/env python3
"""Stand-in for mpv's JSON IPC (only what the music receiver uses). Songs last DUR seconds.
FAKE_HEARD gets a line each time a song becomes audible; links with "refused" in them fail like a 403,
ones with "until=<ms>" only before that time."""
import json, os, socket, sys, threading, time
DUR = float(os.environ.get("FAKE_DUR", "2.0"))
sock_path = next(a.split("=", 1)[1] for a in sys.argv if a.startswith("--input-ipc-server="))
open(os.environ.get("FAKE_ARGS", "/dev/null"), "w").write(json.dumps(sys.argv[1:]))
st = {"raw": {}, "file": None, "pause": False, "pos": 0.0, "t": time.monotonic(), "gen": 0}
clients, lock = [], threading.Lock()
def emit(ev):
    for c in list(clients):
        try: c.sendall((json.dumps(ev) + "\n").encode())
        except OSError: pass
def pos():
    return st["pos"] if st["pause"] or not st["file"] else st["pos"] + time.monotonic() - st["t"]
def heard():
    if st["file"] and not st["pause"] and os.environ.get("FAKE_HEARD"):
        with open(os.environ["FAKE_HEARD"], "a") as f: f.write(st["file"] + "\n")
def setpause(v):
    was = st["pause"]
    st["pos"], st["t"], st["pause"] = pos(), time.monotonic(), v
    if was and not v: heard()
    emit({"event": "property-change", "id": 1, "name": "pause", "data": v})
def play(url, gen):
    time.sleep(0.3)
    if gen != st["gen"]: return
    js = "js-runtimes" in st["raw"]
    fresh = "until=" in url and time.time() * 1000 < float(url.split("until=")[1])
    if fresh or "bad" in url or "refused" in url or ("jsonly" in url and not js) or ("nojs" in url and js):
        st["file"] = None; emit({"event": "end-file", "reason": "error"}); return
    st.update(file=url, pos=0.0, t=time.monotonic()); emit({"event": "start-file"}); emit({"event": "file-loaded"}); emit({"event": "playback-restart"}); heard()
    while gen == st["gen"]:
        time.sleep(0.05)
        if st["file"] and pos() >= DUR:
            st["file"] = None; emit({"event": "end-file", "reason": "eof"}); return
def handle(c):
    buf = b""
    while True:
        d = c.recv(4096)
        if not d: return
        buf += d
        while b"\n" in buf:
            line, buf = buf.split(b"\n", 1)
            m = json.loads(line); cmd = m["command"]
            if isinstance(cmd, dict): cmd = [cmd["name"], cmd["url"], cmd["flags"]]      # named arguments
            data = None; err = "success"
            if cmd[0] == "get_property":
                data = {"time-pos": pos() if st["file"] else None, "duration": DUR if st["file"] else None, "pause": st["pause"]}.get(cmd[1])
                if data is None: err = "property unavailable"
            elif cmd[0] == "set_property" and cmd[1] == "pause": setpause(bool(cmd[2]))
            elif cmd[0] == "set_property" and cmd[1] == "ytdl-raw-options": st["raw"] = dict(cmd[2])
            elif cmd[0] == "loadfile":
                if st["file"]: emit({"event": "end-file", "reason": "stop"})
                st["gen"] += 1; st["file"] = None
                threading.Thread(target=play, args=(cmd[1], st["gen"]), daemon=True).start()
            elif cmd[0] == "seek": st["pos"], st["t"] = float(cmd[1]), time.monotonic()
            elif cmd[0] == "stop":
                st["gen"] += 1
                if st["file"]: st["file"] = None; emit({"event": "end-file", "reason": "stop"})
            c.sendall((json.dumps({"request_id": m.get("request_id"), "error": err, "data": data}) + "\n").encode())
srv = socket.socket(socket.AF_UNIX); srv.bind(sock_path); srv.listen()
while True:
    c, _ = srv.accept(); clients.append(c); threading.Thread(target=handle, args=(c,), daemon=True).start()
