"""Headless COROS export and operator-entered Training Hub session."""

import json
import os
import sqlite3
import stat
import tempfile
import time
import warnings
from contextlib import contextmanager
from datetime import date
from getpass import GetPassWarning, getpass
from pathlib import Path

import requests

from ..coros import REGIONS, CorosClient, CorosError, coros_refresh_cookies
from ..coros_export import IntervalsActivities, export_coros_activities
from ..coros_export_state import DeliveryLedger
from .env import parse_dotenv


def _load_session(path: Path):
    with _session_file(path) as handle:
        metadata = os.fstat(handle.fileno())
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_mode & 0o077:
            raise CorosError("coros_session_permissions")
        if hasattr(os, "getuid") and metadata.st_uid != os.getuid():
            raise CorosError("coros_session_permissions")
        payload = handle.read(8193)
    if len(payload) > 8192:
        raise CorosError("coros_session_invalid")
    value = json.loads(payload)
    if not isinstance(value, dict) or any(
        not isinstance(value.get(key), str) or not value[key]
        for key in ("region", "token", "account_id")
    ):
        raise CorosError("coros_session_invalid")
    if "refresh_cookies" in value and (
        not isinstance(value["refresh_cookies"], dict)
        or type(value.get("issued_at")) is not int or value["issued_at"] < 0
    ):
        raise CorosError("coros_session_invalid")
    return value


def _session_file(path: Path):
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | os.O_NONBLOCK)
    return os.fdopen(descriptor, "rb")


def _save_session(path: Path, value: dict):
    payload = json.dumps(value).encode("utf-8")
    if len(payload) > 8192:
        raise CorosError("coros_session_invalid")
    fd, filename = tempfile.mkstemp(prefix=".coros-session-", dir=path.parent)
    temporary = Path(filename)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        temporary.replace(path)
        if os.name != "nt":
            directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        temporary.unlink(missing_ok=True)


@contextmanager
def _session_lock(path: Path):
    # The relay runs on Linux. Keep manual authorization portable.
    if os.name == "nt":
        yield
        return
    import fcntl

    lock_path = path.with_name(path.name + ".lock")
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "rb") as handle:
        metadata = os.fstat(handle.fileno())
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_mode & 0o077 or metadata.st_uid != os.getuid():
            raise CorosError("coros_session_permissions")
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def _client(http, session):
    return CorosClient(http, **{key: session[key] for key in ("region", "account_id", "token")})


def _pending_session_path(path):
    return path.with_name(path.name + ".pending")


def _finish_rotation(http, path, replacement):
    pending_path = _pending_session_path(path)
    renewed = _client(http, replacement)
    try:
        renewed.check_session()
    except CorosError as exc:
        if exc.code in ("coros_account_mismatch", "coros_reauthorization_required"):
            pending_path.unlink(missing_ok=True)
        raise
    _save_session(path, replacement)
    pending_path.unlink(missing_ok=True)
    return renewed


def _save_rotated_session(http, path, session, credentials, now):
    token, cookies = credentials
    replacement = session | {"token": token, "refresh_cookies": cookies, "issued_at": now}
    _save_session(_pending_session_path(path), replacement)
    return _finish_rotation(http, path, replacement)


def _load_login_secret(path):
    try:
        with _session_file(path) as handle:
            metadata = os.fstat(handle.fileno())
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_mode & 0o077:
                raise ValueError
            payload = handle.read(8193)
        if len(payload) > 8192:
            raise ValueError
        secret = json.loads(payload)
        if not isinstance(secret, dict) or any(
            not isinstance(secret.get(key), str) or not secret[key] for key in ("email", "password")
        ):
            raise ValueError
    except (OSError, ValueError):
        raise CorosError("coros_login_secret_invalid") from None
    return secret["email"], secret["password"]


def _check_or_login(http, path, session, client, login_secret):
    try:
        client.check_session()
    except CorosError as exc:
        if exc.code != "coros_reauthorization_required":
            raise
    else:
        return client

    try:
        token = client.password_login(*_load_login_secret(login_secret))
    except CorosError as exc:
        if exc.code == "coros_rate_limited":
            raise CorosError("coros_login_rate_limited", retry_after=exc.retry_after) from None
        raise
    replacement = {"region": session["region"], "account_id": session["account_id"], "token": token}
    try:
        _save_session(_pending_session_path(path), replacement)
    except OSError:
        raise CorosError("coros_login_failed") from None
    return _finish_login(http, path, replacement)


def _finish_login(http, path, replacement):
    try:
        return _finish_rotation(http, path, replacement)
    except OSError:
        raise CorosError("coros_login_failed") from None
    except CorosError as exc:
        if exc.code in ("coros_read_failed", "coros_account_invalid"):
            raise CorosError("coros_login_failed") from None
        if exc.code == "coros_rate_limited":
            raise CorosError("coros_login_rate_limited", retry_after=exc.retry_after) from None
        raise


def _refresh_export_session(http, path, *, now, ledger=None, login_secret=None):
    with _session_lock(path):
        session = _load_session(path)
        if ledger is not None and ledger.throttled(now):
            return _client(http, session)
        try:
            return _refresh_locked_session(http, path, session, now, login_secret=login_secret)
        except CorosError as exc:
            if ledger is not None and exc.code in ("coros_rate_limited", "coros_login_rate_limited"):
                ledger.defer_account(now + max(60, exc.retry_after))
            raise


def _refresh_locked_session(http, path, session, now, *, login_secret=None):
    pending_path = _pending_session_path(path)
    try:
        replacement = _load_session(pending_path)
    except FileNotFoundError:
        replacement = None
    if replacement is not None:
        if (replacement["region"], replacement["account_id"]) != (session["region"], session["account_id"]):
            raise CorosError("coros_account_mismatch")
        if login_secret is not None:
            return _finish_login(http, path, replacement)
        return _finish_rotation(http, path, replacement)

    client = _client(http, session)
    if login_secret is not None:
        return _check_or_login(http, path, session, client, login_secret)
    cookies = session.get("refresh_cookies")
    if not cookies:
        return client

    current_valid = False
    try:
        client.check_session()
        current_valid = True
    except CorosError as exc:
        if exc.code != "coros_reauthorization_required":
            raise
    if current_valid and now - session["issued_at"] < 86400:
        return client

    try:
        credentials = client.refresh_session(cookies)
    except CorosError as exc:
        if not current_valid or exc.code == "coros_rate_limited":
            raise
        return client

    return _save_rotated_session(http, path, session, credentials, now)


def _output(ok, **fields):
    print(json.dumps({"ok": ok, **fields}))


def authorize_coros(args):
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", GetPassWarning)
            token = getpass("Training Hub session token: ").strip()
            cookies = None
            if args.refresh_cookies:
                header = getpass("Training Hub Remember me Cookie header: ").strip()
                cookies = coros_refresh_cookies(dict(
                    part.strip().split("=", 1) for part in header.split(";") if "=" in part
                ))
        with _session_lock(args.session_file), requests.Session() as http:
            try:
                previous = _load_session(args.session_file)
            except FileNotFoundError:
                previous = None
            if previous is not None and previous["region"] != args.region:
                raise CorosError("coros_account_mismatch")
            http.trust_env = False
            client = CorosClient(
                http, region=args.region, token=token,
                account_id=previous["account_id"] if previous else None,
            )
            client.check_session()
            session = {"region": args.region, "account_id": client.account_id, "token": token}
            _pending_session_path(args.session_file).unlink(missing_ok=True)
            if cookies:
                credentials = client.refresh_session(cookies)
                _save_rotated_session(http, args.session_file, session, credentials, int(time.time()))
            else:
                _save_session(args.session_file, session)
    except (CorosError, OSError, ValueError, EOFError, GetPassWarning) as exc:
        _output(False, code=getattr(exc, "code", "coros_session_setup_failed"))
        return 2
    _output(True, code="coros_session_ready")
    return 0


def export_coros(args):
    try:
        if (
            args.oldest > args.newest or (args.newest - args.oldest).days > 30
            or args.limit < 1 or (args.activity_id is not None and args.limit != 1)
            or (args.try_unverified_sport and args.activity_id is None)
        ):
            raise CorosError("coros_export_range_invalid")
        key = os.getenv("INTERVALSSYNC_INTERVALS_API_KEY")
        if args.env_file:
            values = parse_dotenv(args.env_file.read_text(encoding="utf-8"))
            key = values.get("INTERVALSSYNC_INTERVALS_API_KEY") or key
        if not key:
            raise CorosError("intervals_key_required")
        try:
            session = _load_session(args.session_file)
        except FileNotFoundError:
            raise CorosError("coros_session_missing") from None
        account = f"{session['region']}:{session['account_id']}"
        with requests.Session() as http, DeliveryLedger(
            args.db_path, account, read_only=args.dry_run,
        ) as ledger:
            http.trust_env = False
            client = _client(http, session)
            login_secret = None
            if os.getenv("COROS_AUTO_REAUTH", "").casefold() == "true":
                login_secret = Path(os.getenv("COROS_LOGIN_SECRET_FILE", "/run/secrets/coros_login"))
            cookie_refresh = (
                os.getenv("COROS_AUTO_REFRESH", "").casefold() == "true"
                and (session.get("refresh_cookies") or _pending_session_path(args.session_file).exists())
            )
            if os.name != "nt" and not args.dry_run and (login_secret is not None or cookie_refresh):
                client = _refresh_export_session(
                    http, args.session_file, now=int(time.time()), ledger=ledger,
                    login_secret=login_secret,
                )
                if (client.region, client.account_id) != (session["region"], session["account_id"]):
                    raise CorosError("coros_account_mismatch")
            summary = export_coros_activities(
                IntervalsActivities(http, key), client, ledger, oldest=args.oldest,
                newest=args.newest, dry_run=args.dry_run, limit=args.limit,
                types=tuple(args.type or ()), providers=tuple(args.provider or ()),
                activity_id=args.activity_id, try_unverified_sport=args.try_unverified_sport,
                session_checked=client.session_checked,
            )
    except (CorosError, OSError, ValueError, requests.RequestException, sqlite3.Error) as exc:
        code = getattr(exc, "code", "coros_export_failed")
        if isinstance(exc, sqlite3.Error):
            code = "coros_database_unavailable"
        _output(False, source="coros", code=code, failed=1)
        return 1
    print(json.dumps({"source": "coros", **summary}))
    return 0 if summary["ok"] else 1


def add_coros_commands(subparsers):
    auth = subparsers.add_parser("authorize-coros", help="Verify and store a Training Hub session.")
    auth.add_argument("--region", choices=tuple(REGIONS), required=True)
    auth.add_argument("--session-file", type=Path, required=True)
    auth.add_argument(
        "--refresh-cookies", action="store_true", help="Prompt for Remember me cookies and verify a token refresh.",
    )
    auth.set_defaults(func=authorize_coros)

    export = subparsers.add_parser("export-coros-activities", help="Export eligible completed FITs to COROS.")
    export.add_argument("--env-file", type=Path)
    export.add_argument("--session-file", type=Path, required=True)
    export.add_argument("--db-path", type=Path, required=True)
    export.add_argument("--oldest", type=date.fromisoformat, required=True)
    export.add_argument("--newest", type=date.fromisoformat, required=True)
    export.add_argument("--activity-id", help="Limit a pilot to one Intervals activity ID.")
    export.add_argument("--limit", type=int, default=1)
    export.add_argument("--type", action="append", help="Limit to an Intervals activity type.")
    export.add_argument("--provider", action="append", help="Limit to an Intervals provider or source.")
    export.add_argument(
        "--try-unverified-sport", action="store_true",
        help="Permit an operator-approved single activity from an unverified import mode.",
    )
    export.add_argument("--dry-run", action="store_true")
    export.add_argument("--json", action="store_true", help="Emit the status-only JSON result (default).")
    export.set_defaults(func=export_coros)
