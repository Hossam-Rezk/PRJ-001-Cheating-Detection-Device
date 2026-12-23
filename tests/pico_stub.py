"""Runs firmware/main.py on a PC with simulated Pico hardware.

    python tests/pico_stub.py <folder for the car's files> [host:port of a plain-HTTP server]

Without host:port it connects to the real CLOUD_HOST over TLS. This checks the logic,
not MicroPython itself. Drives in range of "AirPods with a magnet" from 12 s after start (STUB_NEAR).
"""
import os
import random
import select as real_select
import socket as real_socket
import ssl as real_ssl
import sys
import time
import types
from pathlib import Path

FIRMWARE = Path(__file__).resolve().parents[1] / "firmware" / "main.py"
folder, target = sys.argv[1], (sys.argv[2] if len(sys.argv) > 2 else None)
WEB_PORT, DNS_PORT = int(os.environ.get("STUB_WEB", 9180)), int(os.environ.get("STUB_DNS", 9153))
START = time.monotonic()
NEAR = float(os.environ.get("STUB_NEAR", 12))   # when the target comes into range
near = lambda: NEAR < time.monotonic() - START < NEAR + 8


def module(name, **kw):
    m = types.ModuleType(name)
    m.__dict__.update(kw)
    sys.modules[name] = m
    return m


class Pin:
    OUT, IN, PULL_DOWN = 1, 0, 2

    def __init__(self, n, *a, value=0, **k):
        self.n, self.v = n, value

    def value(self, v=None):
        if v is None:
            return self.v
        if self.n == 11 and v != self.v:
            print("LED red", v, flush=True)
        self.v = v


class PWM:
    def __init__(self, pin): pass
    def freq(self, f): pass
    def duty_u16(self, d): pass


class ADC:
    def __init__(self, n): pass
    def read_u16(self): return int(33500 + random.gauss(0, 25) + (4000 if near() else 0))


class I2C:
    def __init__(self, *a, **k): pass
    def scan(self): return []


class WDT:
    """The real one resets the board after 8 s without feed(): report it here."""
    def __init__(self, timeout): self.t, self.last = timeout / 1000, time.monotonic()
    def feed(self):
        now = time.monotonic()
        if now - self.last > self.t:
            print("WATCHDOG RESET", flush=True)
            os._exit(3)
        self.last = now


def reset():
    print("RESET", flush=True)
    os.execv(sys.executable, [sys.executable] + sys.argv) if os.name != "nt" else os._exit(42)


module("machine", Pin=Pin, PWM=PWM, ADC=ADC, I2C=I2C, WDT=WDT, reset=reset,
       time_pulse_us=lambda *a: (time.sleep(0.003), 5820)[1])


class WLAN:
    PM_NONE = 0

    def __init__(self, kind): self.kind, self.ok = kind, False
    def active(self, v=None): return True
    def config(self, **k): pass
    def scan(self): return [(b"School <WiFi>", b"", 1, -50, 3, 0), (b"Hotspot", b"", 1, -70, 3, 0)]
    def connect(self, ssid, pw): self.ok = pw == "right-password"; print("JOIN", ssid, self.ok, flush=True)
    def disconnect(self): self.ok = False
    def isconnected(self): return self.ok
    def status(self): return 3 if self.ok else -3
    def ifconfig(self): return ("192.168.1.50",)


module("network", WLAN=WLAN, STA_IF=0, AP_IF=1, STAT_WRONG_PASSWORD=-3)


class BLE:
    def active(self, v): pass
    def irq(self, h): self.h = h
    def gap_scan(self, *a):
        if near():
            return
        import threading

        def adverts():
            while True:
                time.sleep(0.2)
                if near():
                    adv = bytes([14, 0xFF]) + bytes.fromhex("4c000719010e2075aa30010000")
                    self.h(5, (0, memoryview(b"\x01\x02\x03\x04\x05\x06"), 0, -42, memoryview(adv)))
        if not getattr(self, "t", None):
            self.t = threading.Thread(target=adverts, daemon=True)
            self.t.start()


module("bluetooth", BLE=BLE)
import binascii  # noqa: E402

module("ubinascii", hexlify=lambda b, s=None: binascii.hexlify(b, s) if s else binascii.hexlify(b),
       unhexlify=binascii.unhexlify, b2a_base64=binascii.b2a_base64)

time.ticks_ms = lambda: int(time.monotonic() * 1000)
time.ticks_diff = lambda a, b: a - b
time.sleep_ms = lambda n: time.sleep(n / 1000)
time.sleep_us = lambda n: None


class Sock(real_socket.socket):
    def bind(self, addr):
        super().bind(("127.0.0.1", {80: WEB_PORT, 53: DNS_PORT}[addr[1]]))

    def connect(self, addr):
        super().connect((target.split(":")[0], int(target.split(":")[1])) if target else addr)


class Poll:
    """select.poll does not exist on Windows."""
    def __init__(self): self.s = []
    def register(self, s, ev): self.s.append(s)
    def poll(self, ms):
        return [(s, 1) for s in real_select.select(self.s, [], [], ms / 1000)[0]]


sock_mod = module("socket", **{k: v for k, v in vars(real_socket).items() if not k.startswith("__")})
sock_mod.socket = Sock
if target:
    sock_mod.getaddrinfo = lambda *a: [(0, 0, 0, "", ("127.0.0.1", 0))]
module("select", poll=Poll, POLLIN=1, POLLHUP=16, POLLERR=8)

class TlsSocket:
    """MicroPython's non-blocking stream calls: None = nothing now, b'' = closed."""
    def __init__(self, s): self.s = s
    def setblocking(self, b): self.s.setblocking(b)
    def close(self): self.s.close()

    def read(self, n):
        try:
            return self.s.recv(n)
        except (BlockingIOError, real_ssl.SSLWantReadError):
            return None

    def write(self, b):
        try:
            return self.s.send(b)
        except (BlockingIOError, real_ssl.SSLWantWriteError):
            return None


class SSLContext:
    def __init__(self, proto): self.verify_mode = None

    def wrap_socket(self, raw, server_hostname):
        if target:
            return TlsSocket(raw)
        ctx = real_ssl.create_default_context()
        return TlsSocket(ctx.wrap_socket(raw, server_hostname=server_hostname))


module("ssl", SSLContext=SSLContext, PROTOCOL_TLS_CLIENT=1, CERT_NONE=0)
module("secrets")   # no secrets.py on the car: cloud mode

os.makedirs(folder, exist_ok=True)
os.chdir(folder)
src = FIRMWARE.read_text(encoding="utf-8")
exec(compile(src, str(FIRMWARE), "exec"), {"__name__": "__main__"})
