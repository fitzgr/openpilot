# Drive Buddy camera speed-sign detection — experimental contract

Status: design and integration specification only. **No sign recognition is installed or enabled.** Do not advertise camera-detected signs until a detector is validated.

## Architecture
- Camera frames are processed by an **independent, opt-in** detector, never by modifying openpilot's driving inference or control path.
- Recognition runs on recorded footage first. Benchmark CPU/GPU load, frame latency, temperature and memory before considering a Comma 4 on-device process.
- Existing read-only authenticated bridge may expose `GET /v1/sign-detections`; the endpoint must not imply a detector exists. If unavailable return `available:false` and an empty array.
- Never write CAN, alter cruise targets, steering, braking, or openpilot planning.

## Proposed response
```json
{
  "schema": "drivebuddy.sign_detections.v1",
  "mode": "shadow_only",
  "appliedToVehicle": false,
  "available": true,
  "detections": [{
    "id": "unique-detection-id",
    "type": "speed_limit",
    "speedKph": 80,
    "confidence": 0.94,
    "capturedAtMs": 0,
    "vehicleLatitude": 0.0,
    "vehicleLongitude": 0.0,
    "vehicleBearingDeg": 0.0,
    "estimatedSignLatitude": null,
    "estimatedSignLongitude": null,
    "imageAvailable": false
  }]
}
```

Types: `speed_limit` and `speed_limit_ahead`. Speed must be a recognized number, not inferred from navigation or a map. Coordinates are optional when no trustworthy synchronized GPS fix exists; never claim the car's position is the physical sign's location. Crop/image delivery requires a separate size-limited authenticated endpoint and privacy review. IDs must remain stable across repeated frames of the same sign.

## Safety and validation
- Reject stale, malformed, low-confidence, contradictory, or duplicated observations; expose them only for diagnostics.
- Test Ontario MAXIMUM 30–110 and MAXIMUM XX AHEAD, glare, rain, night, occlusion, opposite-direction signs and false positives.
- Android must require confirmation before saving a road fact. No automatic cruise-control changes.
- Validate camera access and hardware load while parked; do not enable continuous camera inference by default.
