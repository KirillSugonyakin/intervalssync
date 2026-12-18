from datetime import datetime, timedelta, timezone

from garmin_fit_sdk import Encoder, Profile


def fit(manufacturer, *, change=0, seconds=65):
    encoder = Encoder()
    start = datetime(2026, 12, 9, 10, tzinfo=timezone.utc)
    encoder.on_mesg(Profile["mesg_num"]["FILE_ID"], {
        "type": "activity", "manufacturer": manufacturer,
    })
    for offset in range(seconds):
        encoder.on_mesg(Profile["mesg_num"]["RECORD"], {
            "timestamp": start + timedelta(seconds=offset),
            "heart_rate": 130 + offset % 7,
            "power": 200 + offset % 23 + (change if offset == 1 else 0),
        })
    return bytes(encoder.close())


def test_independent_container_encoding_matches_when_dense_sensor_trace_is_identical():
    from intervalssync.coros_fingerprint import trace_digest

    source = fit("concept2")
    destination = fit("coros")
    assert source != destination
    expected = trace_digest(source)
    assert expected is not None
    assert trace_digest(destination) == expected
    assert trace_digest(fit("coros", change=1)) != expected


def test_sparse_sensor_trace_cannot_establish_identity():
    from intervalssync.coros_fingerprint import trace_digest

    assert trace_digest(fit("coros", seconds=8)) is None


def test_reencoded_trace_accepts_trimmed_endpoint_only_with_consistent_dense_sensors():
    from intervalssync.coros_fingerprint import FitIdentity

    original = FitIdentity.from_fit(fit("concept2"))
    assert FitIdentity.from_fit(fit("coros", seconds=64)).same_recording(original)
    assert not FitIdentity.from_fit(fit("coros", seconds=64, change=2)).same_recording(original)
    assert not FitIdentity.from_fit(fit("coros", seconds=8)).same_recording(original)
