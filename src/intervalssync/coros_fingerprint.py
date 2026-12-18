"""Private equality evidence for original and re-encoded FIT files."""

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime

from garmin_fit_sdk import Decoder, Stream


def read_fit_messages(fit: bytes) -> dict | None:
    try:
        messages, errors = Decoder(Stream.from_byte_array(bytearray(fit))).read()
    except (ValueError, RuntimeError, TypeError, IndexError, KeyError):
        return None
    return None if errors else messages


def trace_digest(fit: bytes) -> str | None:
    return _trace_digest(read_fit_messages(fit))


def _trace_digest(messages):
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

    samples: dict = field(default_factory=dict, repr=False, compare=False, hash=False)

    def same_recording(self, other):
        # Re-exports may omit individual samples or channels. Compare at the
        # original timestamps and reject disagreement in any shared channel.
        if self.matches(other.sha256, other.trace_sha256):
            return True
        common = self.samples.keys() & other.samples.keys()
        total = max(len(self.samples), len(other.samples))
        if len(common) < 60 or len(common) < 0.95 * total:
            return False
        counts = [0, 0, 0]
        distinct = [set(), set(), set()]
        for stamp in common:
            for index, (left, right) in enumerate(zip(self.samples[stamp], other.samples[stamp])):
                if left is None or right is None:
                    continue
                if left != right:
                    return False
                counts[index] += 1
                if len(distinct[index]) < 5:
                    distinct[index].add(left)
        return sum(n >= max(60, 0.90 * total) and len(v) >= 5
                   for n, v in zip(counts, distinct)) >= 2

    @classmethod
    def from_fit(cls, fit: bytes):
        messages = read_fit_messages(fit)
        samples = {}
        for record in (messages or {}).get("record_mesgs", ()):
            timestamp = record.get("timestamp")
            if not isinstance(timestamp, datetime) or timestamp.tzinfo is None or timestamp in samples:
                samples.clear()
                break
            samples[timestamp] = tuple(record.get(key) if type(record.get(key)) is int else None
                                       for key in ("heart_rate", "power", "cadence"))
        return cls(hashlib.sha256(fit).hexdigest(), _trace_digest(messages), samples)

    def matches(self, sha256: str, trace_sha256: str | None) -> bool:
        return self.sha256 == sha256 or (
            self.trace_sha256 is not None and self.trace_sha256 == trace_sha256
        )
