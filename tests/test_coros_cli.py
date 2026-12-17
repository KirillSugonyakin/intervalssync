import pytest
import os
from unittest.mock import Mock

from intervalssync.cli.main import _build_parser


def test_coros_auth_verifies_before_saving_protected_session(tmp_path, monkeypatch, capsys):
    from intervalssync.cli import coros_commands

    path = tmp_path / "session.json"
    monkeypatch.setattr(coros_commands, "getpass", lambda _: "fake")
    client = Mock(account_id="123")
    monkeypatch.setattr(coros_commands, "CorosClient", lambda *a, **k: client)
    args = _build_parser().parse_args([
        "authorize-coros", "--region", "eu", "--session-file", str(path),
    ])
    assert args.func(args) == 0
    client.check_session.assert_called_once()
    assert "fake" not in capsys.readouterr().out
    assert path.stat().st_mode & 0o777 == 0o600
    assert os.path.isfile(path)

def test_coros_authorize_captures_only_the_remember_me_cookies(tmp_path, monkeypatch, capsys):
    from intervalssync.cli import coros_commands

    path = tmp_path / "session.json"
    values = iter(("web-token", "acct_uid_1=123; acct_ext_1=private-cookie; analytics=discard"))
    monkeypatch.setattr(coros_commands, "getpass", lambda _: next(values))
    previous = Mock(account_id="123")
    prior_cookies = {"acct_uid_1": "123", "acct_ext_1": "private-cookie"}
    rotated = prior_cookies | {"acct_ext_1": "rotated-cookie"}
    previous.refresh_session.return_value = ("rotated-token", rotated)
    renewed = Mock(account_id="123")
    monkeypatch.setattr(coros_commands, "CorosClient", Mock(side_effect=(previous, renewed)))
    args = _build_parser().parse_args([
        "authorize-coros", "--region", "eu", "--session-file", str(path), "--refresh-cookies",
    ])

    assert args.func(args) == 0
    previous.refresh_session.assert_called_once_with(prior_cookies)
    renewed.check_session.assert_called_once()
    saved = coros_commands._load_session(path)
    assert saved["refresh_cookies"] == rotated
    assert saved["token"] == "rotated-token"
    output = capsys.readouterr().out
    assert "private-cookie" not in output and "rotated-cookie" not in output


def test_rejected_coros_session_is_replaced_after_verification(tmp_path, monkeypatch):
    from intervalssync.cli import coros_commands
    from intervalssync.coros import CorosError

    path = tmp_path / "session.json"
    saved = {
        "region": "eu", "account_id": "123", "token": "old-token",
        "refresh_cookies": {"acct_uid_1": "123", "acct_ext_1": "old-cookie"}, "issued_at": 100,
    }
    coros_commands._save_session(path, saved)
    old = Mock()
    old.check_session.side_effect = CorosError("coros_reauthorization_required")
    old.refresh_session.return_value = ("new-token", {"acct_uid_1": "123", "acct_ext_1": "new-cookie"})
    replacement = Mock()
    factory = Mock(side_effect=(old, replacement))
    monkeypatch.setattr(coros_commands, "CorosClient", factory)

    assert coros_commands._refresh_export_session(Mock(), path, now=110) is replacement
    old.refresh_session.assert_called_once_with(saved["refresh_cookies"])
    replacement.check_session.assert_called_once()
    assert factory.call_args.kwargs == {"region": "eu", "account_id": "123", "token": "new-token"}
    assert coros_commands._load_session(path) == saved | {
        "token": "new-token", "refresh_cookies": old.refresh_session.return_value[1], "issued_at": 110,
    }


def test_coros_refresh_request_rotates_only_the_expected_cookies():
    from intervalssync.coros import CorosClient

    http = Mock()
    http.request.return_value.status_code = 200
    http.request.return_value.json.return_value = {"result": "0000", "data": {"accessToken": "new-token"}}
    http.request.return_value.cookies.get_dict.return_value = {
        "acct_ext_2": "new-cookie", "unrelated": "discard",
    }
    client = CorosClient(http, region="eu", token="old-token", account_id="123")

    assert client.refresh_session({"acct_uid_1": "123", "acct_ext_1": "old-cookie"}) == (
        "new-token", {"acct_uid_1": "123", "acct_ext_2": "new-cookie"},
    )
    http.cookies.clear.assert_called_once()
    args, kwargs = http.request.call_args
    assert args == ("POST", "https://teameuapi.coros.com/account/refresh")
    assert kwargs["headers"] == {"Cookie": "acct_uid_1=123; acct_ext_1=old-cookie"}
    assert kwargs["allow_redirects"] is False

@pytest.mark.parametrize("reason", ["coros_reauthorization_required", "coros_session_refresh_failed"])
def test_failed_proactive_coros_refresh_keeps_valid_session(tmp_path, monkeypatch, reason):
    from intervalssync.cli import coros_commands
    from intervalssync.coros import CorosError

    path = tmp_path / "session.json"
    original = {
        "region": "eu", "account_id": "123", "token": "old-token",
        "refresh_cookies": {"acct_ext_1": "old-cookie"}, "issued_at": 100,
    }
    coros_commands._save_session(path, original)
    old = Mock()
    old.refresh_session.side_effect = CorosError(reason)
    monkeypatch.setattr(coros_commands, "CorosClient", Mock(return_value=old))
    assert coros_commands._refresh_export_session(Mock(), path, now=100 + 86400) is old
    assert coros_commands._load_session(path) == original


def test_coros_refresh_rejects_replacement_for_a_different_account(tmp_path, monkeypatch):
    from intervalssync.cli import coros_commands
    from intervalssync.coros import CorosError

    path = tmp_path / "session.json"
    original = {
        "region": "eu", "account_id": "123", "token": "old-token",
        "refresh_cookies": {"acct_ext_1": "old-cookie"}, "issued_at": 100,
    }
    coros_commands._save_session(path, original)
    old, wrong = Mock(), Mock()
    old.refresh_session.return_value = ("new-token", {"acct_ext_1": "new-cookie"})
    wrong.check_session.side_effect = CorosError("coros_account_mismatch")
    monkeypatch.setattr(coros_commands, "CorosClient", Mock(side_effect=(old, wrong)))

    with pytest.raises(CorosError, match="coros_account_mismatch"):
        coros_commands._refresh_export_session(Mock(), path, now=100 + 86400)
    assert coros_commands._load_session(path) == original

def test_oversized_session_never_replaces_the_readable_session(tmp_path):
    from intervalssync.cli import coros_commands
    from intervalssync.coros import CorosError

    path = tmp_path / "session.json"
    original = {"region": "eu", "account_id": "123", "token": "old-token"}
    coros_commands._save_session(path, original)
    with pytest.raises(CorosError, match="coros_session_invalid"):
        coros_commands._save_session(path, original | {"refresh_cookies": {"acct_ext_1": "x" * 8192}})
    assert coros_commands._load_session(path) == original

def test_interrupted_rotation_retries_account_verification_without_rotating_again(tmp_path, monkeypatch):
    from intervalssync.cli import coros_commands
    from intervalssync.coros import CorosError

    path = tmp_path / "session.json"
    original = {
        "region": "eu", "account_id": "123", "token": "old-token",
        "refresh_cookies": {"acct_ext_1": "old-cookie"}, "issued_at": 100,
    }
    coros_commands._save_session(path, original)
    old, interrupted, recovered = Mock(), Mock(), Mock()
    old.refresh_session.return_value = ("new-token", {"acct_ext_1": "new-cookie"})
    interrupted.check_session.side_effect = CorosError("coros_read_failed")
    factory = Mock(side_effect=(old, interrupted, recovered))
    monkeypatch.setattr(coros_commands, "CorosClient", factory)

    with pytest.raises(CorosError, match="coros_read_failed"):
        coros_commands._refresh_export_session(Mock(), path, now=100 + 86400)
    assert coros_commands._load_session(path) == original
    pending = path.with_name("session.json.pending")
    assert pending.stat().st_mode & 0o777 == 0o600

    assert coros_commands._refresh_export_session(Mock(), path, now=200 + 86400) is recovered
    old.refresh_session.assert_called_once()
    recovered.refresh_session.assert_not_called()
    assert coros_commands._load_session(path)["token"] == "new-token"
    assert not pending.exists()

@pytest.mark.parametrize("authorized", [True, False])
def test_password_login_is_attempted_only_after_coros_session_is_rejected(tmp_path, monkeypatch, authorized):
    from intervalssync.cli import coros_commands
    from intervalssync.coros import CorosError

    session_path = tmp_path / "session.json"
    secret = tmp_path / "coros-login.json"
    secret.write_text('{"email":"rower@example.test","password":"fixture-password"}')
    secret.chmod(0o600)
    original = {"region": "eu", "account_id": "123", "token": "old-token"}
    coros_commands._save_session(session_path, original)
    old, renewed = Mock(), Mock()
    if not authorized:
        old.check_session.side_effect = CorosError("coros_reauthorization_required")
    old.password_login.return_value = "new-token"
    factory = Mock(side_effect=(old, renewed))
    monkeypatch.setattr(coros_commands, "CorosClient", factory)

    client = coros_commands._refresh_export_session(
        Mock(), session_path, now=100, login_secret=secret,
    )
    if authorized:
        assert client is old
        old.password_login.assert_not_called()
        assert coros_commands._load_session(session_path) == original
    else:
        assert client is renewed
        old.password_login.assert_called_once_with("rower@example.test", "fixture-password")
        renewed.check_session.assert_called_once()
        assert factory.call_args.kwargs == original | {"token": "new-token"}
        assert coros_commands._load_session(session_path) == original | {"token": "new-token"}
    assert "fixture-password" not in session_path.read_text()


def test_coros_password_login_uses_training_hub_format_without_reusing_old_token():
    import hashlib
    import bcrypt
    from intervalssync.coros import CorosClient

    http = Mock()
    http.request.return_value.status_code = 200
    http.request.return_value.json.return_value = {"result": "0000", "data": {"accessToken": "new-token"}}
    client = CorosClient(http, region="eu", token="old-token", account_id="123")

    assert client.password_login("rower@example.test", "fixture-password") == "new-token"
    args, kwargs = http.request.call_args
    assert args == ("POST", "https://teameuapi.coros.com/account/login")
    payload = kwargs["json"]
    assert payload["account"] == "rower@example.test"
    assert payload["accountType"] == 2
    assert payload["p1"].startswith(payload["p2"])
    digest = hashlib.md5(b"fixture-password", usedforsecurity=False).hexdigest().encode("ascii")
    assert bcrypt.checkpw(digest, payload["p1"].encode("ascii"))
    assert "old-token" not in str(kwargs)
    assert "fixture-password" not in str(kwargs)
    assert kwargs["allow_redirects"] is False

@pytest.mark.parametrize("failure", ["coros_reauthorization_required", "coros_rate_limited"])
def test_failed_password_login_leaves_existing_session_and_reports_failure(tmp_path, monkeypatch, failure):
    from intervalssync.cli import coros_commands
    from intervalssync.coros import CorosError

    session_path = tmp_path / "session.json"
    secret = tmp_path / "coros-login.json"
    secret.write_text('{"email":"rower@example.test","password":"fixture-password"}')
    secret.chmod(0o600)
    original = {"region": "eu", "account_id": "123", "token": "old-token"}
    coros_commands._save_session(session_path, original)
    old = Mock()
    old.check_session.side_effect = CorosError("coros_reauthorization_required")
    old.password_login.side_effect = CorosError(failure, retry_after=120)
    monkeypatch.setattr(coros_commands, "CorosClient", Mock(return_value=old))
    ledger = Mock()
    ledger.throttled.return_value = False

    reported = "coros_login_rate_limited" if failure == "coros_rate_limited" else failure
    with pytest.raises(CorosError, match=reported):
        coros_commands._refresh_export_session(
            Mock(), session_path, now=100, ledger=ledger, login_secret=secret,
        )
    old.password_login.assert_called_once()
    assert coros_commands._load_session(session_path) == original
    if failure == "coros_rate_limited":
        ledger.defer_account.assert_called_once_with(220)
    else:
        ledger.defer_account.assert_not_called()


def test_password_login_does_not_save_a_different_account(tmp_path, monkeypatch):
    from intervalssync.cli import coros_commands
    from intervalssync.coros import CorosError

    session_path = tmp_path / "session.json"
    secret = tmp_path / "coros-login.json"
    secret.write_text('{"email":"rower@example.test","password":"fixture-password"}')
    secret.chmod(0o600)
    original = {"region": "eu", "account_id": "123", "token": "old-token"}
    coros_commands._save_session(session_path, original)
    old, wrong = Mock(), Mock()
    old.check_session.side_effect = CorosError("coros_reauthorization_required")
    old.password_login.return_value = "wrong-token"
    wrong.check_session.side_effect = CorosError("coros_account_mismatch")
    monkeypatch.setattr(coros_commands, "CorosClient", Mock(side_effect=(old, wrong)))

    with pytest.raises(CorosError, match="coros_account_mismatch"):
        coros_commands._refresh_export_session(Mock(), session_path, now=100, login_secret=secret)
    assert coros_commands._load_session(session_path) == original
    assert not session_path.with_name("session.json.pending").exists()


def test_coros_login_keeps_the_server_rate_limit():
    from intervalssync.coros import CorosClient, CorosError

    http = Mock()
    http.request.return_value.status_code = 429
    http.request.return_value.headers = {"Retry-After": "100"}
    client = CorosClient(http, region="eu", token="old-token", account_id="123")

    with pytest.raises(CorosError, match="coros_rate_limited") as error:
        client.password_login("rower@example.test", "fixture-password")
    assert error.value.retry_after == 100
    assert "AccessToken" not in http.request.call_args.kwargs.get("headers", {})
