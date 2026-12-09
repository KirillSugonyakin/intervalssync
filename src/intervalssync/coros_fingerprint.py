"""Private equality evidence for original and re-encoded FIT files."""

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime

from garmin_fit_sdk import Decoder, Stream


def read_fit_messages(fit: bytes) -> dict | None:
    try:
        messages, errors = Decoder(Stream.from_byte_array(bytearray(fit))).read()
    except (ValueError, RuntimeError, TypeError, IndexError, KeyError):
        return None
    return None if errors else messages


def trace_digest(fit: bytes) -> str | None:
    messages = read_fit_messages(fit)
    if not messages:
        return None
    digest = hashlib.sha256(b"coros-sensor-trace:1\n")
    used = 0
    values = set()
    for row in messages.get("record_mesgs", []):
        timestamp = row.get("timestamp")
        if not isinstance(timestamp, datetime) or timestamp.tzinfo is None:
            continue
        sensors = tuple(
            row[name] if type(row.get(name)) is int else None
            for name in ("heart_rate", "power", "cadence")
        )
        if sum(value is not None for value in sensors) < 2:
            continue
        digest.update(json.dumps((int(timestamp.timestamp()), *sensors)).encode())
        digest.update(b"\n")
        used += 1
        if len(values) < 5:
            values.add(sensors)
    return digest.hexdigest() if used >= 60 and len(values) >= 5 else None


@dataclass(frozen=True)
class FitIdentity:
    sha256: str
    trace_sha256: str | None

    @classmethod
    def from_fit(cls, fit: bytes):
        return cls(hashlib.sha256(fit).hexdigest(), trace_digest(fit))

    def matches(self, sha256: str, trace_sha256: str | None) -> bool:
        return self.sha256 == sha256 or (
            self.trace_sha256 is not None and self.trace_sha256 == trace_sha256
        )
