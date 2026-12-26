"""Conservative FIT variant used after a confirmed COROS cycling rejection."""

from datetime import datetime, timezone
from math import isnan

from garmin_fit_sdk import CrcCalculator, Decoder, Stream


_DEVELOPER_MESSAGES = (206, 207)  # field_description, developer_data_id
_DEVELOPER_GROUPS = ("field_description_mesgs", "developer_data_id_mesgs")


def _decoder(fit):
    return Decoder(Stream.from_byte_array(bytearray(fit)))


def _standard_messages(messages):
    return {
        name: [{key: value for key, value in row.items() if key != "developer_fields"} for row in rows]
        for name, rows in messages.items()
        if name not in _DEVELOPER_GROUPS
    }


def _equal(left, right):
    if isinstance(left, float) and isinstance(right, float) and isnan(left) and isnan(right):
        return True
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(_equal(left[key], right[key]) for key in left)
    if isinstance(left, (list, tuple)) and isinstance(right, (list, tuple)):
        return len(left) == len(right) and all(_equal(a, b) for a, b in zip(left, right))
    return left == right


def _without_developer_data(fit):
    """Retain the original normal record headers, definitions and standard field bytes."""
    header_size = fit[0]
    end = header_size + int.from_bytes(fit[4:8], "little")
    if header_size not in (12, 14) or end + 2 != len(fit):
        return None

    data = bytearray()
    definitions = {}
    pos = header_size
    while pos < end:
        record_start = pos
        header = fit[pos]
        pos += 1
        if header & 0x80:  # Compressed timestamp records are outside this compatibility path.
            return None
        local = header & 15
        if header & 0x40:
            architecture = fit[pos + 1]
            if architecture not in (0, 1):
                return None
            number = int.from_bytes(fit[pos + 2:pos + 4], "big" if architecture else "little")
            fields = pos + 5
            native_end = fields + 3 * fit[pos + 4]
            native_size = sum(fit[fields + 1:native_end:3])
            pos = native_end
            extra_size = 0
            if header & 0x20:
                extra_end = pos + 1 + 3 * fit[pos]
                extra_size = sum(fit[pos + 2:extra_end:3])
                pos = extra_end
            drop = number in _DEVELOPER_MESSAGES
            definitions[local] = (native_size, extra_size, drop)
            if not drop:
                data.append(header & ~0x20)
                data.extend(fit[record_start + 1:native_end])
        else:
            native_size, extra_size, drop = definitions[local]
            if not drop:
                data.extend(fit[record_start:pos + native_size])
            pos += native_size + extra_size

    if pos != end or len(data) >= end - header_size:
        return None
    result = bytearray(fit[:header_size])
    result[4:8] = len(data).to_bytes(4, "little")
    if header_size == 14:
        result[12:14] = CrcCalculator.calculate_crc(result, 0, 12).to_bytes(2, "little")
    result.extend(data)
    result.extend(CrcCalculator.calculate_crc(result, 0, len(result)).to_bytes(2, "little"))
    return bytes(result)


def build_cycling_compatibility_fit(fit: bytes, start: int) -> bytes | None:
    """Remove only developer extensions, and require an unchanged cycling activity."""
    try:
        if not _decoder(fit).check_integrity():
            return None
        original, errors = _decoder(fit).read()
        sessions = original.get("session_mesgs", ())
        if (
            errors or len(sessions) != 1 or sessions[0].get("sport") != "cycling"
            or sessions[0].get("start_time") != datetime.fromtimestamp(start, timezone.utc)
        ):
            return None

        replacement = _without_developer_data(fit)
        if replacement is None or not _decoder(replacement).check_integrity():
            return None
        decoded, errors = _decoder(replacement).read()
        if errors or not _equal(_standard_messages(original), _standard_messages(decoded)):
            return None
        return replacement
    except (IndexError, KeyError, TypeError, ValueError, RuntimeError, OverflowError):
        return None
