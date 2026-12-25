"""Online setup over USB, run by setup_pico.bat: copies the firmware and the Wi-Fi to the
car, watches it go online, then opens the dashboard with the car code already filled in.

    python firmware/usb_setup.py COM5
"""
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
import time
import webbrowser
from pathlib import Path

HERE = Path(__file__).resolve().parent
DASHBOARD = "https://" + re.search(r'^CLOUD_HOST = "(.+?)"', (HERE / "main.py").read_text(encoding="utf-8"), re.M).group(1)
ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"      # same as the firmware: no 0/O or 1/I
TRIES, ONLINE_TIMEOUT_S = 4, 75


def say(text=""):
    print("      " + text if text else "", flush=True)


def ask(text):
    try:
        return input("      " + text)
    except EOFError:
        raise SystemExit("\n[error] Setup stopped.")


def yes(text):
    return ask(text + " [Y/n]: ").strip().lower() in ("", "y", "yes")


def mpremote(port, *args):
    return subprocess.run([sys.executable, "-m", "mpremote", "connect", port, *args], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                          encoding="utf-8", errors="replace")


def with_retries(action, port, *args, ok=lambda r: r.returncode == 0):
    for n in range(TRIES):
        r = mpremote(port, *args)
        if ok(r):
            return r
        if n < TRIES - 1:
            say("The Pico did not answer (it may be restarting). Retrying ...")
            time.sleep(3)
    last = (r.stderr or r.stdout).strip().splitlines()
    raise SystemExit("\n[error] Could not %s.%s\n        Close Thonny, unplug and replug the Pico, then run setup_pico.bat again."
                     % (action, " (%s)" % last[-1] if last else ""))


def missing(r):
    return "ENOENT" in r.stdout + r.stderr or "No such file" in r.stdout + r.stderr


def read_config(port):
    """The car's saved settings; {} for a new car. Never guesses when the car does not
    answer: a new car code would cut the car off from its saved dashboard."""
    r = with_retries("read the car's settings", port, "cat", ":examguard.json", ok=lambda r: r.returncode == 0 or missing(r))
    try:
        cfg = json.loads(r.stdout) if r.returncode == 0 else {}
    except ValueError:
        cfg = {}
    if len(cfg.get("code", "")) != 12:
        cfg["code"] = "".join(secrets.choice(ALPHABET) for _ in range(12))
    return cfg


def laptop_wifi():
    """(name, band) of the Wi-Fi this PC is on, or (None, '')."""
    if os.name != "nt":
        return None, ""
    try:   # its own hidden console, so UTF-8 does not change this window
        out = subprocess.run("chcp 65001 >nul & netsh wlan show interfaces", shell=True, stdin=subprocess.DEVNULL, capture_output=True, timeout=10,
                             creationflags=subprocess.CREATE_NO_WINDOW).stdout.decode("utf-8", "replace")
    except (OSError, subprocess.SubprocessError):
        return None, ""
    return parse_wifi(out)


def parse_wifi(out):
    name = re.search(r"^\s*SSID\s*:\s(.*?)\r?$", out, re.M)
    band = re.search(r":\s*([\d.,]+ GHz)\s*$", out, re.M)
    return (name.group(1) or None) if name else None, band.group(1) if band else ""


def ask_wifi(current, band):
    say()
    say("Which Wi-Fi should the car use? A phone hotspot works. It must be 2.4 GHz.")
    ssid = current if current and yes('Use the Wi-Fi this PC is on, "%s"?' % current) else None
    if ssid and band and not band.startswith("2"):
        say("Note: this PC reaches it on %s. The car needs 2.4 GHz: on a phone hotspot, choose" % band)
        say('2.4 GHz (iPhone: turn on "Maximize Compatibility"). Most home routers offer both.')
    while not ssid:
        ssid = ask("Wi-Fi name: ").strip()
        if len(ssid.encode()) > 32:
            say("A Wi-Fi name has at most 32 characters.")
            ssid = None
    while True:
        password = ask('Password for "%s" (Enter if it has none): ' % ssid)
        if not password or 8 <= len(password.encode()) <= 64:
            return {"ssid": ssid, "password": password, "confirmed": False}
        say("A Wi-Fi password has at least 8 characters. Try again.")


def send(port, cfg, firmware):
    """Copy the settings (and the firmware), then restart the car."""
    fd, tmp = tempfile.mkstemp(suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(cfg, f)
        files = ["cp", tmp, ":examguard.json"]
        if firmware:
            # secrets.py would switch the car to laptop mode
            with_retries("prepare the Pico", port, "rm", ":secrets.py", ok=lambda r: r.returncode == 0 or missing(r))
            files += ["+", "cp", str(HERE / "main.py"), ":main.py"]
        with_retries("copy the files to the Pico", port, *files)
    finally:
        os.remove(tmp)                             # it holds the Wi-Fi password
    mpremote(port, "reset")


def watch(port):
    """Read the car's own messages until it is online. Returns None, or what went wrong."""
    import serial
    end, link, failures, reason = time.time() + ONLINE_TIMEOUT_S, None, 0, "no answer from the car"
    joined = False
    try:
        while time.time() < end:
            try:
                if link is None:                   # the port disappears while the car restarts
                    link = serial.Serial(port, 115200, timeout=1)
                line = link.readline().decode("utf-8", "replace").strip()
            except (serial.SerialException, OSError):
                if link:
                    link.close()
                link = None
                time.sleep(0.5)
                continue
            if line.startswith("Wi-Fi connected"):
                joined, reason = True, "the Wi-Fi works, but the car cannot reach the internet"
                say("The car joined the Wi-Fi.")
            elif line.startswith("Connected."):
                return None
            elif line.startswith("Wi-Fi: "):
                failures, reason = failures + 1, line[7:]
                if failures == 2:                  # one failure can be a glitch
                    return reason
            elif line.startswith("Connection error") and joined:
                failures += 1
                if failures >= 4:
                    return reason
        return reason
    finally:
        if link:
            link.close()


def main(port):
    cfg = read_config(port)
    current, band = laptop_wifi()
    if not (cfg.get("ssid") and yes('Keep the Wi-Fi saved on the car, "%s"?' % cfg["ssid"])):
        cfg.update(ask_wifi(current, band))
    say()
    print("[4/4] Copying the firmware and the Wi-Fi to the car ...", flush=True)
    send(port, cfg, firmware=True)
    while True:
        say("Waiting for the car to go online (up to a minute) ...")
        problem = watch(port)
        if problem is None:
            break
        say()
        say("The car is not online: %s." % problem)
        if not yes("Enter the Wi-Fi again?"):
            say("You can also set it from a phone: join ExamGuard-Setup (password examguard).")
            return 1
        cfg.update(ask_wifi(current, band))
        send(port, cfg, firmware=False)
    code = "-".join(re.findall("....", cfg["code"]))
    print("\n ============================================================")
    print("  Your car is online. Its light is green.\n")
    print("  Car code:   %s   (keep it private)" % code)
    print("  Dashboard:  %s" % DASHBOARD)
    print("\n  The dashboard opens now with the code filled in. From now on,")
    print("  just switch the car on: it remembers this Wi-Fi.")
    print(" ============================================================", flush=True)
    webbrowser.open("%s/#car=%s" % (DASHBOARD, cfg["code"]))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
