"""Completed Intervals.icu FIT delivery with durable COROS reconciliation."""

import random
import re
import time
from uuid import uuid4
from datetime import date, datetime, timedelta, timezone
from functools import cache
from hashlib import sha256

import requests

from . import intervals_icu
from .coros import CorosError, ImportObservation, ImportStatus
from .coros_compatibility import build_cycling_compatibility_fit
from .coros_export_state import TERMINAL_IMPORT_HOLD
from .coros_fingerprint import FitIdentity, read_fit_messages
from .coros_origin import OriginDecision, classify_origin, is_coros_metadata


# Training Hub lists neither rowing nor Nordic skiing among its documented
# import modes. Keep these gated, with an exception for tested Concept2 virtual rows.
UNVERIFIED_TRAINING_HUB_TYPES = frozenset({
    "Rowing", "VirtualRow", "NordicSki", "NordicSkiing", "CrossCountrySkiing", "SkiErg",
})


class IntervalsActivities:
    def __init__(self, http, api_key):
        self.http = http
        self.api_key = api_key

    def discover(self, oldest, newest):
        return intervals_icu.fetch_completed_activities(self.api_key, oldest, newest, http=self.http)

    def get(self, activity_id):
        return intervals_icu.fetch_completed_activity(self.api_key, activity_id, http=self.http)

    def original_fit(self, activity_id):
        return intervals_icu.download_original_fit(self.api_key, activity_id, http=self.http)


    def generated_fit(self, activity_id):
        return intervals_icu.download_generated_fit(self.api_key, activity_id, http=self.http)


def _is_concept2_virtual_row(item):
    return (
        item.get("type") == "VirtualRow"
        and str(item.get("source") or "").strip().casefold() == "concept2"
    )


def _rowing_session(fit):
    sessions = (read_fit_messages(fit) or {}).get("session_mesgs", ())
    return sessions[0] if len(sessions) == 1 else {}


def _activity_time(row):
    start = datetime.fromisoformat(row["start_date"])
    local = datetime.fromisoformat(row["start_date_local"])
    if start.utcoffset() != timedelta(0):
        raise ValueError("activity_time_invalid")
    difference = local.replace(tzinfo=None) - start.replace(tzinfo=None)
    quarters, seconds = divmod(difference.total_seconds(), 900)
    if seconds or not -48 <= quarters <= 56:
        raise ValueError("activity_timezone_unknown")
    return int(start.timestamp()), local.date(), int(quarters)


def _provider_id(row):
    external = row.get("external_id")
    provider = row.get("oauth_client_id")
    if row.get("source") == "OAUTH_CLIENT" and provider and isinstance(external, str) and external:
        return sha256(f"{provider}\0{external}".encode()).hexdigest()
    return None


def _nearby(remote, start):
    return [item for item in remote if abs(item.start - start) <= 300]


def _delay(row, error=None):
    attempts = row["attempt_count"] if row is not None else 0
    seconds = min(3600, 60 * 2 ** min(attempts, 6)) + random.randint(0, 15)
    return max(seconds, getattr(error, "retry_after", 0))


def export_coros_activities(
    intervals, coros, ledger, *, oldest, newest, dry_run=False, limit=1,
    types=(), providers=(), activity_id=None, try_unverified_sport=False, session_checked=False,
):
    summary = dict.fromkeys((
        "listed", "selected", "downloaded", "uploaded", "verified", "linked",
        "skipped", "failed", "conflicted", "pending", "source_missing", "unsupported",
    ), 0)
    now = int(time.time())
    if ledger.throttled(now):
        summary["pending"] = 1
        summary["failed"] = 1
        return {"ok": False, "code": "coros_rate_limited", **summary}
    try:
        if not session_checked:
            coros.check_session()
    except CorosError as exc:
        if exc.code == "coros_rate_limited" and not dry_run:
            ledger.defer_account(now + _delay(None, exc))
        raise
    if dry_run and activity_id is not None:
        coros.check_import_access()
    if try_unverified_sport and (activity_id is None or limit != 1):
        raise CorosError("coros_export_range_invalid")
    providers = {provider.casefold() for provider in providers}
    activities = {item["id"]: item for item in intervals.discover(oldest, newest)}
    summary["listed"] = len(activities)
    target_activity_id = activity_id
    if target_activity_id is not None and not re.fullmatch(r"i[0-9]+", target_activity_id):
        raise CorosError("coros_activity_id_invalid")
    windows = {}
    failure_code = None

    def live(day):
        if day not in windows:
            windows[day] = coros.list_activities(day - timedelta(days=1), day + timedelta(days=1))
        return windows[day]

    cycle = uuid4().hex

    def observe(uncertain):
        if not dry_run and (not uncertain or target_activity_id is None):
            ledger.observe_match(activity_id, cycle, uncertain=uncertain)

    queued = {item["activity_id"]: item for item in ledger.due(now)}
    discovered = sorted(activities, key=lambda key: str(activities[key].get("start_date", "")))
    candidates = dict.fromkeys((*queued, *discovered))
    if target_activity_id is not None:
        if target_activity_id not in candidates:
            raise CorosError("coros_activity_not_in_window")
        candidates = [target_activity_id]
    for activity_id in candidates:
        if not re.fullmatch(r"i[0-9]+", activity_id):
            summary["source_missing"] += 1
            continue
        saved = ledger.get(activity_id)
        state = saved["state"] if saved else "pending"
        owned_token = None
        compatibility_original = saved["compatibility_original_sha256"] if saved else None

        @cache
        def staged_fit():
            # Source files may change after registration. Use only bytes bound to the ledger.
            fit = intervals.original_fit(activity_id)
            digest = sha256(fit).hexdigest()
            if digest == saved["fit_sha256"]:
                return fit
            if compatibility_original and digest == compatibility_original:
                variant = build_cycling_compatibility_fit(fit, saved["start_time"])
                if variant is not None and sha256(variant).hexdigest() == saved["fit_sha256"]:
                    return variant
                return None
            source_item = activities.get(activity_id) or intervals.get(activity_id)
            if _is_concept2_virtual_row(source_item):
                fit = intervals.generated_fit(activity_id)
                if sha256(fit).hexdigest() == saved["fit_sha256"]:
                    return fit
            return None

        def saved_identity(candidate):
            observed = coros.fit_identity(candidate)
            if observed is None:
                return False
            if observed.matches(saved["fit_sha256"], saved["trace_sha256"]):
                return True
            fit = staged_fit()
            return fit is not None and observed.same_recording(FitIdentity.from_fit(fit))

        rejected = (
            state == "held" and saved["reason"] == "coros_import_failed"
            and bool(saved["job_id"] and saved["fit_sha256"])
        )
        current_item = activities.get(activity_id, {})
        compatibility_rejection = rejected and not compatibility_original and current_item.get("type") == "Ride"
        reconsider_rejection = rejected and (_is_concept2_virtual_row(current_item) or compatibility_rejection)
        compatibility_upload = compatibility_rejection or bool(compatibility_original)

        def record(new_state, when=now, **fields):
            return not dry_run and ledger.update(
                activity_id, new_state, when, expected=state,
                token=owned_token or (saved["claim_token"] if saved else None),
                matching_claim=saved is not None or owned_token is not None, **fields,
            )

        def defer_source(reason):
            return record(
                "held", now + 3600, reason="coros_import_failed" if reconsider_rejection else reason,
            )

        try:
            approved_sport_pilot = (
                try_unverified_sport and state == "held" and saved["reason"] == "coros_sport_unverified"
            )
            if (
                saved and state != "verified" and saved["next_attempt_at"] > now
                and not approved_sport_pilot
                and not (reconsider_rejection and saved["next_attempt_at"] == TERMINAL_IMPORT_HOLD)
            ):
                terminal_hold = state == "held" and saved["next_attempt_at"] == TERMINAL_IMPORT_HOLD
                summary["skipped" if terminal_hold else "pending"] += 1
                continue

            if saved and state in ("accepted", "submitting"):
                day = date.fromisoformat(saved["local_day"])
                close = _nearby(live(day), saved["start_time"])
                job = saved["job_id"]
                observation = coros.import_status(job) if job else ImportObservation(ImportStatus.UNKNOWN)
                candidate = close[0] if len(close) == 1 else None
                proven = candidate is not None and (
                    (observation.status is ImportStatus.COMPLETE and observation.label == candidate.label)
                    or saved_identity(candidate)
                )
                if not proven and job is None and saved["fit_sha256"]:
                    fit = staged_fit()
                    if fit is not None:
                        recovered = coros.find_import(
                            fit, not_before=datetime.fromtimestamp(saved["first_seen_at"], timezone.utc),
                        )
                        if recovered is not None:
                            job, observation = recovered
                            proven = (candidate is not None and observation.status is ImportStatus.COMPLETE
                                      and observation.label == candidate.label)
                if proven:
                    if candidate.local_day != day:
                        raise CorosError("coros_calendar_day_mismatch")
                    if dry_run or record("verified", label=candidate.label, job=job):
                        observe(False)
                        summary["verified"] += 1
                    continue
                if close:
                    observe(True)
                    record("accepted" if job else state, now, reason="possible_destination_duplicate", job=job)
                    summary["conflicted"] += 1
                    continue
                if observation.status is ImportStatus.FAILED:
                    reason = "coros_import_failed_final" if compatibility_original else "coros_import_failed"
                    if dry_run or record("held", TERMINAL_IMPORT_HOLD, reason=reason, job=job):
                        summary["failed"] += 1
                        failure_code = "coros_import_failed"
                    else:
                        summary["pending"] += 1
                else:
                    record("accepted" if job else state, now + _delay(saved), reason="coros_outcome_pending", job=job)
                    summary["pending"] += 1
                continue

            item = activities.get(activity_id)
            if item is None:
                item = intervals.get(activity_id)
            source = item.get("oauth_client_name") or item.get("source") or ""
            if (
                is_coros_metadata(item) or (types and item.get("type") not in types)
                or (providers and str(source).casefold() not in providers)
            ):
                summary["skipped"] += 1
                continue
            start, day, offset = _activity_time(item)
            concept2_virtual_row = _is_concept2_virtual_row(item)
            if not oldest <= day <= newest:
                if compatibility_upload and state != "verified":
                    defer_source("coros_compatibility_outside_window")
                    summary["skipped"] += 1
                    continue
                if activity_id not in queued:
                    continue
                if (concept2_virtual_row and not try_unverified_sport and state != "verified"
                        and not ledger.has_uncertain_match(activity_id)):
                    # Defer old rows so the bounded queue can reach other imports.
                    if saved and not dry_run:
                        ledger.update(
                            activity_id, state, now + 3600, reason=saved["reason"],
                            token=saved["claim_token"], matching_claim=True, expected=state,
                        )
                    summary["skipped"] += 1
                    continue
            if not dry_run and not saved:
                ledger.ensure(activity_id, now)
            if state != "verified" and not (try_unverified_sport or concept2_virtual_row) and (
                item.get("type") in UNVERIFIED_TRAINING_HUB_TYPES
                or re.search(r"(?:row|ski)\s*erg", str(item.get("device_name", "")), re.IGNORECASE)
            ):
                record("held", now + 3600, reason="coros_sport_unverified")
                summary["unsupported"] += 1
                continue
            remote = live(day)
            if state == "verified":
                if any(
                    remote_item.label == saved["label_id"] and remote_item.local_day == day
                    for remote_item in remote
                ):
                    observe(False)
                    summary["skipped"] += 1
                else:
                    close = _nearby(remote, start)
                    if len(close) == 1 and close[0].local_day == day and saved_identity(close[0]):
                        if dry_run or record("verified", label=close[0].label):
                            observe(False)
                            summary["linked"] += 1
                            continue
                    observe(True)
                    summary["conflicted"] += 1
                continue
            duration = item.get("elapsed_time")
            if type(duration) is not int or duration < 1:
                duration = None
            close = _nearby(remote, start)
            if summary["selected"] >= limit:
                continue
            if item.get("file_type") != "fit":
                defer_source("original_fit_unavailable")
                summary["source_missing"] += 1
                continue
            fit = intervals.original_fit(activity_id)
            summary["downloaded"] += 1
            if classify_origin(item, fit) is not OriginDecision.ELIGIBLE:
                defer_source("activity_origin_ineligible")
                summary["skipped"] += 1
                continue
            identity = original_identity = FitIdentity.from_fit(fit)
            if reconsider_rejection and saved["fit_sha256"] != identity.sha256:
                record("held", TERMINAL_IMPORT_HOLD, reason="coros_import_failed_final")
                summary["skipped"] += 1
                continue
            if concept2_virtual_row:
                original_session = _rowing_session(fit)
                fit = intervals.generated_fit(activity_id)
                session = _rowing_session(fit)
                if (
                    session.get("sport") != "rowing" or session.get("sub_sport") != "indoor_rowing"
                    or not original_session.get("start_time")
                    or session.get("start_time") != original_session["start_time"]
                ):
                    raise CorosError("coros_generated_rowing_invalid")
                identity = FitIdentity.from_fit(fit)
                if reconsider_rejection and saved["fit_sha256"] == identity.sha256:
                    record("held", TERMINAL_IMPORT_HOLD, reason="coros_import_failed_final")
                    summary["skipped"] += 1
                    continue
            if close:
                # Time and duration alone cannot safely establish an identity.
                observed = (coros.fit_identity(close[0])
                            if len(close) == 1 and close[0].local_day == day else None)
                if observed and (observed.same_recording(identity)
                                 or concept2_virtual_row and observed.same_recording(original_identity)):
                    if dry_run or record(
                        "verified", label=close[0].label,
                        digest=None if compatibility_original else identity.sha256,
                        trace=None if compatibility_original else identity.trace_sha256,
                        provider_id=_provider_id(item), day=day.isoformat(), start=start,
                    ):
                        observe(False)
                        summary["linked"] += 1
                        continue
                observe(True)
                record("held", now, reason="coros_import_failed" if reconsider_rejection else "possible_destination_duplicate")
                summary["conflicted"] += 1
                continue
            if concept2_virtual_row and not oldest <= day <= newest and not try_unverified_sport:
                summary["pending"] += 1
                continue
            if compatibility_upload:
                if (
                    item.get("type") != "Ride" or start != saved["start_time"] or day.isoformat() != saved["local_day"]
                    or (compatibility_original and original_identity.sha256 != compatibility_original)
                ):
                    record("held", TERMINAL_IMPORT_HOLD, reason="coros_import_failed_final")
                    summary["skipped"] += 1
                    continue
                variant = build_cycling_compatibility_fit(fit, start)
                if variant is None:
                    record("held", TERMINAL_IMPORT_HOLD, reason="coros_import_failed_final")
                    summary["skipped"] += 1
                    continue
                fit = variant
                identity = FitIdentity.from_fit(fit)
                if identity.sha256 == original_identity.sha256 or (
                    compatibility_original and identity.sha256 != saved["fit_sha256"]
                ):
                    record("held", TERMINAL_IMPORT_HOLD, reason="coros_import_failed_final")
                    summary["skipped"] += 1
                    continue
            if compatibility_upload:
                original_job = saved["job_id"] if compatibility_rejection else saved["compatibility_original_job_id"]
                if not original_job or coros.import_status(original_job).status is not ImportStatus.FAILED:
                    defer_source("coros_compatibility_failure_unconfirmed")
                    summary["pending"] += 1
                    continue
            observe(False)
            summary["selected"] += 1
            if dry_run:
                continue
            owned_token = ledger.claim(
                activity_id, now, day=day.isoformat(), start=start,
                duration=duration, digest=identity.sha256, trace=identity.trace_sha256,
                provider_id=_provider_id(item),
                held_reason=saved["reason"] if state == "held" else None,
                approved_sport_pilot=approved_sport_pilot,
                rejected_digest=saved["fit_sha256"] if reconsider_rejection else None,
                compatibility_rejected_job=saved["job_id"] if compatibility_rejection else None,
            )
            if not owned_token:
                if state in ("pending", "retry"):
                    record("held", now + 3600, reason="possible_local_duplicate")
                summary["conflicted"] += 1
                continue
            state = "staging"

            def before_register():
                nonlocal state
                if compatibility_upload:
                    latest = coros.list_activities(day - timedelta(days=1), day + timedelta(days=1))
                    if _nearby(latest, start):
                        raise CorosError("coros_compatibility_destination_changed")
                if not ledger.begin_registration(activity_id, owned_token, int(time.time())):
                    raise CorosError("coros_claim_lost")
                state = "submitting"

            job = coros.submit_fit(fit, timezone_quarters=offset, before_register=before_register)
            if not record("accepted", job=job):
                summary["failed"] += 1
                break
            windows.clear()
            summary["uploaded"] += 1
            summary["pending"] += 1
        except (CorosError, requests.RequestException, ValueError, KeyError, TypeError) as error:
            code = getattr(error, "code", "activity_read_failed")
            if state == "submitting" and code.startswith("coros_registration"):
                next_state = "submitting"
            elif state in ("pending", "retry", "staging", "submitting"):
                next_state = "retry"
                if state == "submitting" and saved and saved["state"] == "submitting":
                    next_state = state
            else:
                next_state = state
            if code != "coros_claim_lost" and not dry_run and ledger.get(activity_id) is not None:
                reason = "coros_import_failed" if reconsider_rejection and state == "held" else code
                record(next_state, now + _delay(saved, error), reason=reason)
            summary["failed"] += 1
            failure_code = code
            if code in ("coros_rate_limited", "coros_registration_rate_limited") and not dry_run:
                ledger.defer_account(now + _delay(saved, error))
            if code in (
                "coros_reauthorization_required", "coros_registration_auth_unknown",
                "coros_rate_limited", "coros_registration_rate_limited", "coros_listing_incomplete", "coros_read_failed",
            ):
                break

    summary["unresolved_matches"] = ledger.unresolved_matches()
    result = {"ok": summary["failed"] == 0, **summary}
    if failure_code:
        result["code"] = failure_code
    return result
