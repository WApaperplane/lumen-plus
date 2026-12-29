#!/usr/bin/env python3
"""Navigate native Fn picker (0x4011) to Lumen 0x0130 using the live ctrl socket."""
import json, socket, struct, sys, time
sock = sys.argv[1]
out = sys.argv[2]

def req(obj):
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM); s.connect(sock)
    s.sendall((json.dumps(obj) + "\n").encode())
    line = s.makefile("rb").readline(); s.close()
    r = json.loads(line)
    if not r.get("ok"): raise RuntimeError(r)
    return r["ret"]

def tap(key, sleep=0.5, dur=0.05):
    return req({"op": "tap", "key": key, "dur": dur, "sleep": sleep})

def cursor():
    req({"op": "pmem", "pa": 0x4160917B8, "size": 16, "name": "fn_picker_cur"})
    b = open(out + "/fn_picker_cur.bin", "rb").read()
    return b[0], b[1], struct.unpack_from("<H", b, 2)[0], b[10]

print("entry", cursor())
# move focus from page column back to list if needed
if cursor()[3] == 1:
    tap("right", 0.7)
# scroll/move up until fn == 0x0130
for i in range(60):
    pg, row, fn, col = cursor()
    print(i, pg, row, hex(fn), col)
    if fn == 0x0130 and col == 2:
        break
    tap("up", 0.55)
else:
    print("not found")
    sys.exit(1)
print("TARGET", cursor())
print(req({"op": "shot", "name": "fn-lumen-highlighted"}))