"""Small client for the authenticated COROS Training Hub importer."""

import base64
import hashlib
import json
import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from enum import StrEnum
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit

import requests

from .coros_fingerprint import FitIdentity
from .coros_upload_primitives import S3Credentials, build_upload_zip, sigv4_authorization

REGIONS = {
    "eu": ("teameuapi.coros.com", "trainingeu.coros.com", "eu-coros", {"eu-central-1"}),
    "en": ("teamapi.coros.com", "training.coros.com", "coros-s3", {"us-west-1", "us-east-1"}),
}
# The web proxy wraps its JSON storage grant in this legacy framing.
_STORAGE_FRAME = "9y78gpoERW4lBNYL"
TIMEOUT = (5, 25)


class CorosError(Exception):
    def __init__(self, code: str, *, retry_after: int = 0):
        super().__init__(code)
        self.code = code
        self.retry_after = retry_after


class ImportStatus(StrEnum):
    PENDING = "pending"
    COMPLETE = "complete"
    FAILED = "failed"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class ImportObservation:
    status: ImportStatus
    label: str | None = None


@dataclass(frozen=True)
class CorosActivity:
    label: str
    start: int
    duration: int | None = None
    sport_type: int | None = None
    local_day: date | None = None


def _identifier(value) -> str:
    if type(value) not in (str, int) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", str(value)):
        raise ValueError("invalid_identifier")
    return str(value)


def coros_refresh_cookies(cookies: dict) -> dict[str, str]:
    selected = {
        name: value for name, value in cookies.items()
        if re.fullmatch(r"acct_(?:uid|ext)_[0-9]+", name)
    }
    if (
        not any(name.startswith("acct_ext_") for name in selected)
        or any(
            not isinstance(value, str) or not re.fullmatch(r"[!-~]{1,2048}", value)
            or any(character in value for character in (';', ',', '"', chr(92)))
            for value in selected.values()
        )
    ):
        raise CorosError("coros_reauthorization_required")
    return selected


class CorosClient:
    def __init__(self, http, *, region: str, token: str, account_id: str | None):
        if region not in REGIONS or not re.fullmatch(r"[A-Za-z0-9_.=~+/-]{1,4096}", token):
            raise CorosError("coros_session_invalid")
        host, self.training_hub_host, self.bucket, self.storage_regions = REGIONS[region]
        self.base = f"https://{host}"
        self.region = region
        self._token = token
        self._http = http
        self.account_id = account_id
        self._checked = False

    @property
    def session_checked(self) -> bool:
        return self._checked

    def _request(self, method, url, *, failure, **kwargs):
        try:
            response = self._http.request(
                method, url, timeout=TIMEOUT, allow_redirects=False, **kwargs
            )
        except requests.RequestException:
            raise CorosError(failure) from None
        if response.status_code in (401, 403):
            self._checked = False
            raise CorosError("coros_reauthorization_required")
        if response.status_code == 429:
            hint = response.headers.get("Retry-After", "")
            try:
                wait = int(hint) if re.fullmatch(r"[0-9]{1,9}", hint) else max(
                    0, int((parsedate_to_datetime(hint) - datetime.now(timezone.utc)).total_seconds())
                )
            except (TypeError, ValueError, OverflowError):
                wait = 0
            raise CorosError("coros_rate_limited", retry_after=wait)
        if response.status_code != 200:
            raise CorosError(failure)
        return response

    def _data(self, method, path, *, failure="coros_read_failed", **kwargs):
        response = self._request(
            method, self.base + path, failure=failure,
            headers={"AccessToken": self._token}, **kwargs
        )
        try:
            envelope = response.json()
            result = envelope["result"]
            if result in {"1019", "401"}:
                self._checked = False
                raise CorosError("coros_reauthorization_required")
            if result != "0000":
                raise CorosError(failure)
            return envelope["data"]
        except (ValueError, KeyError, TypeError):
            raise CorosError(failure) from None

    def password_login(self, email: str, password: str) -> str:
        try:
            import bcrypt
        except ImportError:
            raise CorosError("coros_login_failed") from None

        digest = hashlib.md5(password.encode("utf-8"), usedforsecurity=False).hexdigest().encode("ascii")
        salt = bcrypt.gensalt(rounds=10)
        try:
            response = self._request(
                "POST", self.base + "/account/login", failure="coros_login_failed",
                json={
                    "account": email, "accountType": 2,
                    "p1": bcrypt.hashpw(digest, salt).decode("ascii"),
                    "p2": salt.decode("ascii"),
                },
            )
        finally:
            self._http.cookies.clear()
        try:
            envelope = response.json()
            if envelope["result"] != "0000":
                raise CorosError("coros_reauthorization_required")
            data = envelope["data"]
            if not isinstance(data, dict):
                raise TypeError
            if data.get("loginTicket") and not data.get("accessToken"):
                raise CorosError("coros_reauthorization_required")
            token = data["accessToken"]
            if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_.=~+/-]{1,4096}", token):
                raise ValueError
        except (ValueError, KeyError, TypeError):
            raise CorosError("coros_login_failed") from None
        return token

    def refresh_session(self, cookies: dict) -> tuple[str, dict[str, str]]:
        remembered = coros_refresh_cookies(cookies)
        try:
            response = self._request(
                "POST", self.base + "/account/refresh",
                failure="coros_session_refresh_failed",
                headers={"Cookie": "; ".join(f"{key}={value}" for key, value in remembered.items())},
            )
        finally:
            self._http.cookies.clear()
        try:
            envelope = response.json()
            if envelope["result"] != "0000":
                raise CorosError("coros_reauthorization_required")
            token = envelope["data"]["accessToken"]
            if not isinstance(token, str):
                raise TypeError
        except (ValueError, KeyError, TypeError):
            raise CorosError("coros_session_refresh_failed") from None
        try:
            rotated = coros_refresh_cookies(response.cookies.get_dict())
        except CorosError:
            raise CorosError("coros_session_refresh_failed") from None
        account_cookies = {key: value for key, value in remembered.items() if key.startswith("acct_uid_")}
        return token, account_cookies | rotated


    def check_session(self) -> None:
        self._checked = False
        account = self._data("GET", "/account/query")
        try:
            account_id = _identifier(account["userId"])
        except (KeyError, ValueError, TypeError):
            raise CorosError("coros_account_invalid") from None
        if self.account_id is not None and self.account_id != account_id:
            raise CorosError("coros_account_mismatch")
        self.account_id = account_id
        self._checked = True

    def list_activities(self, start_day, end_day) -> list[CorosActivity]:
        # The query is by local calendar day. A UTC day of slack on either
        # edge covers an account/recording offset without accepting stale pages.
        earliest = datetime.combine(start_day - timedelta(days=1), time.min, timezone.utc).timestamp()
        latest = datetime.combine(end_day + timedelta(days=2), time.min, timezone.utc).timestamp()
        found = {}
        expected = None
        total_pages = None
        for page in range(1, 21):
            data = self._data("GET", "/activity/query", params={
                "startDay": start_day.strftime("%Y%m%d"),
                "endDay": end_day.strftime("%Y%m%d"), "pageNumber": page, "size": 50,
            })
            try:
                count = int(data["count"])
                rows = data.get("dataList", [])
                if (
                    count == 0 and page == 1 and rows == []
                    and int(data.get("totalPage", 0)) in (0, 1)
                    and int(data.get("pageNumber", 1)) == 1
                ):
                    return []
                pages = int(data["totalPage"])
                if expected is None:
                    expected, total_pages = count, pages
                if (
                    not isinstance(rows, list) or not rows or int(data["pageNumber"]) != page
                    or pages < page or pages > 20 or count != expected or pages != total_pages
                ):
                    raise ValueError
                for item in rows:
                    label = _identifier(item["labelId"])
                    start = int(item["startTime"])
                    if label in found or not earliest <= start < latest:
                        raise ValueError
                    duration = item.get("totalTime", item.get("duration"))
                    if duration is not None:
                        duration = int(duration)
                        if duration <= 0:
                            duration = None
                    sport = item.get("sportType")
                    sport_type = int(sport) if sport is not None else None
                    reported_day = item.get("date")
                    offset = item.get("startTimezone")
                    local_day = None
                    if reported_day is not None:
                        local_day = datetime.strptime(str(reported_day), "%Y%m%d").date()
                    elif offset is not None:
                        quarters = int(offset)
                        if not -48 <= quarters <= 56:
                            raise ValueError
                        local_day = (
                            datetime.fromtimestamp(start, timezone.utc) + timedelta(minutes=quarters*15)
                        ).date()
                    if local_day is not None and not start_day <= local_day <= end_day:
                        raise ValueError
                    found[label] = CorosActivity(label, start, duration, sport_type, local_day)
                if page == pages:
                    if len(found) != count:
                        raise ValueError
                    return list(found.values())
            except (TypeError, KeyError, ValueError, AttributeError):
                raise CorosError("coros_listing_incomplete") from None
        raise CorosError("coros_listing_incomplete")

    def fit_identity(self, activity: CorosActivity) -> FitIdentity | None:
        if activity.sport_type is None:
            return None
        data = self._data(
            "POST", "/activity/detail/download", params={
                "labelId": activity.label, "sportType": activity.sport_type, "fileType": 4,
            }, json={},
        )
        try:
            url = data["fileUrl"]
            parsed = urlsplit(url)
            if (
                parsed.scheme != "https" or parsed.username or parsed.password
                or parsed.port not in (443, None) or not parsed.hostname
                or not parsed.hostname.endswith((".amazonaws.com", ".coros.com"))
            ):
                raise ValueError
        except (KeyError, TypeError, ValueError):
            raise CorosError("coros_export_url_invalid") from None
        body = bytearray()
        try:
            with self._http.get(
                url, stream=True, timeout=TIMEOUT, allow_redirects=False,
            ) as response:
                if response.status_code != 200:
                    return None
                for chunk in response.iter_content(chunk_size=65536):
                    if len(body) + len(chunk) > 16 * 1024 * 1024:
                        return None
                    body.extend(chunk)
        except requests.RequestException:
            return None
        return FitIdentity.from_fit(bytes(body)) if body[8:12] == b".FIT" else None

    def _storage_grant(self) -> S3Credentials:
        response = self._request(
            "GET", f"https://{self.training_hub_host}/api/proxy/oss/sts",
            params={"bucket": self.bucket, "service": "aws", "v": "2"},
            headers={"Cookie": f"CPL-coros-token={self._token}"},
            failure="coros_staging_failed",
        )
        try:
            body = response.json()
            if body["code"] != 200:
                raise ValueError
            wrapped = body["data"]["credentials"]
            grant = json.loads(base64.b64decode(wrapped.replace(_STORAGE_FRAME, ""), validate=True))
            result = S3Credentials(
                grant["AccessKeyId"], grant.get("SecretAccessKey") or grant.get("AccessKeySecret"),
                grant["SessionToken"],
                grant["Region"], grant["Bucket"],
            )
            if result.bucket != self.bucket or result.region not in self.storage_regions or not all(
                isinstance(value, str) and value for value in (
                    result.access_key_id, result.secret_access_key, result.session_token
                )
            ):
                raise ValueError
            return result
        except (ValueError, KeyError, TypeError, AttributeError):
            raise CorosError("coros_staging_failed") from None

    def submit_fit(self, fit: bytes, *, timezone_quarters: int, before_register) -> str:
        if not self._checked or self.account_id is None:
            raise CorosError("coros_session_unverified")
        if type(timezone_quarters) is not int or not -48 <= timezone_quarters <= 56:
            raise CorosError("coros_timezone_invalid")
        filename = "activity.fit"
        digest = hashlib.md5(fit, usedforsecurity=False).hexdigest()
        archive = build_upload_zip(fit, digest, filename)
        creds = self._storage_grant()
        key = f"fit_zip/{self.account_id}/{digest}.zip"
        host = f"{self.bucket}.s3.{creds.region}.amazonaws.com"
        timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        payload_hash = hashlib.sha256(archive).hexdigest()
        authorization = sigv4_authorization(
            creds, method="PUT", host=host, key=key, payload_hash=payload_hash,
            amz_date=timestamp,
        )
        self._request(
            "PUT", f"https://{host}/{key}", data=archive, failure="coros_staging_failed",
            headers={
                "Host": host, "Content-Type": "application/zip", "Authorization": authorization,
                "x-amz-date": timestamp, "x-amz-content-sha256": payload_hash,
                "x-amz-security-token": creds.session_token,
            },
        )
        before_register()
        try:
            data = self._data(
                "POST", "/activity/fit/import", failure="coros_registration_unknown",
                files={"jsonParameter": (None, json.dumps({
                    "source": 1, "timezone": timezone_quarters, "bucket": self.bucket,
                    "md5": digest, "size": len(archive), "object": key,
                    "serviceName": "aws", "oriFileName": filename,
                }))},
            )
        except CorosError as exc:
            code = {
                "coros_reauthorization_required": "coros_registration_auth_unknown",
                "coros_rate_limited": "coros_registration_rate_limited",
            }.get(exc.code, "coros_registration_unknown")
            raise CorosError(code, retry_after=exc.retry_after) from None
        try:
            return _identifier(data.get("id") or data.get("idString"))
        except (AttributeError, ValueError):
            raise CorosError("coros_registration_unknown") from None

    def _import_jobs(self) -> list:
        jobs = self._data("POST", "/activity/fit/getImportSportList", json={"size": 50})
        if not isinstance(jobs, list) or any(not isinstance(job, dict) for job in jobs):
            raise CorosError("coros_import_status_invalid")
        return jobs

    def check_import_access(self) -> None:
        self._import_jobs()

    def import_status(self, job_id: str) -> ImportObservation:
        jobs = self._import_jobs()
        matches = [job for job in jobs if str(job.get("id") or job.get("idString")) == job_id]
        if len(matches) != 1:
            return ImportObservation(ImportStatus.UNKNOWN)
        return self._import_observation(matches[0])

    def find_import(self, fit: bytes, *, not_before: datetime) -> tuple[str, ImportObservation] | None:
        """Recover a missing ID using the same checksum sent at registration."""
        digest = hashlib.md5(fit, usedforsecurity=False).hexdigest()
        matches = [job for job in self._import_jobs() if job.get("md5") == digest]
        if len(matches) != 1:
            return None
        job = matches[0]
        if job.get("source") != 1 or job.get("size") != 1:
            return None
        try:
            job_id = _identifier(job.get("id") or job.get("idString"))
            # Training Hub reports import creation times without a UTC offset.
            created = datetime.strptime(job["createTime"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
        except (KeyError, TypeError, ValueError):
            return None
        if created < not_before:
            return None
        return job_id, self._import_observation(job)

    @staticmethod
    def _import_observation(job: dict) -> ImportObservation:
        try:
            status = int(job["status"])
            if status < 0 or (status == 2 and int(job.get("errorSize", 0) or 0) > 0):
                return ImportObservation(ImportStatus.FAILED)
        except (KeyError, TypeError, ValueError):
            return ImportObservation(ImportStatus.UNKNOWN)
        if status == 2:
            label = job.get("labelId")
            try:
                label = _identifier(label) if label else None
            except ValueError:
                label = None
            return ImportObservation(ImportStatus.COMPLETE, label)
        return ImportObservation(ImportStatus.PENDING)
