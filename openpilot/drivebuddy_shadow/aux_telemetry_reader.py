"""Bounded read-only snapshots of already published openpilot services."""
import math
import threading
import time

FIELDS = {
    "radarState": ("leadOne.present", "leadOne.dRel", "leadOne.vRel", "leadOne.vLead", "leadOne.radar",
                   "leadTwo.present", "leadTwo.dRel", "leadTwo.vRel", "leadTwo.vLead", "leadTwo.radar"),
    "driverMonitoringState": ("alertLevel", "activePolicy", "lockout", "lockoutCount",
                              "lockoutMinutesRemaining", "alert3Count", "noResponseCount",
                              "noResponseForceDecel", "alwaysOn", "alwaysOnLockout", "isRHD",
                              "visionPolicyState.faceDetected", "visionPolicyState.isDistracted",
                              "visionPolicyState.awarenessPercent", "visionPolicyState.distractedTypes.pose",
                              "visionPolicyState.distractedTypes.eye", "visionPolicyState.distractedTypes.phone",
                              "visionPolicyState.pose.pitch", "visionPolicyState.pose.yaw",
                              "visionPolicyState.pose.calibrated", "visionPolicyState.pose.uncertainty",
                              "visionPolicyState.wheeltouchFallbackPercent",
                              "visionPolicyState.uncertainOffroadAlertPercent",
                              "wheeltouchPolicyState.awarenessPercent", "wheeltouchPolicyState.driverInteracting"),
    # Only scalar model outputs; never expose images, face coordinates, or raw predictions.
    "driverStateV2": ("frameId", "modelExecutionTime", "wheelOnRightProb") + tuple(
        side + "." + field
        for side in ("leftDriverData", "rightDriverData")
        for field in ("faceProb", "leftEyeProb", "rightEyeProb", "leftBlinkProb",
                      "rightBlinkProb", "sunglassesProb", "phoneProb", "sleepProb")
    ),
    "selfdriveState": ("enabled", "active", "engageable", "state", "alertStatus"),
    # Diagnostic only: native device state is never an authorization to install or reboot.
    "deviceState": ("started",),
    "longitudinalPlan": ("hasLead", "fcw", "aTarget", "shouldStop"),
}

def extract_signals(stream, state):
    signals = {}
    for path in FIELDS[stream]:
        try:
            parts = path.split(".")
            if stream == "radarState" and parts[-1] != "present":
                if not bool(getattr(state, parts[0]).present):
                    continue
            value = state
            for part in parts:
                value = getattr(value, part)
            if isinstance(value, bool):
                signals[path] = value
            elif isinstance(value, (int, float)):
                if math.isfinite(value):
                    signals[path] = value
            elif path in ("alertLevel", "activePolicy", "state", "alertStatus"):
                signals[path] = str(value)[:80]
        except (AttributeError, ValueError, TypeError):
            continue
    return signals

class AuxTelemetryReader:
    def __init__(self):
        self._lock = threading.Lock()
        self._samples = {}
        self._stop = threading.Event()
        self._threads = []

    def start(self):
        for stream in FIELDS:
            thread = threading.Thread(target=self._read, args=(stream,), daemon=True, name="drivebuddy-" + stream)
            self._threads.append(thread)
            thread.start()

    def _read(self, stream):
        from openpilot.cereal import messaging
        while not self._stop.is_set():
            try:
                sm = messaging.SubMaster([stream], poll=stream)
                while not self._stop.is_set():
                    sm.update(500)
                    with self._lock:
                        if not sm.alive[stream] or not sm.valid[stream]:
                            self._samples.pop(stream, None)
                        elif sm.updated[stream]:
                            captured = sm.logMonoTime[stream] / 1e9
                            age = time.monotonic() - captured
                            values = extract_signals(stream, sm[stream])
                            if 0 <= age <= 2 and values:
                                self._samples[stream] = (captured, int((time.time() - age) * 1000), values)
                            else:
                                self._samples.pop(stream, None)
            except Exception:
                with self._lock:
                    self._samples.pop(stream, None)
                self._stop.wait(1)

    def snapshot(self, stream):
        with self._lock:
            sample = self._samples.get(stream)
            valid = sample is not None and 0 <= time.monotonic() - sample[0] <= 2
            return {"schema": "drivebuddy.aux_telemetry.v1", "mode": "shadow_only",
                    "source": "openpilot." + stream, "appliedToVehicle": False,
                    "available": valid, "capturedAtMs": sample[1] if valid else None,
                    "signals": dict(sample[2]) if valid else {}}

    def stop(self):
        self._stop.set()
        for thread in self._threads:
            thread.join(timeout=1)
