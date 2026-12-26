from datetime import datetime, timezone

import pytest
from garmin_fit_sdk import Encoder

from intervalssync.coros_compatibility import build_cycling_compatibility_fit
from intervalssync.coros_fingerprint import read_fit_messages


START = datetime(2026, 12, 9, 10, tzinfo=timezone.utc)


def activity_fit(*, sport="cycling", extensions=True):
    encoder = Encoder()
    encoder.on_mesg(0, {"type": "activity", "manufacturer": "garmin", "time_created": START})
    record = {"timestamp": START, "heart_rate": 130, "power": 210, "position_lat": 12345}
    if extensions:
        developer = {"developer_data_index": 0, "application_id": list(range(16))}
        field = {
            "developer_data_index": 0, "field_definition_number": 0, "fit_base_type_id": 2,
            "field_name": "synthetic", "units": "rpm",
        }
        encoder.add_developer_field("0_0", developer, field)
        encoder.on_mesg(207, developer)
        encoder.on_mesg(206, field)
        record["developer_fields"] = {"0_0": 42}
    encoder.on_mesg(20, record)
    encoder.on_mesg(19, {"start_time": START, "total_timer_time": 120, "total_elapsed_time": 135})
    encoder.on_mesg(18, {
        "start_time": START, "sport": sport, "sub_sport": "road",
        "total_timer_time": 120, "total_elapsed_time": 135,
    })
    return bytes(encoder.close())


def test_cycling_compatibility_preserves_standard_messages():
    original = activity_fit()
    assert read_fit_messages(original)["record_mesgs"][0]["developer_fields"]
    replacement = build_cycling_compatibility_fit(original, int(START.timestamp()))
    assert replacement is not None
    assert len(replacement) < len(original)
    assert read_fit_messages(replacement) == read_fit_messages(activity_fit(extensions=False))


@pytest.mark.parametrize("reason", ["wrong_start", "wrong_sport", "no_extensions", "invalid_crc"])
def test_cycling_compatibility_refuses_unverified_transformations(reason):
    original = activity_fit(sport="running" if reason == "wrong_sport" else "cycling",
                            extensions=reason != "no_extensions")
    if reason == "invalid_crc":
        original = original[:-1] + bytes([original[-1] ^ 1])
    start = int(START.timestamp()) + (1 if reason == "wrong_start" else 0)
    assert build_cycling_compatibility_fit(original, start) is None
