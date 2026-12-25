# PRJ-001 Cheating Detection Device: ExamGuard Rover

A remote-controlled car that drives along exam desks and flags a **possible** earphone (AirPods, earbuds), with an
estimate of how far it is from the car. All sensors sit on the car; a laptop runs the detection, the machine
learning model and a web dashboard.

Alerts are indications, not proof. The system never identifies or accuses a student; the supervisor decides what
to check.

## Start here (online version)

Dashboard: **https://examguard-rover.vercel.app** (nothing to install, works on a phone).

**First time, or to change the Wi-Fi (Windows PC):**

1. Turn on the Wi-Fi the car will use. For a phone hotspot, choose 2.4 GHz (iPhone: **Maximize Compatibility**).
2. Plug the Pico into the PC with a USB cable, double-click `setup_pico.bat` and press **1**.
3. Confirm the Wi-Fi and type its password.

The setup waits until the car is online (green light), then opens the dashboard with the car code filled in. If the
password is wrong it says so and asks again. Keep the PC on the internet to see the dashboard.

**Every other time:** switch the car on and open the dashboard.

- **Change the Wi-Fi without a PC:** switch the car on, then hold the Pico's **BOOTSEL** button until the yellow light
  blinks. (Holding it *before* switching on starts the USB firmware mode instead.) On a phone, join the Wi-Fi
  **ExamGuard-Setup** (password `examguard`); the setup page opens by itself, or go to `http://192.168.4.1`. Tap
  **Copy car code**, pick the Wi-Fi, type its password, press **Connect**, and wait for the green light.
- The Wi-Fi must be 2.4 GHz and have internet. Networks with a login web page or a user name do not work; a phone
  hotspot does.
- Anyone with the car code can see and drive the car, so keep it private.
- The connection is renewed about every 4 minutes, when the car is standing still. Expect a gap of a few seconds.
- The connection is encrypted, but the car does not verify the server's certificate, so only use Wi-Fi you trust.

### How the online version is built

```
Car  --secure WebSocket-->  Vercel function (index.py, server/app/cloud.py)  <-->  Supabase  <-->  Browser
                            features -> model weights -> alerts                   live channel + saved state
```

**Deploying new model weights:** train on a laptop (below), then commit `data/models/active.json` and the new
`data/models/<version>/` folder, push to `main`, and run `npx vercel deploy --prod` in the project folder (or connect
the GitHub repo to the Vercel project once, then every push deploys by itself). The server runs `weights.npz`, the random forest
as plain numbers (`tests/test_weights.py` checks it gives the same answers as scikit-learn). Recording data and training
stay on the laptop version.

**Own copy:** run `supabase/migrations/*.sql` in a Supabase project, insert the SHA-256 (hex) of a long random secret into
`examguard_server`, and set `SUPABASE_URL`, `SUPABASE_PUBLISHABLE_KEY` and `EXAMGUARD_SERVER_SECRET` in Vercel. Set
`CLOUD_HOST` in `firmware/main.py` to your address.

**Tests:** `pip install -r requirements-local.txt pytest`, then `python -m pytest tests`. The firmware runs there on
simulated hardware.

The rest of this file describes the **laptop version**, which works without internet.

## How it works

```
 Car (on board)                         Laptop: server/run.py                     Browser
 ───────────────                        ──────────────────────                    ───────
 Pico 2 W controller   readings  ──▶    Car link (TCP 8080)                       Monitor page
 KY-024 hall sensor    ~10 / s          → 21 features → ML model        live ──▶  (http://localhost:8000)
 HC-SR04 ultrasonic                     → fusion + alerts               data
 GY-271 compass
 Bluetooth scanner     ◀── commands     → location estimate             ◀── drive / calibrate
 Motors, LEDs, buzzer                   → saved data and models
```

1. **Car:** the Pico reads the hall sensor (8 samples per frame), the ultrasonic sensor, the GY-271 compass and
   nearby Bluetooth adverts, and streams a JSON frame about 10 times a second over Wi-Fi. It executes drive commands and stops by
   itself if commands stop for 0.6 s or an obstacle is closer than 15 cm.
2. **Features:** each frame becomes 21 features: magnetic deviation and its trend over a 1 s window (hall
   sensor), the change in the compass field (5 features, all zero when the compass is missing), Bluetooth audio
   devices and their signal strength, and whether the motors are running. AirPods are recognised from Apple's
   proximity-pairing adverts; other earbuds from their Bluetooth appearance, audio or Google Fast Pair service
   ids, name, or an audio-only manufacturer id.
3. **Model:** a classifier predicts `clear`, `earphones` or `other_magnetic`. The third class teaches it what is
   *not* a target (phones, magnets, metal).
4. **Fusion:** the earphone probability, a calibrated magnetic threshold rule and Bluetooth proximity combine into
   one score. An alert is raised after 3 frames above the threshold and cleared after 10 below it.
5. **Location:** positions are in metres from where the car started (no room size or seat layout needed). An
   alert reports the device's distance from the car: from Bluetooth signal strength when an audio device is heard
   (about ±0.5–1 m), otherwise "within ~10 cm" (the hall sensor's range). Driving in two directions also gives a
   Bluetooth position fix on the map.

## Hardware (all on the car)

| Part | Role | Pico pins |
| --- | --- | --- |
| Raspberry Pi Pico 2 W | Controller, Wi-Fi, Bluetooth scanner | — |
| KY-024 hall sensor | Magnetic field | GP26 analog, GP27 digital |
| HC-SR04 ultrasonic | Obstacle distance | GP14 trigger, GP15 echo |
| GY-271 (HW-246) compass | 3-axis magnetic field, more sensitive than the hall sensor | GP4 SDA, GP5 SCL (I2C 0), 3V3 |
| L298N motor driver | Left motors / right motors | GP16 ENA, GP17 IN1, GP18 IN2 / GP9 ENB, GP7 IN3, GP8 IN4 |
| LEDs | Green safe, yellow connecting / calibrating, blinking yellow warning, red alert, red + yellow sensor fault | GP12, GP13, GP11 |
| Buzzer | Off by default (silent exam mode) | GP10 |

Mount the hall sensor at the front and low: it only reacts within a few centimetres.

The HC-SR04 echo pin outputs 5 V and the Pico's pins are not 5 V tolerant: feed GP15 through a voltage divider
(for example 1 kΩ in series, 2 kΩ to ground).

## Repository layout

```
firmware/main.py        MicroPython firmware for the Pico 2 W
index.py, vercel.json  online version (Vercel)
server/run.py           starts the car link (port 8080) and the dashboard (port 8000)
setup_pico.bat          Windows: copy the firmware to the Pico
start.bat               Windows: install packages, start the server, open the dashboard
server/cli.py           command-line tool: record, train, evaluate, report
server/app/             features, model training, fusion, location, dataset, simulator, API
server/static/          the Monitor page (no external libraries, works offline)
data/                   created at run time: recordings, models, calibrations, trials (not committed)
```

## Quick start (Windows)

Two double-click scripts in the project folder do the whole setup:

| Script | What it does |
| --- | --- |
| `setup_pico.bat` | Plug the Pico in by USB, run it and choose option 2 (this laptop). It creates `.venv`, asks for the Wi-Fi name and password, detects this laptop's IP, writes `firmware/secrets.py`, installs MicroPython if the Pico is in BOOTSEL mode (put the `RPI_PICO2_W` `.uf2` in `firmware/`; the script opens the download page if it is missing), then copies the firmware to the Pico and restarts it. Run it again whenever the Wi-Fi or the laptop's IP changes. |
| `start.bat` | Installs the server packages on the first run, asks **Real car** or **Simulator** (or run `start.bat real` / `start.bat sim`), warns if the car is set to a different laptop IP, adds the firewall rule for port 8080 when run as administrator, then starts the server and opens http://localhost:8000. |

Close Thonny before running `setup_pico.bat`: it keeps the Pico's USB port busy. The manual steps follow.

## Setup

**Laptop** (Windows, Python 3.12+):

```bash
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements-local.txt
```

Allow Python through Windows Firewall on private networks so the car can reach port 8080.

**Car:**

1. Flash MicroPython for the Pico 2 W (`RPI_PICO2_W` build).
2. Create `secrets.py` on the Pico with `WIFI_SSID`, `WIFI_PASSWORD` and `SERVER_IP` (the laptop's address; the
   server prints it at start-up). Without it, the car uses the online version. The Wi-Fi
   must be 2.4 GHz and shared with the laptop. `firmware/secrets.py` is git-ignored.
3. Copy `firmware/main.py` to the Pico as `main.py` (for example with Thonny).
4. Hold a magnet to the hall sensor: the red LED must light. If it lights only *without* a magnet, set
   `HALL_ACTIVE_LEVEL = 0` (many KY-024 boards pull the digital output low on detection).

The firmware starts a hardware watchdog (`USE_WATCHDOG`): if the program hangs, the Pico reboots and the motors
stop. It cannot be stopped once started, so the board also reboots a few seconds after you interrupt it from
Thonny. Set `USE_WATCHDOG = False` while developing.

## Running

```bash
.venv\Scripts\python server\run.py          # real car
.venv\Scripts\python server\run.py --sim    # virtual car in a simulated room, no hardware needed
```

Open http://localhost:8000, then switch on the car. The top bar shows **Car connected** and the update rate.

The **Monitor** page has the detection status, the car's sensor readings, the drive pad (W A S D or arrows,
Space stops), the map, alerts with *Device found / False alarm* feedback, live charts and Bluetooth devices, and
a **Calibration & settings** panel.

## Command-line tool

Run while the server is running. Each command starts with `.venv\Scripts\python server\cli.py`.

| Command | What it does |
| --- | --- |
| `status` | Car, model and calibration status |
| `calibrate` | Calibrate the hall sensor (car parked away from magnets) |
| `record earphones --seconds 20 --distance 5 --orientation facing --env exam_desk` | Record one labelled session (`clear`, `earphones`, `other_magnetic`) |
| `dataset` / `dataset --synthetic` / `dataset --delete-synthetic` | Class balance / add or remove simulator demo data |
| `export data.csv` | Export the features as CSV |
| `train --no-synthetic` | Train, evaluate and activate a model |
| `models` / `activate <version>` | List model versions / switch version |
| `trial --present` / `trial --absent` | Run one evaluation trial; press Enter when done |
| `report [report.json]` | Requirements table; optionally save the full report |

## Workflow

1. **Calibrate** before each exam.
2. **Record** short sessions per class across distances (2–20 cm), orientations and desks.
3. **Train** with `train --no-synthetic` once real data exists.
4. **Monitor** during the exam and mark each alert.
5. **Evaluate** with present and absent trials, then `report`.

## Machine learning

- **Split by session:** whole recording sessions go to train / validation / test (70 / 15 / 15 per class), so
  near-identical frames never appear on both sides.
- **Model selection:** random forest, gradient boosting, logistic regression and a depth-5 decision tree are
  compared; the best on validation is activated and only its held-out test result is reported.
- **Threshold:** the alert probability threshold is tuned on validation with a false-positive cap of 10%.
- **Reported:** accuracy, macro F1, per-class precision and recall, confusion matrix, ROC and AUC, 5-fold grouped
  cross-validation, permutation feature importance, learning curve and accuracy by distance, orientation and
  environment.
- **On the Pico:** a depth-4 decision tree is exported as MicroPython (`data/models/<version>/pico_model.py`).

### No model on a new computer

Models live in `data/`, which is created empty and is not committed, so a fresh copy of the project starts with
**No model · threshold only**. Detection still runs on the magnet threshold and Bluetooth. For a demo model
built from simulator data, run `cli.py dataset --synthetic` then `cli.py train` while the server is running. A
model trained before the feature list changed is reported as out of date and must be retrained.

### Earlier results (synthetic data only, before the compass features)

These come from the built-in simulator (90 sessions, 5,400 frames, 1,800 per class), not from real recordings,
and were measured with the earlier 16-feature set. They show the pipeline works; re-measure with the real car
before reporting. The simulator's compass values are assumptions, not measurements.

| Metric | Result | Requirement |
| --- | --- | --- |
| Model accuracy, held-out test | 92.0% | ≥ 80% |
| Earphones: false positive rate | 0.0% | ≤ 10% |
| 5-fold cross-validation | 98.5% ± 1.1% | — |
| Alert response time, 95th percentile | 0.81 s | ≤ 2 s |
| Sensor update rate | about 8 Hz | ≥ 1 Hz |

The only test errors were magnets 8 cm from the sensor read as `clear`: the magnetic signal is near noise at
that distance.

## Car ↔ laptop protocol

Car → laptop, one JSON object per line:

```json
{"fw":"2.2","seq":12,"t":51234,"hall":[33512,33498,...],"hall_analog":33498,"hall_baseline":33500,
 "hall_diff":5,"hall_digital":0,"calib_ok":true,"distance_cm":84.2,"distance_ok":true,
 "mag":[21.4,-3.2,-38.9],"mag_ok":true,"mag_chip":"QMC5883L","motor":"S","speed":0,"status":"safe",
 "ble":[{"mac":"aa:bb:...","name":"Unknown","rssi":-58,"mfg":"4c0007190114...","app":-1,"uuids":["fe2c"],"age":120}]}
```

`hall_digital` is 1 when a magnet is detected. `distance_cm` is 250 when nothing is in range; `distance_ok` is
false when the ultrasonic sensor stops answering (the car then refuses to drive forward). `status` is one of
`safe`, `warning_field_change`, `obstacle_close`, `danger_magnet`, `sensor_fault`. `mag` is the compass field in
microtesla (x, y, z); `mag_ok` is false and `mag_chip` is empty when no compass answers. `uuids` lists the 16-bit
Bluetooth service ids a device advertises.

### Checking the sensors

The **On the car** card shows a *Sensor health* row (Hall, Ultrasonic, Compass) and a live compass reading.
At start-up the firmware prints which compass chip it found (QMC5883L, HMC5883L or QMC5883P), or the I2C
addresses it saw if none matched. To test the compass, move a magnet near it: the *change* value should rise.
Calibrate after mounting it, with the car parked, so the server stores the compass baseline too.

When a Bluetooth device is not recognised, open **Live signals**: each device shows the raw data it broadcasts
(name, manufacturer bytes, service ids, appearance), which is what a new recognition rule is written from.

Laptop → car, one command per line: `F|B|L|R|S [speed%]` drive, `C` recalibrate, `A 0|1` alert LED,
`Z 0|1` buzzer, `T <value>` on-car hall warning threshold. The server also accepts the original firmware's
format (single-letter commands). The car drops the connection and reconnects if the server sends nothing for
about 3 s.

## Known limits

- The hall sensor reacts only within about 10 cm; farther earphones are found through Bluetooth. The car scans
  Bluetooth Low Energy only: earbuds that are connected and playing use Classic Bluetooth, which it cannot see,
  so they are found only if they also keep advertising.
- The compass turns with the car, and the motors and battery disturb it. Its readings feed the model only (not
  the threshold rule), and its real benefit is unproven until sessions are recorded with the car.
- Position is dead-reckoned from drive commands (no wheel encoders) and drifts; re-anchor the car on the map.
- Bluetooth distance is rough (about ±0.5–1 m).
