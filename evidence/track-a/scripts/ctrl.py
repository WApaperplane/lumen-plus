#!/usr/bin/env python3
"""Send JSON commands to a live Track-A harness socket."""
import json, socket, sys
sock_path = sys.argv[1]
req = json.loads(sys.argv[2])
s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
s.connect(sock_path)
s.sendall((json.dumps(req) + "\n").encode())
f = s.makefile("rb")
line = f.readline()
print(line.decode(), end="")
s.close()