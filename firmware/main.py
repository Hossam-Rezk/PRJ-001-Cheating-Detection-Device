# ExamGuard Rover - Raspberry Pi Pico 2 W firmware (protocol v2)
#
# Streams newline-delimited JSON frames to the laptop server and receives
# newline-delimited commands back. Backwards compatible with the server's
# legacy mode (single-letter commands).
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

import machine
import network
import socket
import select
import time
import json
import gc
import bluetooth
import ubinascii

# ==========================================
# 1. Network & Server Configuration
# ==========================================
# Put your real values in a file called secrets.py on the Pico (kept out of git):
#   WIFI_SSID = "..."
#   WIFI_PASSWORD = "..."
#   SERVER_IP = "10.238.10.107"
try:
    from secrets import WIFI_SSID, WIFI_PASSWORD, SERVER_IP
except ImportError:
    WIFI_SSID = "YOUR_WIFI_SSID"
    WIFI_PASSWORD = "YOUR_WIFI_PASSWORD"
    SERVER_IP = "10.238.10.107"    # laptop address, printed by server/run.py

SERVER_PORT = 8080

FW_VERSION = "2.2"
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

def connect_wifi():
    if wlan.isconnected():
        return
    set_leds('connecting')
    while not wlan.isconnected():
        print("Connecting to", WIFI_SSID)
        try:
            wlan.disconnect()
        except Exception:
            pass
        wlan.connect(WIFI_SSID, WIFI_PASSWORD)
        t0 = time.ticks_ms()
        while not wlan.isconnected() and time.ticks_diff(time.ticks_ms(), t0) < WIFI_RETRY_MS:
            st = wlan.status()
            if st in _WIFI_STATUS:
                print("Wi-Fi:", _WIFI_STATUS[st])
                break
            sleep_ms_fed(250)
        if not wlan.isconnected():
            print("Wi-Fi not connected (status %s), retrying" % wlan.status())
            sleep_ms_fed(1000)
    print("Wi-Fi connected, IP:", wlan.ifconfig()[0])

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
    addr = socket.getaddrinfo(SERVER_IP, SERVER_PORT)[0][-1]
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        print("Connecting to server %s:%d" % (SERVER_IP, SERVER_PORT))
        sock.settimeout(SOCK_CONNECT_TIMEOUT_S)
        sock.connect(addr)
        # Sends block for at most SOCK_SEND_TIMEOUT_S (no partial-write corruption);
        # receives are polled so they never block the loop.
        sock.settimeout(SOCK_SEND_TIMEOUT_S)
        poller = select.poll()
        poller.register(sock, select.POLLIN)
        print("Connected. Streaming frames.")
        rx_buf = b''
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
            sock.sendall((json.dumps(frame) + "\n").encode())
            frame = None
            seq += 1
            frames_since_rx += 1

            # Drain whatever the server sent, without blocking
            for _ in range(8):
                events = poller.poll(0)
                if not events:
                    break
                ev = events[0][1]
                if ev & (select.POLLHUP | select.POLLERR):
                    raise OSError("server connection lost")
                chunk = sock.recv(512)
                if not chunk:
                    raise OSError("server closed connection")
                rx_buf += chunk
                frames_since_rx = 0
            if b'\n' in rx_buf:
                lines = rx_buf.split(b'\n')
                rx_buf = lines.pop()             # trailing partial line (may be b'')
                process_lines(lines, distance_cm, distance_ok)
            if len(rx_buf) > 256:
                rx_buf = b''                     # no newline in 256 bytes: junk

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
        sock.close()

def start_robot():
    global wdt
    move_car('S')
    if USE_WATCHDOG:
        wdt = machine.WDT(timeout=WDT_TIMEOUT_MS)
    calibrate_hall_sensor()
    mag_init()
    init_wifi()
    start_ble_scan()
    while True:
        try:
            connect_wifi()
            run_session()
        except Exception as e:
            print("Connection error:", e)
            move_car('S')
            set_leds('connecting')
            sleep_ms_fed(2000)  # retry

if __name__ == "__main__":
    start_robot()
