# Runs firmware/main.py on real MicroPython (Linux build) with simulated Pico hardware:
# checks the firmware's own code, TLS and WebSocket on MicroPython's libraries.
#   micropython tests/pico_micropython.py <folder for the car's files> [setup]
# "setup" serves the Wi-Fi setup page on ports 8180 (web) and 8153 (DNS).
import os
import sys
import time

folder = sys.argv[1]
src = open("firmware/main.py").read()
last_feed = time.ticks_ms()


class Any:
    """Accepts every call; stands in for pins, PWM and I2C."""
    def __init__(self, *a, **k): self.v = k.get("value", 0)
    def value(self, v=None):
        if v is None:
            return self.v
        self.v = v
    def freq(self, *a): pass
    def duty_u16(self, *a): pass
    def scan(self): return []
    def read_u16(self): return 33500 + (time.ticks_us() & 31)


class Pin(Any):
    OUT, IN, PULL_DOWN = 1, 0, 2


class WDT:
    def __init__(self, timeout): self.t, self.last, self.worst = timeout, time.ticks_ms(), 0
    def feed(self):
        gap = time.ticks_diff(time.ticks_ms(), self.last)
        if gap > self.worst:
            self.worst = gap
            print("longest gap between watchdog feeds:", gap, "ms", "WATCHDOG RESET" if gap > self.t else "")
        self.last = time.ticks_ms()


class Machine:
    Pin, PWM, ADC, I2C, WDT = Pin, Any, Any, Any, WDT
    @staticmethod
    def reset():
        print("RESET")
        sys.exit(0)
    @staticmethod
    def time_pulse_us(*a): return 5820


class WLAN:
    PM_NONE = 0
    def __init__(self, kind): self.ok = False
    def active(self, v=None): return True
    def config(self, *a, **k): pass
    def scan(self): return [(b"School <WiFi>", b"", 1, -50, 3, 0)]
    def connect(self, ssid, pw): self.ok = True
    def disconnect(self): self.ok = False
    def isconnected(self): return self.ok
    def status(self): return 3
    def ifconfig(self): return ("192.168.1.50",)


class Network:
    STA_IF, AP_IF = 0, 1


Network.WLAN = WLAN


class Radio:
    def active(self, v): pass
    def irq(self, h): pass
    def gap_scan(self, *a): pass


class Bluetooth:
    BLE = Radio


class Ssl:
    """The Pico's ssl module is a thin wrapper around tls; Ubuntu's build has only tls."""
    import tls
    PROTOCOL_TLS_CLIENT, CERT_NONE = tls.PROTOCOL_TLS_CLIENT, tls.CERT_NONE
    SSLContext = tls.SSLContext


sys.modules["ssl"] = Ssl
sys.modules["machine"] = Machine
sys.modules["network"] = Network
sys.modules["bluetooth"] = Bluetooth
if "setup" in sys.argv:   # ports a normal user may open; Linux wants packed addresses
    for old, new in ((80, 8180), (53, 8153)):
        line = '("0.0.0.0", %d)' % old
        assert line in src
        src = src.replace(line, 'socket.getaddrinfo("0.0.0.0", %d)[0][-1]' % new)
src = src.replace(".sendall(", ".write(")   # the Linux build has no sendall; write also sends everything
# one status line a second instead of silence
src = src.replace("            link.send(json.dumps(frame))\n",
                  "            link.send(json.dumps(frame))\n            if seq % 50 == 0: print('frame', seq, 'silent for', frames_since_rx)\n")
try:
    os.mkdir(folder)
except OSError:
    pass
os.chdir(folder)
exec(src, {"__name__": "__main__"})
