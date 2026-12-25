"""Setup over USB (firmware/usb_setup.py) with a simulated Pico."""
import json
import sys
import types
from pathlib import Path
from subprocess import CompletedProcess

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "firmware"))
import usb_setup  # noqa: E402


@pytest.fixture
def car(monkeypatch):
    c = types.SimpleNamespace(files={}, busy=0, answers=[], opened=[], wifi=("Hotspot", "right-password"))

    def mpremote(port, *a):
        if c.busy:
            c.busy -= 1
            return CompletedProcess(a, 1, "", "could not enter raw repl")
        if a[0] in ("cat", "rm") and a[1][1:] not in c.files:
            return CompletedProcess(a, 1, "", "cp: OSError: [Errno 2] ENOENT")
        if a[0] == "cat":
            return CompletedProcess(a, 0, c.files[a[1][1:]], "")
        if a[0] == "rm":
            del c.files[a[1][1:]]
        while a and a[0] == "cp":
            c.files[a[2][1:]] = Path(a[1]).read_text(encoding="utf-8"); c.tmp = a[1] if a[2] == ":examguard.json" else c.tmp
            a = a[4:]
        return CompletedProcess(a, 0, "", "")

    class Serial:
        opens = 0

        def __init__(self, *a, **k):
            Serial.opens += 1
            if Serial.opens % 2:
                raise serial.SerialException("port is gone while the car restarts")
            cfg = json.loads(c.files["examguard.json"])
            ok = (cfg["ssid"], cfg["password"]) == c.wifi
            self.out = ["Calibrating"] + (["Wi-Fi connected, IP: 1.2.3.4", "Connected. Streaming frames."] if ok
                                          else ["Wi-Fi: wrong password"] * 2)

        def readline(self): return (self.out.pop(0) + "\r\n").encode()
        def close(self): pass

    serial = types.ModuleType("serial")
    serial.Serial, serial.SerialException = Serial, OSError
    monkeypatch.setitem(sys.modules, "serial", serial)
    monkeypatch.setattr(usb_setup, "mpremote", mpremote)
    monkeypatch.setattr(usb_setup.time, "sleep", lambda s: None)
    monkeypatch.setattr(usb_setup, "laptop_wifi", lambda: ("Hotspot", "2.4 GHz"))
    monkeypatch.setattr(usb_setup.webbrowser, "open", c.opened.append)
    monkeypatch.setattr("builtins.input", lambda q: c.answers.pop(0))
    return c


def saved(car): return json.loads(car.files["examguard.json"])


def test_new_car(car):
    car.files["secrets.py"] = "laptop mode"
    car.answers = ["", "short", "right-password"]
    assert usb_setup.main("COM5") == 0
    cfg = saved(car)
    assert (cfg["ssid"], cfg["password"], cfg["confirmed"], len(cfg["code"])) == ("Hotspot", "right-password", False, 12)
    assert car.opened == ["https://examguard-rover.vercel.app/#car=" + cfg["code"]]
    assert "main.py" in car.files and "secrets.py" not in car.files
    assert not Path(car.tmp).exists()        # no Wi-Fi password left on the PC


def test_wrong_password_then_right(car):
    car.answers = ["n", "Hotspot", "wrong-password", "", "", "right-password"]
    assert usb_setup.main("COM5") == 0
    assert saved(car)["password"] == "right-password"


def test_keeps_code_and_wifi(car):
    car.files["examguard.json"] = json.dumps({"code": "ABCDEFGH2345", "ssid": "Hotspot", "password": "right-password", "confirmed": True})
    car.busy, car.answers = 2, [""]
    assert usb_setup.main("COM5") == 0
    assert saved(car)["code"] == "ABCDEFGH2345" and saved(car)["password"] == "right-password"


def test_silent_car_does_not_lose_its_code(car):
    car.files["examguard.json"] = before = json.dumps({"code": "ABCDEFGH2345"})
    car.busy = 99
    with pytest.raises(SystemExit, match="Could not read"):
        usb_setup.main("COM5")
    assert car.files["examguard.json"] == before


def test_windows_wifi_text():
    text = "    SSID                   : Sam\u2019s iPhone\r\n    AP BSSID               : aa:bb\r\n    Band                   : 5 GHz\r\n"
    assert usb_setup.parse_wifi(text) == ("Sam\u2019s iPhone", "5 GHz")
    assert usb_setup.parse_wifi("There is no wireless interface") == (None, "")
