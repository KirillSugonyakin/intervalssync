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
