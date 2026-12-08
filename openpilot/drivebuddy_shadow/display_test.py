"""Bounded receipt shared by the bridge and the offroad comma four home screen."""
import json
import os
import tempfile
import time
from uuid import UUID
from pathlib import Path

CONFIG_DIR = Path("/data/drivebuddy-test")
RECEIPT_FILENAME = "cruise-test-receipt.json"
SCHEMA = "drivebuddy.cruise_preview.v1"
ACK_SCHEMA = "drivebuddy.cruise_preview_ack.v1"
DISPLAY_SECONDS = 30


def validate_display_test(payload):
    fields = {"schema", "mode", "appliedToVehicle", "requestId", "deltaKph", "timestampMs"}
    if not isinstance(payload, dict) or set(payload) != fields:
        raise ValueError("unexpected display test fields")
    if payload["schema"] != SCHEMA or payload["mode"] != "shadow_only" or payload["appliedToVehicle"] is not False:
        raise ValueError("unsupported display test schema or mode")
    request_id = payload["requestId"]
    if not isinstance(request_id, str) or len(request_id) != 36 or str(UUID(request_id)) != request_id:
        raise ValueError("canonical UUID requestId required")
    delta = payload["deltaKph"]
    if type(delta) is not int or delta not in (-1, 1):
        raise ValueError("deltaKph must be +1 or -1")
    received = time.time_ns() // 1_000_000
    timestamp = payload["timestampMs"]
    if type(timestamp) is not int or abs(received - timestamp) > 10_000:
        raise ValueError("timestampMs must be within 10 seconds of receiver clock")
    return {
        "schema": ACK_SCHEMA, "mode": "shadow_only", "accepted": True, "requestId": request_id,
        "appliedToVehicle": False, "deltaKph": delta, "receivedAtMs": received,
    }


def write_receipt(ack, path):
    # Publish a complete record even when the UI reads while a request arrives.
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(json.dumps({
                "deltaKph": ack["deltaKph"], "monotonicNs": time.monotonic_ns(),
                "receivedAtMs": ack["receivedAtMs"],
            }).encode())
            stream.close()
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def read_receipt_label(path=CONFIG_DIR / RECEIPT_FILENAME):
    try:
        with path.open("rb") as stream:
            receipt = json.loads(stream.read(128))
        delta = receipt["deltaKph"]
        stamp = receipt["monotonicNs"]
        received = receipt["receivedAtMs"]
        if (type(delta) is int and delta in (-1, 1) and type(stamp) is int and type(received) is int
                and 0 <= time.monotonic_ns() - stamp < DISPLAY_SECONDS * 1_000_000_000
                and 0 <= time.time_ns() // 1_000_000 - received < DISPLAY_SECONDS * 1000):
            return f"Drive Buddy test received  {delta:+d} km/h"
    except (OSError, ValueError, TypeError, KeyError):
        pass
    return ""
