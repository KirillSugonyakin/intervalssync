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
