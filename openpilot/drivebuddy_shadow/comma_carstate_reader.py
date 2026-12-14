"""Read bounded snapshots from the openpilot carState subscription."""

import math
import threading
import time

NUMERIC_SIGNALS = ("vEgo", "aEgo", "steeringAngleDeg")
# The Toyota DBC documents BSM detection above 10 mph.
BSM_MIN_SPEED_MPS = 4.4704
BOOLEAN_SIGNALS = ("standstill", "brakePressed", "gasPressed", "leftBlinker", "rightBlinker")


def decode_toyota_bsm(address, bus, data):
    """Decode only Toyota BSM 0x3F6 on the powertrain bus (DBC bit layout)."""
    if address != 0x3F6 or bus != 0 or len(data) != 8:
        return None
    return {
        "leftAdjacent": bool(data[0] & 0x01),
        "rightAdjacent": bool(data[0] & 0x02),
        "leftApproaching": bool(data[1] & 0x01),
        "rightApproaching": bool(data[1] & 0x04),
        "bsmAdjacentEnabled": bool(data[0] & 0x80),
        "bsmApproachingEnabled": bool(data[1] & 0x80),
    }


def decode_toyota_speed(address, bus, data):
    """Toyota SPEED (0xB4), DBC Motorola 47|16, 0.01 km/h."""
    if address != 0xB4 or bus != 0 or len(data) != 8:
        return None
    if (address + len(data) + sum(data[:-1])) & 0xFF != data[-1]:
        return None
    speed = int.from_bytes(data[5:7], "big") / 100
    return speed if 0 <= speed <= 250 else None


class CommaCarStateReader:
    STALE_AFTER_SECONDS = 2.0
    CAPABILITY_CHECK_SECONDS = 1.0

    def __init__(self):
        # Delay native imports until the opt-in bridge starts.
        import openpilot.cereal.messaging as messaging
        from openpilot.common.params import Params
        from opendbc.car.structs import CarParams
        from opendbc.car.toyota.values import ToyotaFlags

        self._params = Params()
        self._car_params = CarParams
        self._bsm_flag = ToyotaFlags.HAS_BSM
        self._subscriber = messaging.SubMaster(["carState"], poll="carState")
        self._can_socket = messaging.sub_sock("can")
        self._receive_can = messaging.recv_one_or_none
        self._raw_bsm = None
        self._raw_speed = None
        self._toyota = False
        self._lock = threading.Lock()
        self._latest = None
        self._supported = False
        self._params_blob = None

    def _detect_capability(self):
        blob = self._params.get("CarParams", block=False)
        if blob == self._params_blob:
            return

        supported = False
        toyota = False
        if blob:
            try:
                with self._car_params.from_bytes(blob) as params:
                    toyota = params.brand == "toyota" and not params.notCar
                    supported = toyota and bool(params.flags & self._bsm_flag)
            except Exception:
                # Malformed or incompatible CarParams must never enable telemetry.
                pass

        with self._lock:
            self._params_blob = blob
            self._supported = supported
            self._toyota = toyota
            self._raw_speed = None
            self._raw_bsm = None
            self._latest = None

    def _read_bsm(self):
        # Read only, bounded drain; do not publish, change carState or write CAN.
        for _ in range(64):
            event = self._receive_can(self._can_socket)
            if event is None:
                break
            if not event.valid:
                continue
            captured_mono = event.logMonoTime / 1e9
            if not 0 <= time.monotonic() - captured_mono <= self.STALE_AFTER_SECONDS:
                continue
            for frame in event.can:
                if self._toyota:
                    speed = decode_toyota_speed(frame.address, frame.src, frame.dat)
                    if speed is not None and (self._raw_speed is None or captured_mono >= self._raw_speed[1]):
                        self._raw_speed = (speed, captured_mono)
                decoded = decode_toyota_bsm(frame.address, frame.src, frame.dat) if self._supported else None
                if decoded is not None and (self._raw_bsm is None or captured_mono >= self._raw_bsm[1]):
                    self._raw_bsm = (decoded, captured_mono)

    def _read_state(self):
        sm = self._subscriber
        sm.update(500)
        with self._lock:
            if (self._supported or self._toyota) and self._can_socket is not None:
                try:
                    self._read_bsm()
                except Exception:
                    self._raw_speed = None
                    self._raw_bsm = None
            if not sm.alive["carState"] or not sm.valid["carState"]:
                self._raw_speed = None
                self._raw_bsm = None
                self._latest = None
            elif sm.updated["carState"]:
                state = sm["carState"]
                captured_mono = sm.logMonoTime["carState"] / 1e9
                age = time.monotonic() - captured_mono
                if not 0 <= age <= self.STALE_AFTER_SECONDS:
                    self._raw_speed = None
                    self._raw_bsm = None
                    self._latest = None
                    return
                captured_ms = int((time.time() - age) * 1000)
                signals = {}
                for name in NUMERIC_SIGNALS:
                    value = float(getattr(state, name))
                    if math.isfinite(value):
                        signals[name] = value
                # Display estimate only. Toyota derives this from wheel speed; it
                # is not a direct reading of the physical instrument cluster.
                cluster = float(getattr(state, "vEgoCluster", float("nan")))
                if math.isfinite(cluster) and cluster >= 0:
                    signals["vEgoCluster"] = cluster
                # Toyota cruiseState values are m/s; Openpilot vCruise values are km/h.
                cruise = getattr(state, "cruiseState", None)
                if cruise is not None:
                    for name in ("enabled", "available"):
                        value = getattr(cruise, name, None)
                        if value is not None:
                            signals["cruiseState." + name] = bool(value)
                    for name in ("speed", "speedCluster"):
                        value = float(getattr(cruise, name, float("nan")))
                        if math.isfinite(value) and value > 0:
                            signals["cruiseState." + name] = value
                for name in ("vCruise", "vCruiseCluster"):
                    value = float(getattr(state, name, float("nan")))
                    if math.isfinite(value) and 0 < value < 250:
                        signals[name] = value
                for name in BOOLEAN_SIGNALS:
                    signals[name] = bool(getattr(state, name))
                if self._supported:
                    signals.update(leftBlindspot=bool(state.leftBlindspot), rightBlindspot=bool(state.rightBlindspot))
                self._latest = (signals, captured_ms, captured_mono)

    def run(self):
        next_capability_check = 0.0
        while True:
            now = time.monotonic()
            if now >= next_capability_check:
                try:
                    self._detect_capability()
                except Exception:
                    with self._lock:
                        self._params_blob = None
                        self._supported = False
                        self._toyota = False
                        self._raw_speed = None
                        self._raw_bsm = None
                        self._latest = None
                next_capability_check = now + self.CAPABILITY_CHECK_SECONDS

            try:
                self._read_state()
            except Exception:
                with self._lock:
                    self._raw_speed = None
                    self._raw_bsm = None
                    self._latest = None
                time.sleep(0.25)

    def _fresh_sample(self, include_bsm=False):
        latest = self._latest
        now_mono = time.monotonic()
        if latest is not None and 0 <= now_mono - latest[2] <= self.STALE_AFTER_SECONDS:
            signals = latest[0].copy()
            speed = self._raw_speed
            if include_bsm and self._toyota and speed is not None:
                age = now_mono - speed[1]
                if 0 <= age <= self.STALE_AFTER_SECONDS:
                    signals["toyotaCanSpeedKph"] = speed[0]
                    signals["toyotaCanSpeedCapturedAtMs"] = int((time.time() - age) * 1000)
            raw = self._raw_bsm
            if include_bsm and self._supported and raw is not None:
                age = now_mono - raw[1]
                if 0 <= age <= self.STALE_AFTER_SECONDS:
                    signals.update(raw[0])
                    signals["bsmCapturedAtMs"] = int((time.time() - age) * 1000)
                    signals["bsmDetectionActive"] = signals.get("vEgo", 0) > BSM_MIN_SPEED_MPS
            return signals, latest[1]
        return {}, None

    def telemetry_snapshot(self):
        with self._lock:
            signals, captured_ms = self._fresh_sample(include_bsm=True)
            return {
                "schema": "drivebuddy.vehicle_telemetry.v1",
                "mode": "shadow_only",
                "source": "openpilot.carState",
                "appliedToVehicle": False,
                "available": captured_ms is not None,
                "capturedAtMs": captured_ms,
                "signals": signals.copy(),
            }

    def snapshot(self):
        with self._lock:
            signals, captured_ms = self._fresh_sample()
            available = "leftBlindspot" in signals
            return {
                "schema": "drivebuddy.blindspot_status.v1",
                "mode": "shadow_only",
                "source": "openpilot.carState",
                "appliedToVehicle": False,
                "available": available,
                "leftBlindspot": signals.get("leftBlindspot"),
                "rightBlindspot": signals.get("rightBlindspot"),
                "capturedAtMs": captured_ms if available else None,
                "vehicleCapabilityConfirmed": self._supported,
            }
