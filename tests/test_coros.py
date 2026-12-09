import io
import zipfile
from datetime import date
from unittest.mock import Mock

import pytest


def test_zip_keeps_original_bytes():
    from intervalssync.coros_upload_primitives import build_upload_zip

    with zipfile.ZipFile(io.BytesIO(build_upload_zip(b"original", "abc", "ride.fit"))) as archive:
        assert archive.read("abc/ride.fit") == b"original"


def test_session_and_complete_listing():
    from intervalssync.coros import CorosClient

    http = Mock()
    http.request.side_effect = [
        reply({"userId": "123"}),
        reply({"count": 1, "pageNumber": 1, "totalPage": 1,
               "dataList": [{"labelId": "23", "startTime": 1796810400}]}),
    ]
    client = CorosClient(http, region="eu", token="fake", account_id="123")
    client.check_session()
    assert client.list_activities(date(2026, 12, 8), date(2026, 12, 9))[0].label == "23"
    assert http.request.call_args.kwargs["allow_redirects"] is False


def test_incomplete_listing_fails_closed():
    from intervalssync.coros import CorosClient, CorosError

    http = Mock()
    http.request.return_value = reply({"count": 1, "pageNumber": 1, "totalPage": 1})
    with pytest.raises(CorosError, match="coros_listing_incomplete"):
        CorosClient(http, region="eu", token="fake", account_id="123").list_activities(
            date(2026, 12, 8), date(2026, 12, 9)
        )


def reply(data):
    response = Mock(status_code=200)
    response.json.return_value = {"result": "0000", "data": data}
    return response


@pytest.mark.parametrize(("region", "proxy", "bucket", "storage_region"), [
    ("en", "training.coros.com", "coros-s3", "us-east-1"),
    ("eu", "trainingeu.coros.com", "eu-coros", "eu-central-1"),
])
def test_upload_uses_authorized_storage_grant_and_returns_job(region, proxy, bucket, storage_region):
    import base64
    import json
    from intervalssync.coros import CorosClient

    credentials = {
        "AccessKeyId": "synthetic", "SecretAccessKey": "synthetic", "SessionToken": "synthetic",
        "Region": storage_region, "Bucket": bucket,
    }
    grant = Mock(status_code=200)
    grant.json.return_value = {"code": 200, "data": {
        "credentials": base64.b64encode(json.dumps(credentials).encode()).decode(),
    }}
    http = Mock()
    http.request.side_effect = [
        reply({"userId": "123"}), grant, Mock(status_code=200), reply({"id": "job1"}),
    ]
    client = CorosClient(http, region=region, token="fake", account_id="123")
    client.check_session()
    assert client.submit_fit(b"original", timezone_quarters=4, before_register=lambda: None) == "job1"
    storage = http.request.call_args_list[1]
    assert storage.args[1] == f"https://{proxy}/api/proxy/oss/sts"
    assert storage.kwargs["params"]["bucket"] == bucket
    put = http.request.call_args_list[2]
    assert put.args[0] == "PUT"
    assert put.args[1].startswith(f"https://{bucket}.s3.{storage_region}.amazonaws.com/")
    assert put.kwargs["headers"]["x-amz-security-token"] == "synthetic"
    assert "AccessToken" not in put.kwargs["headers"]
    params = json.loads(http.request.call_args.kwargs["files"]["jsonParameter"][1])
    assert params["timezone"] == 4
    with zipfile.ZipFile(io.BytesIO(put.kwargs["data"])) as archive:
        assert archive.read(params["md5"] + "/activity.fit") == b"original"


def test_stale_destination_listing_cannot_establish_absence():
    from intervalssync.coros import CorosClient, CorosError

    http = Mock()
    http.request.return_value = reply({
        "count": 1, "pageNumber": 1, "totalPage": 1,
        "dataList": [{"labelId": "23", "startTime": 1720000000}],
    })
    client = CorosClient(http, region="eu", token="fake", account_id="123")
    with pytest.raises(CorosError, match="coros_listing_incomplete"):
        client.list_activities(date(2026, 12, 8), date(2026, 12, 9))
