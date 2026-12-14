#!/usr/bin/env python3
"""Drive Buddy -> comma 4 shadow receiver. No vehicle control of any kind.

Portable Python 3 standard-library HTTP service intended for parked/bench
testing on a laptop first, and later as a *separate* process on comma hardware.
Nothing in this module imports openpilot or accesses CAN, throttle, brakes,
steering, panda or vehicle control interfaces.
"""
import argparse
import hmac
import json
import os
import threading
from collections import deque
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

if __package__:
    from .display_test import validate_display_test
else:
    from display_test import validate_display_test

MAX_BODY_BYTES = 4096
FIXED_OFFSET_KPH = 8


def validate(payload, now_ms=None):
    now_ms = int(time.time() * 1000) if now_ms is None else now_ms
    if not isinstance(payload, dict):
        raise ValueError("JSON object required")
    if payload.get("schema") != "drivebuddy.speed_advisory.v2":
        raise ValueError("unsupported schema; v2 is required")
    if payload.get("mode") != "shadow_only":
        raise ValueError("only shadow_only mode is supported")
    posted = payload.get("postedSpeedKph")
    target = payload.get("targetSpeedKph")
    offset = payload.get("offsetKph")
    for key, value in (("postedSpeedKph", posted), ("targetSpeedKph", target), ("offsetKph", offset)):
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"{key} must be an integer")
    if not 20 <= posted <= 130:
        raise ValueError("postedSpeedKph must be in 20..130")
    if offset != FIXED_OFFSET_KPH or target != posted + offset:
        raise ValueError("target must equal posted limit + 8 km/h")
    timestamp = payload.get("timestampMs")
    if isinstance(timestamp, bool) or not isinstance(timestamp, int) or abs(now_ms - timestamp) > 10_000:
        raise ValueError("timestampMs must be within 10 seconds of receiver clock")
    if payload.get("source") not in ("collected", "manual_test"):
        raise ValueError("only collected markers or manual connection tests are accepted")
    drive_id = payload.get("driveId")
    if not isinstance(drive_id, str) or not drive_id or len(drive_id) > 128:
        raise ValueError("driveId must be a nonempty string of at most 128 characters")
    return {
        "accepted": True,
        "appliedToVehicle": False,
        "mode": "shadow_only",
        "postedSpeedKph": posted,
        "offsetKph": FIXED_OFFSET_KPH,
        "targetSpeedKph": target,
    }


def make_handler(token, log_path, blindspot_provider=None, telemetry_provider=None, receipt_writer=None, aux_provider=None):
    if __package__:
        from .aux_telemetry_reader import FIELDS
    else:
        from aux_telemetry_reader import FIELDS
    aux_paths = {"/v1/telemetry/" + name: name for name in FIELDS}
    lock = threading.Lock()
    last_message = {"record": None}

    class Handler(BaseHTTPRequestHandler):
        def authorized(self):
            supplied = self.headers.get("X-DriveBuddy-Token", "")
            return bool(token) and hmac.compare_digest(supplied.encode("utf-8"), token.encode("utf-8"))

        def do_GET(self):
            if self.path not in ("/v1/status", "/v1/blindspots", "/v1/console", "/v1/telemetry", "/v1/sign-suggestions") and self.path not in aux_paths:
                return self.respond(404, {"error": "unknown path", "appliedToVehicle": False})
            if not self.authorized():
                return self.respond(401, {"error": "unauthorized", "appliedToVehicle": False})
            if self.path in aux_paths:
                stream = aux_paths[self.path]
                try:
                    snapshot = aux_provider(stream) if aux_provider else None
                except Exception:
                    snapshot = None
                return self.respond(200, snapshot or {
                    "schema": "drivebuddy.aux_telemetry.v1", "mode": "shadow_only",
                    "source": "openpilot." + stream, "appliedToVehicle": False,
                    "available": False, "capturedAtMs": None, "signals": {},
                })
            if self.path == "/v1/sign-suggestions":
                return self.respond(200, {
                    "schema": "drivebuddy.sign_suggestions.v1",
                    "mode": "shadow_only",
                    "appliedToVehicle": False,
                    "available": False,
                    "reason": "detector_unavailable",
                    "source": "unavailable",
                    "suggestions": [],
                })
            if self.path == "/v1/telemetry":
                try:
                    snapshot = telemetry_provider() if telemetry_provider is not None else None
                except Exception:
                    snapshot = None
                return self.respond(200, snapshot or {
                    "schema": "drivebuddy.vehicle_telemetry.v1",
                    "mode": "shadow_only",
                    "source": "unavailable",
                    "appliedToVehicle": False,
                    "available": False,
                    "capturedAtMs": None,
                    "signals": {},
                })
            if self.path == "/v1/console":
                # Bounded receiver diagnostic tail only; never expose arbitrary OS logs.
                try:
                    with Path(log_path).open("r", encoding="utf-8") as stream:
                        tail = list(deque(stream, maxlen=30))
                except FileNotFoundError:
                    tail = []
                except OSError:
                    return self.respond(503, {"error": "receiver log unavailable", "appliedToVehicle": False})
                entries = []
                for line in tail:
                    try:
                        item = json.loads(line)
                        advisory = item.get("advisory", {})
                        entries.append({
                            "receivedAtMs": item.get("receivedAtMs"),
                            "source": advisory.get("source"),
                            "postedSpeedKph": advisory.get("postedSpeedKph"),
                            "targetSpeedKph": advisory.get("targetSpeedKph"),
                        })
                    except (ValueError, AttributeError, TypeError):
                        continue
                return self.respond(200, {
                    "schema": "drivebuddy.receiver_console.v1",
                    "mode": "shadow_only",
                    "appliedToVehicle": False,
                    "source": "receiver_advisory_log",
                    "entries": entries,
                })
            if self.path == "/v1/blindspots":
                snapshot = blindspot_provider() if blindspot_provider is not None else None
                if not snapshot or not snapshot.get("available"):
                    snapshot = {
                        "schema": "drivebuddy.blindspot_status.v1",
                        "mode": "shadow_only",
                        "source": "unavailable",
                        "appliedToVehicle": False,
                        "available": False,
                        "leftBlindspot": None,
                        "rightBlindspot": None,
                        "capturedAtMs": None,
                    }
                # Never interpret unverified or stale sensor data as a clear lane.
                stamp = snapshot.get("capturedAtMs")
                valid = (
                    snapshot.get("schema") == "drivebuddy.blindspot_status.v1"
                    and snapshot.get("mode") == "shadow_only"
                    and snapshot.get("source") == "openpilot.carState"
                    and snapshot.get("appliedToVehicle") is False
                    and snapshot.get("available") is True
                    and type(snapshot.get("leftBlindspot")) is bool
                    and type(snapshot.get("rightBlindspot")) is bool
                    and type(stamp) is int
                    and abs(int(time.time() * 1000) - stamp) < 2500
                )
                if not valid:
                    snapshot = {
                        "schema": "drivebuddy.blindspot_status.v1",
                        "mode": "shadow_only",
                        "source": "unavailable",
                        "appliedToVehicle": False,
                        "available": False,
                        "leftBlindspot": None,
                        "rightBlindspot": None,
                        "capturedAtMs": None,
                    }
                return self.respond(200, snapshot)
            with lock:
                record = last_message["record"]
            self.respond(200, {
                "mode": "shadow_only",
                "appliedToVehicle": False,
                "lastReceived": record,
            })

        def do_POST(self):
            if self.path not in ("/v1/advisory", "/v1/cruise-preview"):
                return self.respond(404, {"error": "unknown path", "appliedToVehicle": False})
            if not self.authorized():
                return self.respond(401, {"error": "unauthorized", "appliedToVehicle": False})
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= MAX_BODY_BYTES:
                    raise ValueError("body size invalid")
                payload = json.loads(self.rfile.read(length))
                if self.path == "/v1/cruise-preview":
                    result = validate_display_test(payload)
                    if receipt_writer is None:
                        return self.respond(503, {"error": "display test unavailable", "appliedToVehicle": False})
                    with lock:
                        receipt_writer(result)
                    return self.respond(200, result)
                result = validate(payload)
                record = {
                    "receivedAtMs": int(time.time() * 1000),
                    "advisory": payload,
                    "result": result,
                }
                # Lock prevents concurrent requests from mixing log entries.
                with lock:
                    with Path(log_path).open("a", encoding="utf-8") as out:
                        out.write(json.dumps(record, separators=(",", ":")) + "\n")
                    last_message["record"] = record
            except (ValueError, TypeError, UnicodeDecodeError, json.JSONDecodeError) as ex:
                return self.respond(400, {"error": str(ex), "appliedToVehicle": False})
            except OSError:
                error = "unable to save receipt" if self.path == "/v1/cruise-preview" else "unable to write advisory log"
                return self.respond(500, {"error": error, "appliedToVehicle": False})
            print(json.dumps(record, separators=(",", ":")), flush=True)
            return self.respond(200, result)

        def respond(self, status, body):
            data = json.dumps(body).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, fmt, *args):
            pass

    return Handler


def serve(host, port, token, log_path, read_carstate=False, receipt_writer=None):
    reader = None
    if read_carstate:
        from openpilot.drivebuddy_shadow.comma_carstate_reader import CommaCarStateReader

        try:
            reader = CommaCarStateReader()
        except Exception as exc:
            print(f"Drive Buddy carState unavailable ({type(exc).__name__})", flush=True)
    aux = None
    if reader is not None:
        from openpilot.drivebuddy_shadow.aux_telemetry_reader import AuxTelemetryReader
        aux = AuxTelemetryReader()
        aux.start()
    handler = make_handler(token, log_path, reader.snapshot if reader else None,
                           reader.telemetry_snapshot if reader else None, receipt_writer=receipt_writer,
                           aux_provider=aux.snapshot if aux else None)
    with ThreadingHTTPServer((host, port), handler) as server:
        if reader is None:
            server.serve_forever()
            return

        # msgq polls on the thread that created the subscription.
        http_thread = threading.Thread(target=server.serve_forever, name="drivebuddy-http", daemon=True)
        http_thread.start()
        try:
            reader.run()
        finally:
            if aux is not None:
                aux.stop()
            server.shutdown()
            http_thread.join()


def main():
    parser = argparse.ArgumentParser(description="No-control Drive Buddy shadow receiver")
    parser.add_argument("--host", default="127.0.0.1",
                        help="Use a private trusted LAN interface only for phone testing")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--log", default="shadow-advisories.jsonl")
    parser.add_argument("--comma-carstate", action="store_true",
                        help="Read carState from installed openpilot, read-only; off by default")
    args = parser.parse_args()
    token = os.environ.get("DRIVEBUDDY_SHADOW_TOKEN", "")
    if len(token) < 16:
        parser.error("DRIVEBUDDY_SHADOW_TOKEN must be >=16 characters")
    print(f"SHADOW ONLY: http://{args.host}:{args.port}/v1/advisory", flush=True)
    print("No cruise, CAN, acceleration, braking or steering functions", flush=True)
    try:
        serve(args.host, args.port, token, args.log, args.comma_carstate)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
