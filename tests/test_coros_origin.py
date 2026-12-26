import gzip
from datetime import date
from unittest.mock import MagicMock

import pytest

from intervalssync import intervals_icu


def test_activity_discovery_uses_selected_fields_and_inclusive_local_dates():
    http = MagicMock()
    http.get.return_value.status_code = 200
    http.get.return_value.json.return_value = [{"id": "i1"}]
    assert intervals_icu.fetch_completed_activities(
        "fake", date(2026, 12, 8), date(2026, 12, 9), http=http
    ) == [{"id": "i1"}]
    assert http.get.call_args.kwargs["params"]["newest"] == "2026-12-10"


@pytest.mark.parametrize(("download", "endpoint"), [
    (intervals_icu.download_original_fit, "file"),
    (intervals_icu.download_generated_fit, "fit-file"),
])
def test_fit_download_is_unwrapped_without_rewriting(download, endpoint):
    fit = bytes([12, 16, 0, 0, 3, 0, 0, 0]) + b".FITabc\x00\x00"
    http = MagicMock()
    response = http.get.return_value.__enter__.return_value
    response.status_code = 200
    response.iter_content.return_value = [gzip.compress(fit)]
    assert download("fake", "i1", http=http) == fit
    assert http.get.call_args.args[0].endswith(f"/activity/i1/{endpoint}")


@pytest.mark.parametrize(("metadata", "creator", "expected"), [
    ({"source": "COROS"}, "garmin", "coros_origin"),
    ({"source": "UPLOAD", "device_name": "Apple Watch"}, "coros", "coros_origin"),
    ({"source": "UPLOAD", "device_name": "Watch7,4"}, "development", "eligible"),
    ({"source": "UPLOAD"}, "development", "unknown_origin"),
    ({"source": "OAUTH_CLIENT", "oauth_client_name": "newforwarder"}, "concept2", "eligible"),
])
def test_origin_uses_recorder_not_forwarding_service(metadata, creator, expected):
    from intervalssync.coros_origin import OriginDecision, classify_origin
    from garmin_fit_sdk import Encoder, Profile

    encoder = Encoder()
    encoder.on_mesg(Profile["mesg_num"]["FILE_ID"], {"manufacturer": creator, "type": "activity"})
    encoder.on_mesg(Profile["mesg_num"]["DEVICE_INFO"], {"manufacturer": "coros", "device_index": 1})
    fit = bytes(encoder.close())
    assert classify_origin(metadata, fit) == OriginDecision(expected)
