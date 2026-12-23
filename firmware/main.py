# ExamGuard Rover - Raspberry Pi Pico 2 W firmware (protocol v2)
#
# Streams JSON frames to the server and receives newline-delimited commands back.
# Two ways to connect:
#   cloud  (default)  secure WebSocket to CLOUD_HOST. Wi-Fi is set from a phone: the
#                     car opens its own "ExamGuard-Setup" network when it needs one.
#   laptop            plain TCP to server/run.py, when secrets.py sets SERVER_IP.
#
# Frame (Pico -> server), one JSON object per line:
#   {"fw":"2.2","seq":n,"t":ticks_ms,"hall":[8 x u16],"hall_analog":u16,
#    "hall_baseline":u16,"hall_diff":u16,"hall_digital":0|1,"calib_ok":bool,
#    "distance_cm":float,"distance_ok":bool,
#    "mag":[x,y,z] (microtesla),"mag_ok":bool,"mag_chip":"QMC5883L|HMC5883L|QMC5883P|",
#    "motor":"F|B|L|R|S","speed":0-100,
#    "status":"safe|warning_field_change|obstacle_close|danger_magnet|sensor_fault",
#    "ble":[{"mac":..,"name":..,"rssi":..,"mfg":"hex","app":int,
#            "uuids":["fe2c",..] (16-bit service ids),"age":ms}]}
#
#   hall_digital is normalised: 1 always means "magnet detected", whatever the
#   KY-024 board's output polarity (see HALL_ACTIVE_LEVEL).
#
# Commands (server -> Pico), one per line:
#   F|B|L|R|S [speed%]   drive (deadman: auto-stop if not refreshed in 600 ms)
#   C                    re-calibrate hall baseline (keep magnets away)
#   A 0|1                server-side alert indicator (red LED)
#   Z 0|1                enable buzzer (default off = silent exam mode)
#   T <u16>              set the on-car hall warning threshold (default 2000)
#   X                    connect again now (the cloud renews connections every few minutes)

import machine
import network
import socket
import select
import time
import json
import gc
import bluetooth
import ubinascii
import os
import ssl

# ==========================================
# 1. Network & Server Configuration
# ==========================================
CLOUD_HOST = "examguard-rover.vercel.app"
CONFIG_FILE = "examguard.json"   # Wi-Fi and car code, written by the setup page
SETUP_SSID = "ExamGuard-Setup"
SETUP_PASSWORD = "examguard"     # at least 8 characters
SETUP_IDLE_MS = 180000           # setup page unused this long: try the saved Wi-Fi again

# Laptop mode only: a file called secrets.py on the Pico (kept out of git) with
#   WIFI_SSID = "..."
#   WIFI_PASSWORD = "..."
#   SERVER_IP = "10.238.10.107"    # laptop address, printed by server/run.py
try:
    from secrets import WIFI_SSID, WIFI_PASSWORD, SERVER_IP
except ImportError:
    WIFI_SSID = WIFI_PASSWORD = SERVER_IP = None

SERVER_PORT = 8080

FW_VERSION = "3.0"
FRAME_PERIOD_MS = 100        # ~10 frames per second
HALL_BURST = 8               # hall samples per frame (for variance features)
HALL_WARN_DIFF = 2000        # default on-car warning threshold (server may override with T)
HALL_ACTIVE_LEVEL = 1        # KY-024 DO level that means "magnet". Many boards pull DO LOW
                             # on detection: hold a magnet to the sensor and set 0 if needed.
CALIB_SAMPLES = 20
CALIB_MAX_SPREAD = 1500      # max-min of calibration samples; above this a magnet is likely near
CALIB_ATTEMPTS = 3
DEADMAN_MS = 600             # stop motors if no drive command for this long
REVERSE_PAUSE_MS = 60        # brief stop when changing direction (protects the L298N)
OBSTACLE_CM = 15.0           # local reflex: refuse to drive forward closer than this
ECHO_TIMEOUT_US = 15000      # ~2.5 m max range; longer pulses count as "path clear"
MAX_RANGE_CM = 250.0         # reported when nothing is in range
ECHO_FAIL_LIMIT = 5          # consecutive missing echoes before the sensor is declared faulty
MAG_SDA_PIN = 4              # GY-271 compass on I2C bus 0
MAG_SCL_PIN = 5
MAG_FAIL_LIMIT = 5           # consecutive failed reads before the compass is declared faulty
MAG_RETRY_FRAMES = 50        # while faulty or missing, look for it again every ~5 s
BLE_STALE_MS = 8000          # forget BLE devices not heard for this long
BLE_MAX_DEVICES = 40         # table size (protects RAM in crowded rooms)
BLE_MAX_REPORT = 12          # strongest N devices per frame (keeps frames small)
BLE_MAX_UUIDS = 6            # 16-bit service ids remembered per device
BLE_SCAN_INTERVAL_US = 30000
BLE_SCAN_WINDOW_US = 15000   # 50% duty: leaves radio time for Wi-Fi (shared CYW43 chip)
BLE_ACTIVE_SCAN = True       # request scan responses (that is where most device names are)
BLE_SILENCE_RESTART_MS = 20000

WIFI_RETRY_MS = 15000        # re-issue wlan.connect() if not connected after this long
SOCK_CONNECT_TIMEOUT_S = 4
CLOUD_START_TIMEOUT_MS = 20000   # the first connection may have to wake the server up
SOCK_SEND_TIMEOUT_S = 0.5    # a send that blocks longer drops the session (motors stop)
SERVER_SILENCE_FRAMES = 30   # server replies to every frame; ~3 s of frames with no reply
                             # means a dead link (counted in frames so a long calibration
                             # does not look like silence)

# Hardware watchdog: resets the Pico if the main loop hangs (motors stop on reboot).
# NOTE: once started it cannot be stopped. If you interrupt the program from Thonny,
# the board will reboot after WDT_TIMEOUT_MS. Set to False while developing.
USE_WATCHDOG = True
WDT_TIMEOUT_MS = 8000        # RP2040/RP2350 maximum is ~8.3 s

# ==========================================
# 2. Hardware Pin Definitions
# ==========================================
# Motor Driver (L298N) - set up first so the motors are off as early as possible
ENA = machine.PWM(machine.Pin(16))
IN1 = machine.Pin(17, machine.Pin.OUT, value=0)
IN2 = machine.Pin(18, machine.Pin.OUT, value=0)
IN3 = machine.Pin(7, machine.Pin.OUT, value=0)
IN4 = machine.Pin(8, machine.Pin.OUT, value=0)
ENB = machine.PWM(machine.Pin(9))
ENA.freq(1000)
ENB.freq(1000)
ENA.duty_u16(0)
ENB.duty_u16(0)
DEFAULT_SPEED_PCT = 70       # 70% of 65535 ~= 45000 (the original default)

buzzer = machine.Pin(10, machine.Pin.OUT, value=0)
red = machine.Pin(11, machine.Pin.OUT, value=0)
green = machine.Pin(12, machine.Pin.OUT, value=0)
yellow = machine.Pin(13, machine.Pin.OUT, value=0)

# KY-024 Hall Effect Sensor
hall_analog = machine.ADC(26)
hall_digital = machine.Pin(27, machine.Pin.IN)
hall_baseline = 33500
hall_warn_diff = HALL_WARN_DIFF
calib_ok = False

# HC-SR04 Ultrasonic Sensor
# The HC-SR04 echo pin outputs 5 V. Use a voltage divider (e.g. 1k / 2k) into GP15.
trig = machine.Pin(14, machine.Pin.OUT, value=0)
echo = machine.Pin(15, machine.Pin.IN, machine.Pin.PULL_DOWN)  # unplugged sensor reads low
dist_history = []            # last 3 readings, median-filtered
dist_fail_count = 0
last_distance = MAX_RANGE_CM

# Runtime state
motor_cmd = 'S'
motor_speed = 0
last_drive_ms = 0
server_alert = False
buzzer_enabled = False
led_mode = None
wdt = None

def feed_wdt():
    if wdt is not None:
        wdt.feed()

def sleep_ms_fed(ms):
    """Sleep while keeping the watchdog fed."""
    while ms > 0:
        step = 500 if ms > 500 else ms
        time.sleep_ms(step)
        feed_wdt()
        ms -= step

# ==========================================
# 3. Indicators & Sensors
# ==========================================
# LED modes: 'connecting' (yellow solid), 'safe' (green), 'warning' (yellow blinking),
#            'alert' (red, + buzzer if enabled), 'fault' (red + yellow)
def set_leds(mode):
    global led_mode
    if mode == 'warning':
        # blink at 2 Hz; folded into the mode so the pins are only written on change
        mode = 'warning_on' if (time.ticks_ms() // 250) % 2 else 'warning_off'
    if mode == led_mode:
        return
    led_mode = mode
    r = y = g = b = 0
    if mode == 'safe':
        g = 1
    elif mode in ('connecting', 'warning_on'):
        y = 1
    elif mode == 'alert':
        r = 1
        b = 1 if buzzer_enabled else 0
    elif mode == 'fault':
        r = y = 1
    red.value(r)
    yellow.value(y)
    green.value(g)
    buzzer.value(b)

def calibrate_hall_sensor(samples=CALIB_SAMPLES):
    """Average the hall output with no magnets near. Retries if the reading is
    unstable (a magnet or phone nearby). Returns True when the baseline is trusted."""
    global hall_baseline, calib_ok
    print("Calibrating KY-024 Hall Sensor... Keep magnets away.")
    set_leds('connecting')
    best = None
    for attempt in range(CALIB_ATTEMPTS):
        vals = []
        for _ in range(samples):
            vals.append(hall_analog.read_u16())
            time.sleep_ms(50)
            feed_wdt()
        spread = max(vals) - min(vals)
        mean = sum(vals) // len(vals)
        if best is None or spread < best[1]:
            best = (mean, spread)
        if spread <= CALIB_MAX_SPREAD:
            break
        print("Calibration unstable (spread %d), retrying..." % spread)
    hall_baseline, spread = best
    calib_ok = spread <= CALIB_MAX_SPREAD
    print("Calibration done. Baseline:", hall_baseline, "spread:", spread,
          "" if calib_ok else "(UNSTABLE - move magnets away and send C)")
    return calib_ok

def read_hall_burst(n=HALL_BURST):
    out = []
    for _ in range(n):
        out.append(hall_analog.read_u16())
        time.sleep_us(1500)
    return out

def magnet_detected():
    return 1 if hall_digital.value() == HALL_ACTIVE_LEVEL else 0

def _median(vals):
    s = sorted(vals)
    return s[len(s) // 2]

def update_distance():
    """One ping per frame (at most ~15 ms), median of the last 3 readings.

    Returns (distance_cm, sensor_ok). A pulse longer than the timeout means
    nothing in range (MAX_RANGE_CM). No echo pulse at all, repeatedly, means the
    sensor is disconnected or broken: sensor_ok becomes False."""
    global dist_fail_count, last_distance
    if echo.value():
        # previous echo pulse has not ended yet: skip this ping
        reading = None
        dist_fail_count += 1
    else:
        trig.value(0)
        time.sleep_us(2)
        trig.value(1)
        time.sleep_us(10)
        trig.value(0)
        duration = machine.time_pulse_us(echo, 1, ECHO_TIMEOUT_US)
        if duration == -2:           # echo never went high
            reading = None
            dist_fail_count += 1
        elif duration == -1:         # echo longer than the timeout: path clear
            reading = MAX_RANGE_CM
            dist_fail_count = 0
        else:
            reading = (duration / 2) / 29.1
            if reading < 2.0:
                reading = 2.0        # below the sensor's minimum range: treat as touching
            elif reading > MAX_RANGE_CM:
                reading = MAX_RANGE_CM
            dist_fail_count = 0
    if reading is not None:
        dist_history.append(reading)
        if len(dist_history) > 3:
            dist_history.pop(0)
        last_distance = round(_median(dist_history), 1)
    return last_distance, dist_fail_count < ECHO_FAIL_LIMIT

# ==========================================
# 3b. GY-271 compass / magnetometer (I2C)
# ==========================================
# GY-271 (HW-246) boards carry one of three chips that need different code.
# The chip is found from its I2C address. Readings are reported in microtesla.
# The car works without the compass: if it is missing, "mag_ok" is false.
_MAG_CHIPS = {0x0D: "QMC5883L", 0x1E: "HMC5883L", 0x2C: "QMC5883P"}
mag_i2c = None
mag_addr = 0
mag_chip = ""
mag_fail_count = MAG_FAIL_LIMIT      # "not ok" until the first good reading
mag_retry_in = 0
mag_last = [0.0, 0.0, 0.0]
_mag_buf = bytearray(6)

def _s16(lo, hi):
    v = lo | (hi << 8)
    return v - 65536 if v & 0x8000 else v

def mag_init():
    """Find and configure the compass. Returns True when a known chip answers."""
    global mag_i2c, mag_addr, mag_chip
    mag_chip = ""
    try:
        if mag_i2c is None:
            mag_i2c = machine.I2C(0, sda=machine.Pin(MAG_SDA_PIN), scl=machine.Pin(MAG_SCL_PIN), freq=100000)
        found = mag_i2c.scan()
        for addr in (0x0D, 0x1E, 0x2C):
            if addr not in found:
                continue
            if addr == 0x0D:      # QMC5883L: continuous, 50 Hz, +-8 gauss, 512x oversampling
                mag_i2c.writeto_mem(addr, 0x0B, b'\x01')
                mag_i2c.writeto_mem(addr, 0x09, b'\x15')
            elif addr == 0x1E:    # HMC5883L: 8-sample average, 75 Hz, +-4.7 gauss, continuous
                mag_i2c.writeto_mem(addr, 0x00, b'\x78')
                mag_i2c.writeto_mem(addr, 0x01, b'\xA0')
                mag_i2c.writeto_mem(addr, 0x02, b'\x00')
            else:                 # QMC5883P: +-8 gauss, normal mode, 200 Hz
                mag_i2c.writeto_mem(addr, 0x29, b'\x06')
                mag_i2c.writeto_mem(addr, 0x0B, b'\x08')
                mag_i2c.writeto_mem(addr, 0x0A, b'\xCD')
            mag_addr = addr
            mag_chip = _MAG_CHIPS[addr]
            print("Compass: %s found at 0x%02x" % (mag_chip, addr))
            return True
        print("Compass: not found. I2C devices seen:", [hex(a) for a in found])
    except Exception as e:
        print("Compass: init failed:", e)
    return False

def read_mag():
    """Returns ([x, y, z] in microtesla, ok). Never raises."""
    global mag_fail_count, mag_retry_in, mag_last, mag_chip
    if not mag_chip:
        mag_retry_in -= 1
        if mag_retry_in <= 0:
            mag_retry_in = MAG_RETRY_FRAMES
            mag_init()
        return mag_last, False
    try:
        b = _mag_buf
        if mag_addr == 0x0D:      # X, Y, Z, low byte first; 3000 counts per gauss
            mag_i2c.readfrom_mem_into(mag_addr, 0x00, b)
            x = _s16(b[0], b[1]) / 30.0
            y = _s16(b[2], b[3]) / 30.0
            z = _s16(b[4], b[5]) / 30.0
        elif mag_addr == 0x1E:    # X, Z, Y, high byte first; 390 counts per gauss
            mag_i2c.readfrom_mem_into(mag_addr, 0x03, b)
            x = _s16(b[1], b[0]) / 3.9
            z = _s16(b[3], b[2]) / 3.9
            y = _s16(b[5], b[4]) / 3.9
        else:                     # QMC5883P: X, Y, Z, low byte first; 3750 counts per gauss
            mag_i2c.readfrom_mem_into(mag_addr, 0x01, b)
            x = _s16(b[0], b[1]) / 37.5
            y = _s16(b[2], b[3]) / 37.5
            z = _s16(b[4], b[5]) / 37.5
        mag_last = [round(x, 1), round(y, 1), round(z, 1)]
        mag_fail_count = 0
    except Exception:
        mag_fail_count += 1
        if mag_fail_count >= MAG_FAIL_LIMIT * 4:
            # gone for a while: forget the chip and look for it again later
            mag_chip = ""
            mag_retry_in = MAG_RETRY_FRAMES
    return mag_last, mag_fail_count < MAG_FAIL_LIMIT

# ==========================================
# 4. Motor Control
# ==========================================
def _set_bridge(cmd):
    if cmd == 'F':
        IN1.value(1); IN2.value(0); IN3.value(1); IN4.value(0)
    elif cmd == 'B':
        IN1.value(0); IN2.value(1); IN3.value(0); IN4.value(1)
    elif cmd == 'R':
        IN1.value(0); IN2.value(1); IN3.value(1); IN4.value(0)
    elif cmd == 'L':
        IN1.value(1); IN2.value(0); IN3.value(0); IN4.value(1)
    else:
        IN1.value(0); IN2.value(0); IN3.value(0); IN4.value(0)

def move_car(cmd, speed_pct=DEFAULT_SPEED_PCT):
    global motor_cmd, motor_speed
    speed_pct = max(0, min(100, speed_pct))
    if cmd not in ('F', 'B', 'L', 'R') or speed_pct == 0:
        cmd, speed_pct = 'S', 0
    duty = int(65535 * speed_pct / 100)
    if cmd != 'S' and motor_cmd != 'S' and cmd != motor_cmd:
        # direction change: coast briefly instead of reversing the bridge instantly
        ENA.duty_u16(0)
        ENB.duty_u16(0)
        _set_bridge('S')
        time.sleep_ms(REVERSE_PAUSE_MS)
    if cmd == 'S':
        ENA.duty_u16(0)
        ENB.duty_u16(0)
        _set_bridge('S')
    else:
        _set_bridge(cmd)
        ENA.duty_u16(duty)
        ENB.duty_u16(duty)
    motor_cmd = cmd
    motor_speed = speed_pct

# ==========================================
# 5. Bluetooth Radar (background scanner)
# ==========================================
_IRQ_SCAN_RESULT = 5
_IRQ_SCAN_DONE = 6
ble = bluetooth.BLE()
ble.active(True)
ble_devices = {}   # addr bytes -> [name, rssi, mfg, app, seen, uuids]
ble_restart_needed = False
ble_stopping = False       # True while we stop the scan ourselves (ignore that SCAN_DONE)
ble_last_result_ms = time.ticks_ms()

def parse_adv(payload, uuids=None):
    """Return (name, manufacturer-data hex, appearance) from an AD payload.
    16-bit service ids (service lists and service data) are added to uuids."""
    name = None
    mfg = None
    app = -1
    i = 0
    n = len(payload)
    while i + 1 < n:
        length = payload[i]
        if length == 0 or i + 1 + length > n:
            break
        ad_type = payload[i + 1]
        if ad_type in (0x08, 0x09):
            name = bytes(payload[i + 2:i + 1 + length]).decode('utf-8', 'ignore')
        elif ad_type == 0xFF and length >= 3:
            # company id (little endian) + first bytes of payload
            mfg = ubinascii.hexlify(bytes(payload[i + 2:i + 2 + min(16, length - 1)])).decode()
        elif ad_type == 0x19 and length >= 3:
            app = payload[i + 2] | (payload[i + 3] << 8)
        elif uuids is not None and ad_type in (0x02, 0x03, 0x16) and length >= 3:
            # 0x02/0x03: list of 16-bit service ids; 0x16: service data (id first)
            last = i + 2 if ad_type == 0x16 else i + length - 1
            j = i + 2
            while j <= last and len(uuids) < BLE_MAX_UUIDS:
                u = '%04x' % (payload[j] | (payload[j + 1] << 8))
                if u not in uuids:
                    uuids.append(u)
                j += 2
        i += 1 + length
    return name, mfg, app

def _evict_weakest(rssi):
    """Table full: drop the weakest device if the new one is stronger.
    Returns True if a slot was freed."""
    weakest_key = None
    weakest_rssi = 0
    for k, d in ble_devices.items():
        if weakest_key is None or d[1] < weakest_rssi:
            weakest_key, weakest_rssi = k, d[1]
    if weakest_key is not None and rssi > weakest_rssi:
        del ble_devices[weakest_key]
        return True
    return False

def ble_irq(event, data):
    global ble_restart_needed, ble_last_result_ms, ble_stopping
    if event == _IRQ_SCAN_DONE:
        if ble_stopping:
            ble_stopping = False       # our own stop, a new scan is already running
        else:
            ble_restart_needed = True  # scan ended unexpectedly
        return
    if event != _IRQ_SCAN_RESULT:
        return
    addr_type, addr, adv_type, rssi, adv_data = data
    now = time.ticks_ms()
    ble_last_result_ms = now
    key = bytes(addr)          # data buffers are reused after the IRQ: copy now
    dev = ble_devices.get(key)
    if dev is None:
        if len(ble_devices) >= BLE_MAX_DEVICES and not _evict_weakest(rssi):
            return
        dev = ['Unknown', rssi, '', -1, now, []]
        ble_devices[key] = dev
    dev[1] = rssi
    dev[4] = now
    name, mfg, app = parse_adv(adv_data, dev[5])
    if name:
        dev[0] = name
    if mfg:
        dev[2] = mfg
    if app >= 0:
        dev[3] = app

def start_ble_scan():
    global ble_restart_needed, ble_last_result_ms
    ble_restart_needed = False
    ble_last_result_ms = time.ticks_ms()
    try:
        ble.gap_scan(0, BLE_SCAN_INTERVAL_US, BLE_SCAN_WINDOW_US, BLE_ACTIVE_SCAN)
    except OSError as e:
        print("BLE scan start failed:", e)
        ble_restart_needed = True

def ble_maintain():
    """Restart the scan if it stopped or has gone silent."""
    global ble_stopping
    if ble_restart_needed:
        start_ble_scan()         # scan already ended: just start a new one
    elif time.ticks_diff(time.ticks_ms(), ble_last_result_ms) > BLE_SILENCE_RESTART_MS:
        ble_stopping = True
        try:
            ble.gap_scan(None)   # stop the (possibly stuck) scan first
        except OSError:
            ble_stopping = False
        start_ble_scan()

def ble_snapshot():
    now = time.ticks_ms()
    out = []
    for key in list(ble_devices.keys()):
        d = ble_devices.get(key)
        if d is None:
            continue
        age = time.ticks_diff(now, d[4])
        if age > BLE_STALE_MS:
            del ble_devices[key]
            continue
        out.append({'mac': ubinascii.hexlify(key, ':').decode(), 'name': d[0], 'rssi': d[1],
                    'mfg': d[2], 'app': d[3], 'uuids': list(d[5]), 'age': age})
    out.sort(key=lambda x: -x['rssi'])
    return out[:BLE_MAX_REPORT]

ble.irq(ble_irq)

# ==========================================
# 6. Wi-Fi
# ==========================================
wlan = network.WLAN(network.STA_IF)

_WIFI_STATUS = {
    getattr(network, 'STAT_WRONG_PASSWORD', -3): "wrong password",
    getattr(network, 'STAT_NO_AP_FOUND', -2): "network not found",
    getattr(network, 'STAT_CONNECT_FAIL', -1): "connection failed",
}

def init_wifi():
    wlan.active(True)
    try:
        # disable Wi-Fi power saving: lower and steadier latency
        wlan.config(pm=getattr(network.WLAN, 'PM_NONE', 0xa11140))
    except Exception as e:
        print("Could not disable Wi-Fi power save:", e)
    try:
        # force the SMPS into PWM mode: less supply ripple, quieter ADC readings
        machine.Pin("WL_GPIO1", machine.Pin.OUT).value(1)
    except Exception:
        pass

def try_wifi(ssid, password):
    """One connection attempt. Returns None when connected, else the reason."""
    print("Connecting to", ssid)
    try:
        wlan.disconnect()
    except Exception:
        pass
    wlan.connect(ssid, password)
    t0 = time.ticks_ms()
    reason = "no answer from the network"
    while time.ticks_diff(time.ticks_ms(), t0) < WIFI_RETRY_MS:
        if wlan.isconnected():
            print("Wi-Fi connected, IP:", wlan.ifconfig()[0])
            return None
        st = wlan.status()
        if st in _WIFI_STATUS:
            reason = _WIFI_STATUS[st]
            break
        sleep_ms_fed(250)
    print("Wi-Fi:", reason)
    return reason

def connect_wifi():
    if wlan.isconnected():
        return
    set_leds('connecting')
    failures = 0
    while True:
        if SERVER_IP:
            reason = try_wifi(WIFI_SSID, WIFI_PASSWORD)
        else:
            reason = try_wifi(config["ssid"], config["password"])
        if reason is None:
            return
        failures += 1
        # Never open the setup network after the car has been online: during an exam
        # a Wi-Fi dropout must not let someone nearby change the car's settings.
        if failures >= 3 and not SERVER_IP and not been_online:
            run_setup("Could not join %s: %s." % (config["ssid"], reason), not config.get("confirmed"))
            set_leds('connecting')
            failures = 0
        sleep_ms_fed(1000)

# ==========================================
# 6b. Wi-Fi setup from a phone
# ==========================================
# The car opens its own Wi-Fi network with one page: pick a network, type the
# password. The page also shows the car code that opens the dashboard.
been_online = False
config = {}

def load_config():
    global config
    try:
        with open(CONFIG_FILE) as f:
            config = json.load(f)
    except (OSError, ValueError):
        config = {}
    if len(config.get("code", "")) != 12:
        # 60 random bits; letters that look alike (0/O, 1/I) are left out
        abc = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
        config["code"] = "".join([abc[b & 31] for b in os.urandom(12)])
        save_config()

def save_config():
    # write a new file first: losing power half-way must not lose the settings
    with open(CONFIG_FILE + ".new", "w") as f:
        json.dump(config, f)
    try:
        os.remove(CONFIG_FILE)
    except OSError:
        pass
    os.rename(CONFIG_FILE + ".new", CONFIG_FILE)

def setup_button():
    """The Pico's BOOTSEL button."""
    try:
        import rp2
        return bool(rp2.bootsel_button())
    except Exception:
        return False

def _html(text):
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")

def _form(body):
    """Decode an application/x-www-form-urlencoded body (bytes) to a dict."""
    out = {}
    for pair in body.split(b"&"):
        k, _, v = pair.partition(b"=")
        parts = v.replace(b"+", b" ").split(b"%")
        raw = parts[0]
        for part in parts[1:]:
            raw += ubinascii.unhexlify(part[:2]) + part[2:]
        out[k.decode()] = raw.decode()
    return out

def _dns_reply(q):
    """Answer every name with the car's own address, so phones open the setup page."""
    i = 12
    while q[i]:
        i += q[i] + 1
    question = q[12:i + 5]
    is_a = question[-4:-2] == b"\x00\x01"
    head = q[:2] + b"\x81\x80\x00\x01" + (b"\x00\x01" if is_a else b"\x00\x00") + b"\x00\x00\x00\x00"
    if not is_a:
        return head + question
    return head + question + b"\xc0\x0c\x00\x01\x00\x01\x00\x00\x00\x0a\x00\x04\xc0\xa8\x04\x01"

_PAGE = """<!doctype html><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">
<title>ExamGuard setup</title><style>body{font:17px system-ui,sans-serif;max-width:430px;margin:0 auto;padding:18px;color:#1c2430;background:#f5f7fa}
input,select,button{font:inherit;width:100%%;box-sizing:border-box;padding:12px;margin:6px 0 14px;border:1px solid #b9c2cf;border-radius:8px;background:#fff}
button{background:#1d5fd1;color:#fff;border:0;font-weight:600}.c{font:600 23px ui-monospace,monospace;letter-spacing:1px;text-align:center}
.e{background:#fde8e8;padding:10px;border-radius:8px}</style><h2>ExamGuard car</h2>%s"""

def _setup_page(nets, message, show_code):
    h = ""
    if message:
        h += "<p class=e>%s</p>" % _html(message)
    if show_code:
        c = config["code"]
        h += ("<h3>1. Copy your car code</h3><input id=c class=c readonly value=%s-%s-%s>"
              "<button type=button onclick=\"var c=document.getElementById('c');c.focus();c.setSelectionRange(0,99);"
              "document.execCommand('copy');this.textContent='Copied'\">Copy car code</button>"
              "<p>You need it to open the dashboard at <b>%s</b>.</p><h3>2. Choose your Wi-Fi</h3>"
              % (c[:4], c[4:8], c[8:], CLOUD_HOST))
    opts = "".join(['<option value="%s">%s</option>' % (_html(n), _html(n)) for n in nets])
    h += ("<form method=post action=/save><select name=ssid>%s<option value=''>Other (type the name below)</option></select>"
          "<input name=other placeholder='Network name (only for Other)' autocapitalize=none>"
          "<input name=password type=password placeholder='Wi-Fi password' autocapitalize=none>"
          "<button>Connect</button></form><p>2.4 GHz networks only. A phone hotspot works too.</p>" % opts)
    return _PAGE % h

def _scan_networks():
    best = {}
    try:
        for n in wlan.scan():
            name = n[0].decode("utf-8", "ignore").replace("\x00", "")
            if name and (name not in best or n[3] > best[name]):
                best[name] = n[3]
    except Exception as e:
        print("Wi-Fi scan failed:", e)
    return sorted(best, key=lambda k: -best[k])[:20]

def _read_request(conn):
    """Returns (method, path, body). Limited in size and time."""
    conn.settimeout(2)
    data = b""
    while b"\r\n\r\n" not in data and len(data) < 4096:
        chunk = conn.recv(512)
        if not chunk:
            break
        data += chunk
        feed_wdt()
    head, _, body = data.partition(b"\r\n\r\n")
    lines = head.split(b"\r\n")
    parts = lines[0].split(b" ")
    if len(parts) < 2:
        return "", "", b""
    size = 0
    for ln in lines[1:]:
        k, _, v = ln.partition(b":")
        if k.lower() == b"content-length":
            size = min(int(v), 1024)
    while len(body) < size:
        chunk = conn.recv(512)
        if not chunk:
            break
        body += chunk
        feed_wdt()
    return parts[0].decode(), parts[1].decode(), body

def _respond(conn, status, body="", extra=""):
    data = body.encode()
    conn.sendall(("HTTP/1.1 %s\r\nContent-Type: text/html; charset=utf-8\r\nContent-Length: %d\r\n"
                  "Cache-Control: no-store\r\nConnection: close\r\n%s\r\n" % (status, len(data), extra)).encode())
    for i in range(0, len(data), 1024):
        conn.sendall(data[i:i + 1024])
        feed_wdt()

def _handle_setup(conn, nets, message, show_code):
    """Serve one request. Returns True once new Wi-Fi settings are saved."""
    method, path, body = _read_request(conn)
    if method == "POST" and path == "/save":
        form = _form(body)
        ssid = form.get("ssid") or form.get("other", "").strip()
        if not ssid:
            _respond(conn, "200 OK", _setup_page(nets, "Choose a network first.", show_code))
            return False
        config["ssid"] = ssid
        config["password"] = form.get("password", "")
        config["confirmed"] = False
        save_config()
        _respond(conn, "200 OK", _PAGE % (
            "<h3>Saved</h3><p>The car is joining <b>%s</b>. When its light turns <b>green</b>, connect your phone or "
            "laptop to the internet and open <b>https://%s</b>.</p><p>If the yellow light blinks again, the password "
            "was wrong: join %s again.</p>" % (_html(ssid), CLOUD_HOST, SETUP_SSID)))
        return True
    if path == "/":
        _respond(conn, "200 OK", _setup_page(nets, message, show_code))
    else:
        _respond(conn, "302 Found", "", "Location: http://192.168.4.1/\r\n")   # captive-portal checks
    return False

def run_setup(message="", show_code=True):
    """Open the setup network. Restarts the car after saving; returns only when nobody
    used the page for a while and there is a saved Wi-Fi to go back to."""
    print("Wi-Fi setup: join %s, password %s" % (SETUP_SSID, SETUP_PASSWORD))
    move_car('S')
    try:
        wlan.disconnect()
    except Exception:
        pass
    set_leds('connecting')
    nets = _scan_networks()
    feed_wdt()
    ap = network.WLAN(network.AP_IF)
    ap.config(ssid=SETUP_SSID, password=SETUP_PASSWORD)
    ap.active(True)
    web = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    dns = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        web.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        web.bind(("0.0.0.0", 80))
        web.listen(3)
        web.settimeout(1)
        dns.bind(("0.0.0.0", 53))
        dns.settimeout(0)
        poller = select.poll()
        poller.register(web, select.POLLIN)
        poller.register(dns, select.POLLIN)
        last_used = time.ticks_ms()
        while not config.get("ssid") or time.ticks_diff(time.ticks_ms(), last_used) < SETUP_IDLE_MS:
            feed_wdt()
            set_leds('warning')      # blinking yellow
            if not poller.poll(100):
                continue
            try:
                q, who = dns.recvfrom(512)
                dns.sendto(_dns_reply(q), who)
            except (OSError, IndexError):
                pass
            try:
                conn = web.accept()[0]
            except OSError:
                continue
            last_used = time.ticks_ms()
            try:
                saved = _handle_setup(conn, nets, message, show_code)
            except (OSError, ValueError) as e:
                print("Setup page:", e)
                saved = False
            finally:
                conn.close()
            gc.collect()
            if saved:
                sleep_ms_fed(1500)   # let the phone receive the page
                machine.reset()
    finally:
        web.close()
        dns.close()
        ap.active(False)

# ==========================================
# 6c. Links to the server
# ==========================================
class Reconnect(Exception):
    pass

class LaptopLink:
    """Plain TCP, one JSON object per line."""

    def __init__(self):
        addr = socket.getaddrinfo(SERVER_IP, SERVER_PORT)[0][-1]
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.buf = b''
        try:
            print("Connecting to server %s:%d" % (SERVER_IP, SERVER_PORT))
            self.sock.settimeout(SOCK_CONNECT_TIMEOUT_S)
            self.sock.connect(addr)
            # Sends block for at most SOCK_SEND_TIMEOUT_S (no partial-write corruption);
            # receives are polled so they never block the loop.
            self.sock.settimeout(SOCK_SEND_TIMEOUT_S)
            self.poller = select.poll()
            self.poller.register(self.sock, select.POLLIN)
        except Exception:
            self.sock.close()
            raise

    def send(self, text):
        self.sock.sendall((text + "\n").encode())

    def receive(self):
        """Returns (got anything, complete lines). Never blocks."""
        got = False
        for _ in range(8):
            events = self.poller.poll(0)
            if not events:
                break
            if events[0][1] & (select.POLLHUP | select.POLLERR):
                raise OSError("server connection lost")
            chunk = self.sock.recv(512)
            if not chunk:
                raise OSError("server closed connection")
            self.buf += chunk
            got = True
        lines = self.buf.split(b'\n')
        self.buf = lines.pop()               # trailing partial line (may be b'')
        if len(self.buf) > 256:
            self.buf = b''                   # no newline in 256 bytes: junk
        return got, lines

    def close(self):
        self.sock.close()

class CloudLink:
    """Secure WebSocket (RFC 6455 client) to CLOUD_HOST, one JSON frame per message.
    The certificate is not checked: the Pico has no list of trusted authorities."""

    def __init__(self):
        print("Connecting to", CLOUD_HOST)
        addr = socket.getaddrinfo(CLOUD_HOST, 443, 0, socket.SOCK_STREAM)[0][-1]
        feed_wdt()
        gc.collect()
        raw = self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.buf = b''
        self.closed = False
        try:
            raw.settimeout(SOCK_CONNECT_TIMEOUT_S)
            raw.connect(addr)
            feed_wdt()
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            ctx.verify_mode = ssl.CERT_NONE
            self.sock = ctx.wrap_socket(raw, server_hostname=CLOUD_HOST)
            feed_wdt()
            self.sock.setblocking(False)
            key = ubinascii.b2a_base64(os.urandom(16)).strip().decode()
            self._write(("GET /api/car HTTP/1.1\r\nHost: %s\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                         "Sec-WebSocket-Key: %s\r\nSec-WebSocket-Version: 13\r\n\r\n" % (CLOUD_HOST, key)).encode())
            t0 = time.ticks_ms()
            while b"\r\n\r\n" not in self.buf:
                self._wait(t0)
            head, _, self.buf = self.buf.partition(b"\r\n\r\n")
            status = head.split(b"\r\n")[0]
            if b" 101" not in status:
                raise OSError("server refused: %s" % status.decode())
            self.send(json.dumps({"code": config["code"], "fw": FW_VERSION}))
            while b"OK" not in self.receive()[1]:     # sent once the car's saved state is loaded
                self._wait(t0)
        except Exception:
            self.close()
            raise

    def _wait(self, t0):
        if time.ticks_diff(time.ticks_ms(), t0) > CLOUD_START_TIMEOUT_MS:
            raise OSError("server did not answer")
        if not self._fill():
            sleep_ms_fed(20)

    def _fill(self):
        """Move waiting bytes into the buffer. Returns True if there were any."""
        chunk = self.sock.read(1024)
        if chunk is None:
            return False                     # nothing waiting
        if not chunk:
            raise OSError("server closed connection")
        self.buf += chunk
        return True

    def _write(self, data):
        mv = memoryview(data)
        off = 0
        t0 = time.ticks_ms()
        while off < len(mv):
            n = self.sock.write(mv[off:])
            if n:
                off += n
            elif time.ticks_diff(time.ticks_ms(), t0) > SOCK_SEND_TIMEOUT_S * 1000:
                raise OSError("send timed out")
            else:
                time.sleep_ms(2)

    def _message(self, opcode, data):
        n = len(data)
        head = bytes([0x80 | opcode, 0x80 | n]) if n < 126 else bytes([0x80 | opcode, 0xFE, n >> 8, n & 255])
        # Clients must send a mask; all zeros is valid and saves masking every byte
        # (it protects old web proxies, which cannot see inside TLS anyway).
        self._write(head + b"\x00\x00\x00\x00" + data)

    def send(self, text):
        self._message(1, text.encode())

    def receive(self):
        if self.closed:
            raise OSError("server closed connection")
        got = self._fill()
        lines = []
        while len(self.buf) >= 2:
            b = self.buf
            op, n, i = b[0] & 15, b[1] & 127, 2
            if n == 126:
                if len(b) < 4:
                    break
                n, i = (b[2] << 8) | b[3], 4
            elif n == 127:
                raise OSError("message too large")
            if len(b) < i + n:
                break
            data = b[i:i + n]
            self.buf = b[i + n:]
            if op == 1:
                lines += data.split(b"\n")
            elif op == 8:
                self.closed = True           # first act on what came before it (X = reconnect)
                break
            elif op == 9:
                self._message(10, data)      # ping -> pong
        return got, lines

    def close(self):
        try:
            self.sock.close()
        except Exception:
            pass

# ==========================================
# 7. Command handling
# ==========================================
def handle_command(op, arg):
    """Non-drive commands. Drive commands are handled in apply_drive()."""
    global server_alert, buzzer_enabled, hall_warn_diff, led_mode
    if op == 'C':
        move_car('S')
        calibrate_hall_sensor()
        led_mode = None          # force an LED refresh
    elif op == 'A':
        server_alert = bool(arg)
    elif op == 'Z':
        buzzer_enabled = bool(arg)
        led_mode = None          # buzzer state may need to change now
    elif op == 'T':
        if arg is not None and arg > 0:
            hall_warn_diff = arg
    elif op == 'X':
        raise Reconnect()

def apply_drive(op, arg, distance_cm, distance_ok):
    global last_drive_ms
    last_drive_ms = time.ticks_ms()
    speed = DEFAULT_SPEED_PCT if arg is None else arg
    if op == 'F' and (distance_cm < OBSTACLE_CM or not distance_ok):
        move_car('S')   # auto-stop reflex (also refuses forward with a broken sensor)
    else:
        move_car(op, speed)

def process_lines(lines, distance_cm, distance_ok):
    """Run a batch of received lines. Only the newest drive command is applied, so a
    backlog (e.g. after calibration) does not replay stale drive commands."""
    drive = None
    for raw in lines:
        try:
            line = raw.decode().strip()
        except Exception:
            continue                 # garbage bytes: skip the line
        parts = line.split()
        if not parts:
            continue
        op = parts[0]
        arg = None
        if len(parts) > 1:
            try:
                arg = int(parts[1])
            except ValueError:
                arg = None
        if op in ('F', 'B', 'L', 'R', 'S'):
            drive = (op, arg)
        else:
            handle_command(op, arg)
    if drive is not None:
        apply_drive(drive[0], drive[1], distance_cm, distance_ok)

def update_indicators(status):
    if server_alert or status == "danger_magnet":
        set_leds('alert')
    elif status == "sensor_fault":
        set_leds('fault')
    elif status in ("obstacle_close", "warning_field_change"):
        set_leds('warning')
    else:
        set_leds('safe')

# ==========================================
# 8. Main loop (auto-reconnects)
# ==========================================
def run_session():
    global been_online, server_alert
    link = LaptopLink() if SERVER_IP else CloudLink()
    try:
        print("Connected. Streaming frames.")
        been_online = True
        server_alert = False                 # the server sends the current state again
        if not SERVER_IP and not config.get("confirmed"):
            config["confirmed"] = True       # these Wi-Fi settings work
            save_config()
        seq = 0
        frames_since_rx = 0
        while True:
            t0 = time.ticks_ms()
            feed_wdt()
            ble_maintain()

            hall = read_hall_burst()
            analog_val = hall[-1]
            digital_val = magnet_detected()
            mean_hall = sum(hall) // len(hall)
            diff = abs(mean_hall - hall_baseline)
            distance_cm, distance_ok = update_distance()
            mag, mag_ok = read_mag()

            if digital_val == 1:
                status = "danger_magnet"
            elif not distance_ok:
                status = "sensor_fault"
            elif distance_cm < OBSTACLE_CM:
                status = "obstacle_close"
            elif diff > hall_warn_diff:
                status = "warning_field_change"
            else:
                status = "safe"

            frame = {
                "fw": FW_VERSION, "seq": seq, "t": t0,
                "hall": hall, "hall_analog": analog_val,
                "hall_baseline": hall_baseline, "hall_diff": diff,
                "hall_digital": digital_val, "calib_ok": calib_ok,
                "distance_cm": distance_cm, "distance_ok": distance_ok,
                "mag": mag, "mag_ok": mag_ok, "mag_chip": mag_chip,
                "motor": motor_cmd, "speed": motor_speed,
                "status": status, "ble": ble_snapshot(),
            }
            link.send(json.dumps(frame))
            frame = None
            seq += 1
            frames_since_rx += 1

            # Whatever the server sent, without blocking
            got, lines = link.receive()
            if got:
                frames_since_rx = 0
            if lines:
                process_lines(lines, distance_cm, distance_ok)

            if frames_since_rx > SERVER_SILENCE_FRAMES:
                raise OSError("no reply from server for %d frames" % SERVER_SILENCE_FRAMES)

            # Safety: deadman + obstacle reflex while already moving forward
            if motor_cmd != 'S' and time.ticks_diff(time.ticks_ms(), last_drive_ms) > DEADMAN_MS:
                move_car('S')
            if motor_cmd == 'F' and (distance_cm < OBSTACLE_CM or not distance_ok):
                move_car('S')

            update_indicators(status)
            gc.collect()                         # predictable GC pause, once per frame

            elapsed = time.ticks_diff(time.ticks_ms(), t0)
            if elapsed < FRAME_PERIOD_MS:
                time.sleep_ms(FRAME_PERIOD_MS - elapsed)
    finally:
        move_car('S')
        link.close()

def start_robot():
    global wdt
    move_car('S')
    if USE_WATCHDOG:
        wdt = machine.WDT(timeout=WDT_TIMEOUT_MS)
    calibrate_hall_sensor()
    mag_init()
    init_wifi()
    if not SERVER_IP:
        load_config()
        # BOOTSEL held just after switching on = change the Wi-Fi / show the car code
        pressed = False
        for _ in range(20):
            pressed = pressed or setup_button()
            sleep_ms_fed(100)
        if pressed or not config.get("ssid"):
            run_setup()
    start_ble_scan()
    while True:
        try:
            connect_wifi()
            run_session()
        except Reconnect:
            print("Renewing the connection")
        except Exception as e:
            print("Connection error:", e)
            move_car('S')
            set_leds('connecting')
            sleep_ms_fed(2000)  # retry

if __name__ == "__main__":
    start_robot()
