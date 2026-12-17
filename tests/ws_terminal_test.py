#!/usr/bin/env python3
"""WebSocket 终端会话测试：连上面板 /api/ws，在 PTY 里执行命令并确认拿到输出。
用法: python3 ws_terminal_test.py [host] [port] [panel_password]"""
import base64
import json
import os
import socket
import struct
import sys
import time

host = sys.argv[1] if len(sys.argv) > 1 else "127.0.0.1"
port = int(sys.argv[2]) if len(sys.argv) > 2 else 13000
pw = sys.argv[3] if len(sys.argv) > 3 else "ci-test-password"
auth = base64.b64encode((":" + pw).encode()).decode()


def http(method, path, body=b""):
    s = socket.create_connection((host, port), timeout=5)
    req = (f"{method} {path} HTTP/1.1\r\nHost: {host}\r\nAuthorization: Basic {auth}\r\n"
           f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n").encode() + body
    s.sendall(req)
    data = b""
    while True:
        d = s.recv(65536)
        if not d:
            break
        data += d
    return data


r = http("POST", "/api/term")
ticket = json.loads(r.split(b"\r\n\r\n", 1)[1])["ticket"]

s = socket.create_connection((host, port), timeout=5)
key = base64.b64encode(os.urandom(16)).decode()
s.sendall((f"GET /api/ws?ticket={ticket} HTTP/1.1\r\nHost: {host}:{port}\r\n"
           f"Upgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
           f"Sec-WebSocket-Version: 13\r\n\r\n").encode())
first = s.recv(4096).split(b"\r\n")[0]
assert b"101" in first, f"ws handshake failed: {first!r}"


def send(payload):
    mask = os.urandom(4)
    n = len(payload)
    if n < 126:
        hdr = bytes([0x82, 0x80 | n])
    elif n < 65536:
        hdr = bytes([0x82, 0x80 | 126]) + struct.pack("!H", n)
    else:
        hdr = bytes([0x82, 0x80 | 127]) + struct.pack("!Q", n)
    s.sendall(hdr + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))


send(b"\x01" + json.dumps({"cols": 100, "rows": 30, "cwd": "/"}).encode())
time.sleep(1)
send(b"\x00" + b"echo HELLO_TERM; id; exit\n")
time.sleep(2)
s.settimeout(2)
out = b""
try:
    while True:
        d = s.recv(65536)
        if not d:
            break
        out += d
except Exception:
    pass
assert b"HELLO_TERM" in out, "terminal output missing HELLO_TERM"
print("WS_TERMINAL_OK")
