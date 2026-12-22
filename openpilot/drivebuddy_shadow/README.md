# Drive Buddy read-only bridge for comma four

Stage 1 uses comma's prebuilt `release-mici` v0.11.2 tree at
[`f7db927`](https://github.com/commaai/openpilot/commit/f7db927c728bab57bb1263e05465766a8f28fc9d).
The candidate uses the release's ARM64 binaries, Python 3.12.13, AGNOS 19.9 and
vendored opendbc and msgq. The bridge is off by default.

- Drive Buddy Android sends an authenticated advisory to
  `http://<comma-private-ip>:8765/v1/advisory`. The advisory target is the
  captured posted speed plus 8 km/h. It is logged as data only.
- `GET /v1/blindspots` exposes the release's left and right `carState` fields
  for a Toyota with the opendbc `HAS_BSM` flag. Missing capability, invalid
  messages, or stale messages produce unavailable readings.
- `GET /v1/telemetry` serves RouteCollector build 1945005. The app polls every
  500 ms while live. The `drivebuddy.vehicle_telemetry.v1` response has
  `mode: shadow_only`, `appliedToVehicle: false`, `available`, a Unix-epoch
  `capturedAtMs`, and a flat `signals` object. The fixed allowlist contains
  `vEgo` (m/s), optional `vEgoCluster` (m/s, openpilot display estimate, not a direct instrument reading), `aEgo` (m/s²), `steeringAngleDeg` (degrees), `standstill`,
  `brakePressed`, `gasPressed`, `leftBlinker`, and `rightBlinker`.
  `leftBlindspot` and `rightBlindspot` are present only with confirmed Toyota
  BSM capability. Non-finite numeric readings are omitted.
- A missing, invalid, or over-two-second-old carState sample yields HTTP 200
  with `available: false`, a null timestamp, and empty signals. The timestamp
  is derived from the message's monotonic capture time and stays fixed across
  repeated reads. Android checks it against the phone clock within 2.5 seconds.
- The receiver endpoints require `X-DriveBuddy-Token`. The bridge never publishes
  openpilot messages, writes CAN frames, or changes vehicle controls.
  Android companion code is in [RouteCollector PR #5](https://github.com/fitzgr/RouteCollector/pull/5).

## RouteCollector protocol

The preview and sign suggestion routes match the client on RouteCollector's
`feature/engine-route-collection` branch. Both use `X-DriveBuddy-Token`.

- **POST `/v1/cruise-preview`** accepts
  `{"schema":"drivebuddy.cruise_preview.v1","mode":"shadow_only","appliedToVehicle":false,"requestId":"<uuid>","deltaKph":1,"timestampMs":<epoch-ms>}`.
  Send integer `1` or `-1` and a timestamp within 10 seconds of the bridge clock.
  HTTP 200 confirms that the local receipt was saved. The response schema is
  `drivebuddy.cruise_preview_ack.v1` with `accepted: true`, the same
  `requestId` and `deltaKph`, `receivedAtMs`, `mode: shadow_only`, and
  `appliedToVehicle: false`. On the awake comma four home screen with
  ignition off, the latest receipt appears as “Drive Buddy test received
  +1 km/h” or “Drive Buddy test received −1 km/h” for up to 30 seconds.
  Receipt persistence and screen rendering are separate. The HTTP response
  does not report whether somebody saw the screen.
- **GET `/v1/sign-suggestions`** returns schema
  `drivebuddy.sign_suggestions.v1`, `mode: shadow_only`,
  `appliedToVehicle: false`, `available: false`, `source: unavailable`,
  `reason: detector_unavailable`, and `suggestions: []`.
  RouteCollector treats this response as an empty review queue.

### Toyota READY and shutdown

`pandad.cc` fills `pandaStates.ignitionLine` and `ignitionCan` from
Panda health flags. The manager uses their OR for its ignition condition.
Panda health can fail to publish and the spoofing path can force ignition
line high. Neither field is a Toyota hybrid READY bit. The Toyota parser
does not populate `CarState.engineRpm` or expose a READY field. An RPM
reading would also miss Toyota hybrids in READY with the engine stopped.
`card` runs only onroad, so its stream can stop at shutdown.

The bridge omits `signals.engineRunning`. RouteCollector treats omission as
unknown. Its stop debounce needs increasing capture timestamps spanning
at least five seconds, with no gap over 2.5 seconds. A stale frame, a
disconnected Panda, or a stopped publisher cannot provide those samples.
Before enabling the field, capture real timestamped Panda and carState
traces labeled against the vehicle's READY indicator. Cover accessory
mode, READY with the engine stopped, shutdown through more than five
seconds, and connection loss. The local device hostname did not resolve,
so this audit covers checked-in producers and schemas.

### Camera sign detection

The bundled `driving_tinygrad.pkl` output slices contain plan, pose,
desire, lead, lane, edge, metadata and hidden state outputs. There is no
traffic sign or speed-limit output. The `modelV2` and `drivingModelData`
publishers expose no such field either. Toyota DBC RSA definitions are
separate from model output and do not establish availability on this car.

An optional detector should first run off-device on recorded frames from
parked tests. Keep modeld, camera subscriptions on the device, and driving
processes independent of the detector. Before permitting a measured,
offroad-only live integration, validate a real model with labeled
posted-limit and advance signs, other signs, and empty scenes. Require
offroad status and explicit detector opt-in, bound CPU, memory, and frame
rate, drop excess frames, and disable the worker on stale status,
ignition, resource pressure, or worker failure. Verify modeld latency,
drops, and thermals on the target hardware before any live use.

A future available response uses `source: openpilot.camera` and bounded
`suggestions`. Each entry supplies `id`, `kind` (`zone_begins` or
`advance`), `speedKph`, detector `confidence` (0–1),
`capturedAtMs` from the image capture, and `latitude`, `longitude`,
`bearing` when verified. Include `positionProvenance` identifying
the fix source, fix timestamp, horizontal accuracy and whether the
coordinates represent the observation or a localized sign. An advance
sign's value describes the upcoming limit. Suppress suggestions when
position provenance is missing. Optional, explicitly enabled crops should
use a bounded authenticated image resource keyed by suggestion ID, with
short retention and no automatic route-marker insertion. This release
ships the unavailable response without a detector or crop producer.

## Stage 1 validation

The branch workflow runs the shadow HTTP protocol tests and a Linux host
integration test. The integration test checks both opt-in files and the exact
device command, then starts and restarts the real `NativeProcess` launcher
with the host Python and a test bootstrap. It uses the host-built msgq extension and release
Cap'n Proto schemas, and sends synthetic `carState` messages to the bridge.
A temporary file supplies serialized `CarParams` in place of the device's
ARM64 Params library. The test checks Toyota capability, both sides, invalid
and stale messages, missing capability, and HTTP authentication.

The 2024 Toyota RAV4 is covered by the baseline's RAV4 2023–25 platform
definition. Live fingerprinting, reception of the BSM CAN message, on-device
startup and rollback are pending an approved hardware session.

## Install candidate after approval

1. Record the currently installed software and preserve any locally stored
   data you need. Keep the comma four on bench power with the vehicle harness
   disconnected for the install and first boot.
2. From comma four's Software settings, use **uninstall openpilot** to return
   to setup. Connect to Wi-Fi and choose **Custom Software**. Enter:

   ```text
   https://installer.comma.ai/fitzgr/feature/drivebuddy-live-vehicle-stream
   ```

3. Let setup finish, then verify the booted branch and compare
   `git -C /data/openpilot rev-parse HEAD` over SSH with the approved candidate
   SHA. The installer follows the branch head at install time. Leave the
   bridge disabled for first boot. Confirm the UI starts and port 8765 is closed.
4. Before any separately approved vehicle-connected check, turn off **enable
   openpilot** in Toggles while offroad and follow the restart prompt. Keep
   that setting off throughout the telemetry check. Validate a bench session
   first and keep this candidate out of driving service.

Publish the tested commit to the feature branch before using the installer.
Verify the installer resolves to the intended fork and branch before setup.

## Enable the bridge for an approved test

Store a random ASCII token of at least 16 characters in
`/data/drivebuddy-test/token` with permissions restricted to the account
running the manager, then create `/data/drivebuddy-test/enable`. The process
manager uses these two files to opt in. In RouteCollector, set the receiver URL
to `http://<comma-private-ip>:8765/v1/advisory` and enter the same token.
Port 8765 serves plain HTTP on all IPv4 interfaces, so use an isolated,
trusted Wi-Fi network without port forwarding. Confirm authenticated
`/v1/status` reports `appliedToVehicle: false` and an unauthenticated request
returns HTTP 401. With no on-road Toyota telemetry, `/v1/blindspots` should
return `available: false` and null left/right readings. Treat unavailable
readings as missing data.
On the disconnected bench, authenticated `/v1/telemetry` should also return
`available: false` when no valid samples are present. During a separately
approved vehicle-connected check, open **Live Vehicle Telemetry** and confirm
fresh timestamps and expected readings. An omitted blind-spot field means the
capability was unconfirmed.

## Update an existing device checkout

The manager starts the bridge from the checkout root with
`/usr/local/venv/bin/python3 -m openpilot.drivebuddy_shadow.bridge`. The
device venv supplies Cap'n Proto. The existing enable and token files still
control opt-in and authentication.

Keep the vehicle parked, ignition off and openpilot disengaged throughout the
update. Restarting the `comma` service restarts the manager and can interrupt
openpilot and its managed processes.

On the device, confirm that `db` points to the Drive Buddy fork and the
checkout is clean and on the feature branch. Then fetch and fast-forward.

```sh
cd /data/openpilot
git remote get-url db
git status --short --branch
git branch --show-current
# Continue only on feature/drivebuddy-live-vehicle-stream with a clean checkout.
git fetch db refs/heads/feature/drivebuddy-live-vehicle-stream &&
  git merge --ff-only FETCH_HEAD
git rev-parse HEAD
```

Stop any manually started bridge with Ctrl-C in its launch terminal. If it
was backgrounded, use `pgrep -af '[o]penpilot.drivebuddy_shadow.bridge'` to
identify it and send `kill -TERM PID` to the confirmed manual process. Run
`sudo ss -ltnp 'sport = :8765'` and continue only when no process is listening
on that port. A competing listener can make the managed bridge fail to bind.

```sh
sudo systemctl restart comma
systemctl is-active comma
pgrep -af '[o]penpilot.drivebuddy_shadow.bridge'
sudo ss -ltnp 'sport = :8765'
```

With both opt-in files present, wait for one bridge process using the venv
and one listener on port 8765, then verify telemetry from Drive Buddy.

## Roll back

1. Stop the test and switch Drive Buddy away from the candidate. Remove
   `/data/drivebuddy-test/enable` and restart the manager to disable the bridge.
2. On the comma four, use **uninstall openpilot** in Software settings, then
   enter `https://openpilot.comma.ai` in setup to install comma's current
   official release. Verify the official branch boots and the bridge port is
   closed before reconnecting the vehicle harness. The official URL tracks
   current releases.
3. If the UI is unusable, use [comma's factory flashing
   procedure](https://comma.ai/support/flash-your-comma), then reinstall stock
   openpilot. Factory flashing erases on-device software and data.


### Wi-Fi recovery

While the locally opted-in bridge is running, a bounded background helper
requests a fresh Wi-Fi scan every 15 seconds if wlan0 is disconnected and
NetworkManager device autoconnect is allowed with at least one saved Wi-Fi
autoconnect profile. It does not activate a profile, force a switch, enable
the radio, change credentials, or bypass a manual disconnect. NetworkManager
continues to choose eligible saved networks, including the phone hotspot.
Failures back off to 60 seconds. The receiver continues independently.
This is an experimental connectivity-only change; verify on bench/parked
hardware with the hotspot switched off and on, without opening Wi-Fi settings.


### Driver monitoring (read-only)

Authenticated GET /v1/telemetry/driverMonitoringState exposes the existing
monitoring policy, graded alert, awareness, face detection, distraction
reasons, calibration, counters and wheel interaction. GET
/v1/telemetry/driverStateV2 exposes bounded scalar model scores for each
seating side. Both use the existing auxiliary telemetry schema and two-second
freshness enforcement. No images, raw prediction tensors, face coordinates
or video are transferred. These are diagnostic model outputs, not independent
proof of driver attention. The original driver monitoring policy and vehicle
controls are unchanged.


### Paired monitor/update diagnostics

The read-only auxiliary `deviceState` stream exposes only native `started` status. It is a diagnostic indicator, not permission to install or reboot. The Android manager may stage a validated Git download without activating it; install and reboot continue to require native offroad and fresh safety checks. Never test installation in motion.
