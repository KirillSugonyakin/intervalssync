from datetime import date
from pathlib import Path
import sqlite3

import pytest
from unittest.mock import Mock

from intervalssync.coros_fingerprint import FitIdentity
from intervalssync.coros import CorosActivity, CorosError, ImportObservation, ImportStatus

DAY = date(2026, 12, 9)
START = 1796810400
ACTIVITY = {
    "id": "i1", "type": "Ride", "source": "UPLOAD", "device_name": "Apple Watch",
    "start_date": "2026-12-09T10:00:00Z", "start_date_local": "2026-12-09T11:00:00",
    "elapsed_time": 1200, "file_type": "fit",
}


@pytest.fixture
def database(tmp_path):
    path = tmp_path / "relay.db"
    with sqlite3.connect(path) as connection:
        connection.executescript(Path(__file__).with_name("conftest_coros_schema.sql").read_text())
    return path


def source():
    intervals = Mock()
    intervals.discover.return_value = [ACTIVITY]
    intervals.original_fit.return_value = b"fit"
    destination = Mock(region="eu", account_id="1")
    destination.list_activities.return_value = []
    destination.find_import.return_value = None
    def submit(*_, before_register, **__):
        before_register()
        return "job-1"

    destination.submit_fit.side_effect = submit
    return intervals, destination


def test_registration_timeout_survives_restart_without_a_second_write(database, monkeypatch):
    from intervalssync import coros_export
    from intervalssync.coros_export_state import DeliveryLedger
    from intervalssync.coros_origin import OriginDecision

    monkeypatch.setattr(coros_export, "classify_origin", lambda *args: OriginDecision.ELIGIBLE)
    intervals, dest = source()
    def uncertain(*_, before_register, **__):
        before_register()
        raise CorosError("coros_registration_unknown")

    dest.submit_fit.side_effect = uncertain
    with DeliveryLedger(database, "eu:1") as ledger:
        report = coros_export.export_coros_activities(intervals, dest, ledger, oldest=DAY, newest=DAY)
        assert not report["ok"]
        assert ledger.get("i1")["state"] == "submitting"
    with DeliveryLedger(database, "eu:1") as ledger:
        coros_export.export_coros_activities(intervals, dest, ledger, oldest=DAY, newest=DAY)
    dest.submit_fit.assert_called_once()


def test_job_is_resumed_after_restart(database, monkeypatch):
    from intervalssync import coros_export
    from intervalssync.coros_export_state import DeliveryLedger
    from intervalssync.coros_origin import OriginDecision

    monkeypatch.setattr(coros_export, "classify_origin", lambda *args: OriginDecision.ELIGIBLE)
    intervals, dest = source()
    dest.import_status.return_value = ImportObservation(ImportStatus.PENDING)
    with DeliveryLedger(database, "eu:1") as ledger:
        coros_export.export_coros_activities(intervals, dest, ledger, oldest=DAY, newest=DAY)
        assert ledger.get("i1")["job_id"] == "job-1"
    dest.import_status.return_value = ImportObservation(ImportStatus.COMPLETE, 'label-1')
    dest.list_activities.return_value = [CorosActivity("label-1", START, 1200, local_day=DAY)]
    with DeliveryLedger(database, "eu:1") as ledger:
        report = coros_export.export_coros_activities(intervals, dest, ledger, oldest=DAY, newest=DAY)
        assert report["verified"] == 1
        assert ledger.get("i1")["label_id"] == "label-1"
    dest.submit_fit.assert_called_once()


def test_dry_run_does_not_register_or_checkpoint(database, monkeypatch):
    from intervalssync import coros_export
    from intervalssync.coros_export_state import DeliveryLedger
    from intervalssync.coros_origin import OriginDecision

    monkeypatch.setattr(coros_export, "classify_origin", lambda *args: OriginDecision.ELIGIBLE)
    intervals, dest = source()
    with DeliveryLedger(database, "eu:1") as ledger:
        result = coros_export.export_coros_activities(
            intervals, dest, ledger, oldest=DAY, newest=DAY, dry_run=True,
        )
        assert result["selected"] == 1
        assert ledger.get("i1") is None
    dest.submit_fit.assert_not_called()


def test_existing_exact_fit_is_linked_without_registering(database, monkeypatch):
    from intervalssync import coros_export
    from intervalssync.coros_export_state import DeliveryLedger
    from intervalssync.coros_origin import OriginDecision

    monkeypatch.setattr(coros_export, "classify_origin", lambda *args: OriginDecision.ELIGIBLE)
    intervals, dest = source()
    dest.list_activities.return_value = [CorosActivity("label-1", START, 1200, 201, DAY)]
    dest.fit_identity.return_value = FitIdentity.from_fit(b"fit")
    with DeliveryLedger(database, "eu:1") as ledger:
        report = coros_export.export_coros_activities(intervals, dest, ledger, oldest=DAY, newest=DAY)
        assert report["linked"] == 1
        assert ledger.get("i1")["label_id"] == "label-1"
    dest.submit_fit.assert_not_called()


def test_candidate_with_unknown_provenance_never_registers(database, monkeypatch):
    from intervalssync import coros_export
    from intervalssync.coros_export_state import DeliveryLedger
    from intervalssync.coros_origin import OriginDecision

    monkeypatch.setattr(coros_export, "classify_origin", lambda *args: OriginDecision.UNKNOWN)
    intervals, dest = source()
    with DeliveryLedger(database, "eu:1") as ledger:
        report = coros_export.export_coros_activities(intervals, dest, ledger, oldest=DAY, newest=DAY)
        assert report["skipped"] == 1
        assert ledger.get("i1")["state"] == "held"
    dest.submit_fit.assert_not_called()


def test_reencoded_parallel_candidate_stays_held_while_first_is_pending(database, monkeypatch):
    from intervalssync import coros_export
    from intervalssync.coros_export_state import DeliveryLedger
    from intervalssync.coros_origin import OriginDecision

    monkeypatch.setattr(coros_export, "classify_origin", lambda *args: OriginDecision.ELIGIBLE)
    intervals, destination = source()
    intervals.discover.return_value = [ACTIVITY, ACTIVITY | {"id": "i2"}]
    intervals.original_fit.side_effect = [b"fit", b"different encoding"]
    with DeliveryLedger(database, "eu:1") as ledger:
        coros_export.export_coros_activities(intervals, destination, ledger, oldest=DAY, newest=DAY, limit=2)
    destination.submit_fit.assert_called_once()


def test_explicit_activity_id_limits_pilot_even_with_other_eligible_records(database, monkeypatch):
    from intervalssync import coros_export
    from intervalssync.coros_export_state import DeliveryLedger
    from intervalssync.coros_origin import OriginDecision

    monkeypatch.setattr(coros_export, "classify_origin", lambda *args: OriginDecision.ELIGIBLE)
    intervals, destination = source()
    intervals.discover.return_value = [ACTIVITY, ACTIVITY | {"id": "i2"}]
    with DeliveryLedger(database, "eu:1") as ledger:
        coros_export.export_coros_activities(
            intervals, destination, ledger, oldest=DAY, newest=DAY, activity_id="i2",
        )
        assert ledger.get("i1") is None
        assert ledger.get("i2")["state"] == "accepted"
    intervals.original_fit.assert_called_once_with("i2")


def test_expired_staging_claim_can_retry_but_previous_owner_cannot_register(database):
    from intervalssync.coros_export_state import DeliveryLedger

    with DeliveryLedger(database, "eu:1") as ledger:
        ledger.ensure("i1", 10)
        values = dict(day="2026-12-09", start=START, duration=1200, digest="abc", provider_id=None)
        first = ledger.claim("i1", 10, **values)
        assert not ledger.claim("i1", 11, **values)
        second = ledger.claim("i1", 360, **values)
        assert first != second and second
        assert not ledger.begin_registration("i1", first, 360)
        assert ledger.begin_registration("i1", second, 360)


def test_completed_job_without_identity_does_not_claim_nearby_native_record(database, monkeypatch):
    from intervalssync import coros_export
    from intervalssync.coros_export_state import DeliveryLedger
    from intervalssync.coros_origin import OriginDecision

    monkeypatch.setattr(coros_export, "classify_origin", lambda *args: OriginDecision.ELIGIBLE)
    intervals, destination = source()
    destination.import_status.return_value = ImportObservation(ImportStatus.COMPLETE)
    with DeliveryLedger(database, "eu:1") as ledger:
        coros_export.export_coros_activities(intervals, destination, ledger, oldest=DAY, newest=DAY)
        destination.list_activities.return_value = [CorosActivity("native-id", START, 1200)]
        destination.fit_identity.return_value = FitIdentity("different", None)
        summary = coros_export.export_coros_activities(intervals, destination, ledger, oldest=DAY, newest=DAY)
        assert summary["verified"] == 0
        assert ledger.get("i1")["state"] == "accepted"
    destination.submit_fit.assert_called_once()


def test_registration_rate_limit_survives_restart_and_stops_other_uploads(database, monkeypatch):
    from intervalssync import coros_export
    from intervalssync.coros_export_state import DeliveryLedger
    from intervalssync.coros_origin import OriginDecision

    monkeypatch.setattr(coros_export, "classify_origin", lambda *args: OriginDecision.ELIGIBLE)
    intervals, destination = source()
    intervals.discover.return_value = [ACTIVITY, ACTIVITY | {"id": "i2"}]

    def limited(*_, before_register, **__):
        before_register()
        raise CorosError("coros_registration_rate_limited", retry_after=7200)

    destination.submit_fit.side_effect = limited
    with DeliveryLedger(database, "eu:1") as ledger:
        summary = coros_export.export_coros_activities(
            intervals, destination, ledger, oldest=DAY, newest=DAY, limit=2,
        )
        assert summary["code"] == "coros_registration_rate_limited"
    destination.check_session.reset_mock()
    with DeliveryLedger(database, "eu:1") as ledger:
        summary = coros_export.export_coros_activities(
            intervals, destination, ledger, oldest=DAY, newest=DAY, limit=2,
        )
        assert summary["code"] == "coros_rate_limited"
    destination.check_session.assert_not_called()
    destination.submit_fit.assert_called_once()


def test_completed_job_on_wrong_calendar_day_stays_unverified(database, monkeypatch):
    from intervalssync import coros_export
    from intervalssync.coros_export_state import DeliveryLedger
    from intervalssync.coros_origin import OriginDecision

    monkeypatch.setattr(coros_export, "classify_origin", lambda *args: OriginDecision.ELIGIBLE)
    intervals, destination = source()
    with DeliveryLedger(database, "eu:1") as ledger:
        coros_export.export_coros_activities(intervals, destination, ledger, oldest=DAY, newest=DAY)
        destination.import_status.return_value = ImportObservation(ImportStatus.COMPLETE, "label-1")
        destination.list_activities.return_value = [
            CorosActivity("label-1", START, local_day=date(2026, 12, 8))
        ]
        summary = coros_export.export_coros_activities(
            intervals, destination, ledger, oldest=DAY, newest=DAY,
        )
        assert summary["verified"] == 0
        assert summary["code"] == "coros_calendar_day_mismatch"
        assert ledger.get("i1")["state"] == "accepted"
    destination.submit_fit.assert_called_once()


def test_unverified_erg_mode_is_held_without_fetching_or_registering(database):
    from intervalssync import coros_export
    from intervalssync.coros_export_state import DeliveryLedger

    intervals, destination = source()
    intervals.discover.return_value = [ACTIVITY | {"type": "VirtualRow"}]
    with DeliveryLedger(database, "eu:1") as ledger:
        result = coros_export.export_coros_activities(
            intervals, destination, ledger, oldest=DAY, newest=DAY,
        )
        assert result["unsupported"] == 1
        assert ledger.get("i1")["reason"] == "coros_sport_unverified"
    intervals.original_fit.assert_not_called()
    destination.submit_fit.assert_not_called()


def test_pilot_dry_run_checks_import_status_access_without_writes(database):
    from intervalssync import coros_export
    from intervalssync.coros_export_state import DeliveryLedger

    intervals, destination = source()
    destination.check_import_access.side_effect = CorosError("coros_import_status_invalid")
    with DeliveryLedger(database, "eu:1") as ledger, pytest.raises(
        CorosError, match="coros_import_status_invalid"
    ):
        coros_export.export_coros_activities(
            intervals, destination, ledger, oldest=DAY, newest=DAY, dry_run=True, activity_id="i1",
        )
    destination.submit_fit.assert_not_called()


def test_explicit_sport_pilot_can_select_previously_held_activity(database, monkeypatch):
    from intervalssync import coros_export
    from intervalssync.coros_export_state import DeliveryLedger
    from intervalssync.coros_origin import OriginDecision

    monkeypatch.setattr(coros_export, "classify_origin", lambda *args: OriginDecision.ELIGIBLE)
    intervals, destination = source()
    intervals.discover.return_value = [ACTIVITY | {"type": "VirtualRow"}]
    with DeliveryLedger(database, "eu:1") as ledger:
        coros_export.export_coros_activities(intervals, destination, ledger, oldest=DAY, newest=DAY)
        result = coros_export.export_coros_activities(
            intervals, destination, ledger, oldest=DAY, newest=DAY,
            activity_id="i1", try_unverified_sport=True,
        )
        assert result["uploaded"] == 1
        assert ledger.get("i1")["state"] == "accepted"
    destination.submit_fit.assert_called_once()


def test_provider_filter_is_optional_and_limits_only_new_candidates(database, monkeypatch):
    from intervalssync import coros_export
    from intervalssync.coros_export_state import DeliveryLedger
    from intervalssync.coros_origin import OriginDecision

    monkeypatch.setattr(coros_export, "classify_origin", lambda *args: OriginDecision.ELIGIBLE)
    intervals, destination = source()
    intervals.discover.return_value = [
        ACTIVITY | {"id": "i1", "oauth_client_name": "A"},
        ACTIVITY | {"id": "i2", "oauth_client_name": "B"},
    ]
    with DeliveryLedger(database, "eu:1") as ledger:
        coros_export.export_coros_activities(
            intervals, destination, ledger, oldest=DAY, newest=DAY, providers=("b",),
        )
        assert ledger.get("i1") is None
        assert ledger.get("i2")["state"] == "accepted"
    intervals.original_fit.assert_called_once_with("i2")


@pytest.fixture
def concept2_export():
    from garmin_fit_sdk import Encoder, Profile

    intervals, destination = source()
    row = ACTIVITY | {"type": "VirtualRow", "source": "CONCEPT2", "device_name": "Concept2"}
    def fit(manufacturer, sport):
        encoder = Encoder()
        encoder.on_mesg(Profile["mesg_num"]["FILE_ID"], {"manufacturer": manufacturer, "type": "activity"})
        encoder.on_mesg(Profile["mesg_num"]["SESSION"], {
            "sport": sport, "sub_sport": "indoor_rowing", "start_time": 1134122400,
        })
        return bytes(encoder.close())

    intervals.original_fit.return_value = fit("concept2", "fitness_equipment")
    intervals.generated_fit.return_value = fit("development", "rowing")
    intervals.discover.return_value = [row]
    intervals.get.return_value = row
    return intervals, destination


@pytest.mark.parametrize("previously_held", [False, True])
def test_concept2_virtual_row_registers_once_and_verifies(database, concept2_export, previously_held):
    from intervalssync.coros_export import export_coros_activities
    from intervalssync.coros_export_state import DeliveryLedger

    intervals, destination = concept2_export
    with DeliveryLedger(database, "eu:1") as ledger:
        if previously_held:
            ledger.ensure("i1", 0)
            assert ledger.update("i1", "held", 0, expected="pending", reason="coros_sport_unverified")
        report = export_coros_activities(intervals, destination, ledger, oldest=DAY, newest=DAY)
        assert report["uploaded"] == 1
        assert report["unsupported"] == 0
        assert ledger.get("i1")["state"] == "accepted"

    destination.import_status.return_value = ImportObservation(ImportStatus.COMPLETE, "label-1")
    destination.list_activities.return_value = [CorosActivity("label-1", START, 1200, local_day=DAY)]
    with DeliveryLedger(database, "eu:1") as ledger:
        report = export_coros_activities(intervals, destination, ledger, oldest=DAY, newest=DAY)
        assert report["verified"] == 1
        assert ledger.get("i1")["state"] == "verified"
    destination.submit_fit.assert_called_once()
    assert destination.submit_fit.call_args.args[0] == intervals.generated_fit.return_value


@pytest.mark.parametrize(("state", "reason"), [
    ("held", "coros_sport_unverified"),
    ("held", "possible_destination_duplicate"),
    ("retry", "activity_read_failed"),
])
def test_unsent_concept2_virtual_row_outside_window_is_deferred(database, concept2_export, state, reason):
    from intervalssync.coros_export import export_coros_activities
    from intervalssync.coros_export_state import DeliveryLedger

    intervals, destination = concept2_export
    intervals.discover.return_value = []
    next_day = date(2026, 12, 10)
    with DeliveryLedger(database, "eu:1") as ledger:
        ledger.ensure("i1", 0)
        assert ledger.update("i1", state, 0, expected="pending", reason=reason)
        report = export_coros_activities(intervals, destination, ledger, oldest=next_day, newest=next_day)
        assert report["uploaded"] == 0
        assert ledger.get("i1")["next_attempt_at"] > 0
        assert ledger.get("i1")["state"] == state
        assert ledger.get("i1")["reason"] == reason
    intervals.original_fit.assert_not_called()
    destination.submit_fit.assert_not_called()


@pytest.mark.parametrize("overrides", [
    {"source": "UPLOAD", "device_name": "Concept2 RowErg"},
    {"type": "SkiErg", "device_name": "Concept2 SkiErg"},
])
def test_other_erg_activities_still_require_a_pilot(database, concept2_export, overrides):
    from intervalssync.coros_export import export_coros_activities
    from intervalssync.coros_export_state import DeliveryLedger

    intervals, destination = concept2_export
    intervals.discover.return_value = [intervals.get.return_value | overrides]
    with DeliveryLedger(database, "eu:1") as ledger:
        report = export_coros_activities(intervals, destination, ledger, oldest=DAY, newest=DAY)
        assert report["unsupported"] == 1
        assert ledger.get("i1")["reason"] == "coros_sport_unverified"
    intervals.original_fit.assert_not_called()
    destination.submit_fit.assert_not_called()


@pytest.mark.parametrize("recorded_version", ["generated_fit", "original_fit"])
def test_existing_concept2_virtual_row_is_linked_without_registering(
    database, concept2_export, recorded_version,
):
    from intervalssync.coros_export import export_coros_activities
    from intervalssync.coros_export_state import DeliveryLedger

    intervals, destination = concept2_export
    destination.list_activities.return_value = [CorosActivity("label-1", START, 1200, local_day=DAY)]
    destination.fit_identity.return_value = FitIdentity.from_fit(getattr(intervals, recorded_version).return_value)
    with DeliveryLedger(database, "eu:1") as ledger:
        report = export_coros_activities(intervals, destination, ledger, oldest=DAY, newest=DAY)
        assert report["linked"] == 1
        assert ledger.get("i1")["state"] == "verified"
    destination.submit_fit.assert_not_called()


def test_expired_concept2_holds_yield_to_pending_verification(database, concept2_export):
    from intervalssync.coros_export import export_coros_activities
    from intervalssync.coros_export_state import DeliveryLedger

    intervals, destination = concept2_export
    intervals.discover.return_value = []
    destination.import_status.return_value = ImportObservation(ImportStatus.COMPLETE, "label-1")
    destination.list_activities.return_value = [CorosActivity("label-1", START, 1200, local_day=DAY)]
    next_day = date(2026, 12, 10)
    with DeliveryLedger(database, "eu:1") as ledger:
        for index in range(1, 101):
            activity_id = f"i{index}"
            ledger.ensure(activity_id, 0)
            assert ledger.update(
                activity_id, "held", 0, expected="pending", reason="coros_sport_unverified",
            )
        ledger.ensure("i101", 1)
        assert ledger.update(
            "i101", "accepted", 1, expected="pending", job="job-1", day=DAY.isoformat(), start=START,
        )
        export_coros_activities(intervals, destination, ledger, oldest=next_day, newest=next_day)
        report = export_coros_activities(intervals, destination, ledger, oldest=next_day, newest=next_day)
        assert report["verified"] == 1
        assert ledger.get("i101")["state"] == "verified"
    intervals.original_fit.assert_not_called()
    destination.submit_fit.assert_not_called()

@pytest.mark.parametrize("reject_generated", [False, True])
def test_concept2_replaces_only_a_rejected_original(database, concept2_export, reject_generated):
    from intervalssync.coros_export import export_coros_activities
    from intervalssync.coros_export_state import DeliveryLedger

    intervals, destination = concept2_export
    old_fit = intervals.generated_fit.return_value if reject_generated else intervals.original_fit.return_value
    old_identity = FitIdentity.from_fit(old_fit)

    def verify_job_cleared(*_, before_register, **__):
        before_register()
        assert ledger.get("i1")["job_id"] is None
        return "job-2"

    destination.submit_fit.side_effect = verify_job_cleared
    with DeliveryLedger(database, "eu:1") as ledger:
        ledger.ensure("i1", 0)
        assert ledger.update(
            "i1", "held", 2**62, expected="pending", reason="coros_import_failed",
            job="job-1", digest=old_identity.sha256, start=START, day=DAY.isoformat(),
        )
        report = export_coros_activities(intervals, destination, ledger, oldest=DAY, newest=DAY)
        if reject_generated:
            assert report["uploaded"] == 0
            assert ledger.get("i1")["state"] == "held"
            destination.submit_fit.assert_not_called()
        else:
            assert report["uploaded"] == 1
            saved = ledger.get("i1")
            assert saved["job_id"] == "job-2"
            assert saved["fit_sha256"] == FitIdentity.from_fit(intervals.generated_fit.return_value).sha256
            destination.submit_fit.assert_called_once()


def test_concept2_generated_fit_must_identify_indoor_rowing(database, concept2_export):
    from intervalssync.coros_export import export_coros_activities
    from intervalssync.coros_export_state import DeliveryLedger

    intervals, destination = concept2_export
    intervals.generated_fit.return_value = intervals.original_fit.return_value
    with DeliveryLedger(database, "eu:1") as ledger:
        report = export_coros_activities(intervals, destination, ledger, oldest=DAY, newest=DAY)
        assert report["failed"] == 1
        assert report["code"] == "coros_generated_rowing_invalid"
    destination.submit_fit.assert_not_called()

def test_concept2_replacement_keeps_rejection_when_a_nearby_record_conflicts(database, concept2_export):
    from intervalssync.coros_export import export_coros_activities
    from intervalssync.coros_export_state import DeliveryLedger

    intervals, destination = concept2_export
    destination.list_activities.return_value = [CorosActivity("nearby", START, 1200, local_day=DAY)]
    destination.fit_identity.return_value = FitIdentity("different", None)
    old_identity = FitIdentity.from_fit(intervals.original_fit.return_value)
    with DeliveryLedger(database, "eu:1") as ledger:
        ledger.ensure("i1", 0)
        assert ledger.update(
            "i1", "held", 2**62, expected="pending", reason="coros_import_failed",
            job="job-1", digest=old_identity.sha256, start=START, day=DAY.isoformat(),
        )
        report = export_coros_activities(intervals, destination, ledger, oldest=DAY, newest=DAY)
        assert report["conflicted"] == 1
        saved = ledger.get("i1")
        assert saved["reason"] == "coros_import_failed"
        assert saved["fit_sha256"] == old_identity.sha256
        assert saved["job_id"] == "job-1"
    destination.submit_fit.assert_not_called()


def test_replacement_claim_requires_a_due_and_unchanged_rejection(database):
    from intervalssync.coros_export_state import DeliveryLedger

    with DeliveryLedger(database, "eu:1") as ledger:
        ledger.ensure("i1", 0)
        claim = dict(day=DAY.isoformat(), start=START, duration=1200, digest="new", provider_id=None)
        assert not ledger.claim("i1", 20, rejected_digest="old", **claim)
        assert ledger.update(
            "i1", "held", 30, expected="pending", reason="coros_import_failed",
            job="job-1", digest="old",
        )
        assert not ledger.claim("i1", 20, rejected_digest="old", **claim)
        assert not ledger.claim("i1", 30, rejected_digest="other", **claim)
        assert not ledger.claim("i1", 30, rejected_digest="old", **(claim | {"digest": "old"}))
        assert ledger.claim("i1", 30, rejected_digest="old", **claim)

def test_late_rejection_does_not_change_the_replacement_job(database, concept2_export):
    from intervalssync.coros_export import export_coros_activities
    from intervalssync.coros_export_state import DeliveryLedger

    intervals, destination = concept2_export
    old_digest = FitIdentity.from_fit(intervals.original_fit.return_value).sha256
    new_digest = FitIdentity.from_fit(intervals.generated_fit.return_value).sha256
    claim = dict(day=DAY.isoformat(), start=START, duration=1200, provider_id=None)
    with DeliveryLedger(database, "eu:1") as ledger:
        ledger.ensure("i1", 0)
        old_claim = ledger.claim("i1", 0, digest=old_digest, **claim)
        assert ledger.begin_registration("i1", old_claim, 0)
        assert ledger.update("i1", "accepted", 0, expected="submitting", job="job-1", token=old_claim)

        def late_rejection(job):
            assert job == "job-1"
            assert ledger.update(
                "i1", "held", 2**62, expected="accepted", reason="coros_import_failed", token=old_claim,
            )
            replacement = ledger.claim("i1", 1, digest=new_digest, rejected_digest=old_digest, **claim)
            assert ledger.begin_registration("i1", replacement, 1)
            assert ledger.update(
                "i1", "accepted", 1, expected="submitting", job="job-2", token=replacement,
            )
            return ImportObservation(ImportStatus.FAILED)

        destination.import_status.side_effect = late_rejection
        report = export_coros_activities(intervals, destination, ledger, oldest=DAY, newest=DAY)
        assert report["failed"] == 0
        assert ledger.get("i1")["state"] == "accepted"
        assert ledger.get("i1")["job_id"] == "job-2"


def test_uncertain_match_counts_distinct_cycles_and_clears_after_relink(database, monkeypatch):
    from intervalssync import coros_export
    from intervalssync.coros_export_state import DeliveryLedger
    intervals, dest = source()
    intervals.original_fit.return_value = b"fit"
    monkeypatch.setattr(coros_export, "classify_origin", lambda *_: coros_export.OriginDecision.ELIGIBLE)
    with DeliveryLedger(database, "eu:1") as ledger:
        ledger.ensure("i1", 0)
        ledger.update("i1", "verified", 0, expected="pending", label="old", day=DAY.isoformat(),
                      start=START, digest=FitIdentity.from_fit(b"fit").sha256)
        dest.list_activities.return_value = [CorosActivity("changed", START, 1200, 999, DAY)]
        dest.fit_identity.return_value = FitIdentity.from_fit(b"other")
        def run(**kwargs):
            return coros_export.export_coros_activities(intervals, dest, ledger, oldest=DAY, newest=DAY, **kwargs)
        assert run()["unresolved_matches"] == 0
        assert run(dry_run=True)["unresolved_matches"] == 0
    with DeliveryLedger(database, "eu:1") as ledger:
        assert run()["unresolved_matches"] == 1
        dest.fit_identity.return_value = FitIdentity.from_fit(b"fit")
        assert run()["unresolved_matches"] == 0
        assert ledger.get("i1")["label_id"] == "changed"
        assert run()["skipped"] == 1
    dest.submit_fit.assert_not_called()


@pytest.mark.parametrize(("job_status", "same_fit", "dry_run", "expected_state"), [
    (ImportStatus.FAILED, True, False, "held"),
    (ImportStatus.PENDING, True, False, "accepted"),
    (ImportStatus.COMPLETE, True, False, "verified"),
    (ImportStatus.FAILED, True, True, "submitting"),
    (ImportStatus.FAILED, False, False, "submitting"),
    (None, True, False, "submitting"),
])
def test_recover_missing_job_from_the_previously_staged_fit(database, job_status, same_fit, dry_run, expected_state):
    from intervalssync.coros_export import export_coros_activities
    from intervalssync.coros_export_state import DeliveryLedger, TERMINAL_IMPORT_HOLD

    intervals, dest = source()
    intervals.original_fit.return_value = b"fit" if same_fit else b"changed"
    label = "label-1" if job_status is ImportStatus.COMPLETE else None
    dest.find_import.return_value = ("recovered", ImportObservation(job_status, label)) if job_status else None
    if label:
        dest.list_activities.return_value = [CorosActivity(label, START, 1200, local_day=DAY)]
        dest.fit_identity.return_value = None
    with DeliveryLedger(database, "eu:1") as ledger:
        ledger.ensure("i1", 10)
        token = ledger.claim("i1", 10, day=DAY.isoformat(), start=START,
                             digest=FitIdentity.from_fit(b"fit").sha256, duration=1200, provider_id=None)
        assert ledger.begin_registration("i1", token, 11)
        result = export_coros_activities(intervals, dest, ledger, oldest=DAY, newest=DAY, dry_run=dry_run)
        saved = ledger.get("i1")
        assert saved["state"] == expected_state
        assert saved["job_id"] == (None if expected_state == "submitting" else "recovered")
        assert saved["label_id"] == label
        if same_fit and job_status is ImportStatus.FAILED:
            assert result["failed"] == 1
            assert result["code"] == "coros_import_failed"
        if expected_state == "held":
            assert saved["reason"] == "coros_import_failed"
            assert saved["next_attempt_at"] == TERMINAL_IMPORT_HOLD
    dest.submit_fit.assert_not_called()
    if same_fit:
        dest.find_import.assert_called_once()
    else:
        dest.find_import.assert_not_called()


def test_rejected_ride_uses_one_compatibility_registration_across_restart(database, monkeypatch):
    from intervalssync import coros_export
    from intervalssync.coros_export_state import DeliveryLedger, TERMINAL_IMPORT_HOLD
    from intervalssync.coros_origin import OriginDecision

    monkeypatch.setattr(coros_export, "classify_origin", lambda *args: OriginDecision.ELIGIBLE)
    monkeypatch.setattr(coros_export, "build_cycling_compatibility_fit", lambda fit, start: b"compat")
    intervals, dest = source()
    original_sha = FitIdentity.from_fit(b"fit").sha256
    compat_sha = FitIdentity.from_fit(b"compat").sha256
    dest.import_status.return_value = ImportObservation(ImportStatus.FAILED)

    def uncertain(fit, *, before_register, **_):
        assert fit == b"compat"
        before_register()
        raise CorosError("coros_registration_unknown")

    dest.submit_fit.side_effect = uncertain
    with DeliveryLedger(database, "eu:1") as ledger:
        ledger.ensure("i1", 10)
        assert ledger.update(
            "i1", "held", TERMINAL_IMPORT_HOLD, expected="pending", day=DAY.isoformat(), start=START,
            digest=original_sha, job="original-job", reason="coros_import_failed",
        )
        preview = coros_export.export_coros_activities(intervals, dest, ledger, oldest=DAY, newest=DAY, dry_run=True)
        assert preview["selected"] == 1
        assert ledger.get("i1")["job_id"] == "original-job"
        dest.submit_fit.assert_not_called()
        report = coros_export.export_coros_activities(intervals, dest, ledger, oldest=DAY, newest=DAY)
        assert report["code"] == "coros_registration_unknown"
        saved = ledger.get("i1")
        assert saved["state"] == "submitting"
        assert saved["fit_sha256"] == compat_sha
        assert saved["compatibility_original_sha256"] == original_sha
        assert saved["compatibility_original_job_id"] == "original-job"
        assert ledger.update("i1", "submitting", 0, expected="submitting", token=saved["claim_token"])

    dest.find_import.return_value = ("compat-job", ImportObservation(ImportStatus.FAILED))
    with DeliveryLedger(database, "eu:1") as ledger:
        report = coros_export.export_coros_activities(intervals, dest, ledger, oldest=DAY, newest=DAY)
        assert report["code"] == "coros_import_failed"
        saved = ledger.get("i1")
        assert saved["state"] == "held"
        assert saved["reason"] == "coros_import_failed_final"
        assert saved["job_id"] == "compat-job"
        assert saved["compatibility_original_job_id"] == "original-job"
        report = coros_export.export_coros_activities(intervals, dest, ledger, oldest=DAY, newest=DAY)
        assert report["pending"] == 0
    assert dest.find_import.call_args.args == (b"compat",)
    dest.submit_fit.assert_called_once()


@pytest.mark.parametrize("condition", ["nearby", "listing_incomplete", "original_pending", "changed_fit"])
def test_compatibility_registration_is_blocked_without_complete_absence_and_terminal_failure(
    database, monkeypatch, condition,
):
    from intervalssync import coros_export
    from intervalssync.coros_export_state import DeliveryLedger, TERMINAL_IMPORT_HOLD
    from intervalssync.coros_origin import OriginDecision

    monkeypatch.setattr(coros_export, "classify_origin", lambda *args: OriginDecision.ELIGIBLE)
    monkeypatch.setattr(coros_export, "build_cycling_compatibility_fit", lambda fit, start: b"compat")
    intervals, dest = source()
    dest.import_status.return_value = ImportObservation(
        ImportStatus.PENDING if condition == "original_pending" else ImportStatus.FAILED
    )
    if condition == "nearby":
        dest.list_activities.return_value = [CorosActivity("other", START, 1200, local_day=DAY)]
        dest.fit_identity.return_value = None
    if condition == "listing_incomplete":
        dest.list_activities.side_effect = CorosError("coros_listing_incomplete")
    if condition == "changed_fit":
        intervals.original_fit.return_value = b"changed"

    with DeliveryLedger(database, "eu:1") as ledger:
        ledger.ensure("i1", 10)
        assert ledger.update(
            "i1", "held", TERMINAL_IMPORT_HOLD, expected="pending", day=DAY.isoformat(), start=START,
            digest=FitIdentity.from_fit(b"fit").sha256, job="original-job", reason="coros_import_failed",
        )
        coros_export.export_coros_activities(intervals, dest, ledger, oldest=DAY, newest=DAY)
        saved = ledger.get("i1")
        assert saved["state"] == "held"
        assert saved["job_id"] == "original-job"
        assert saved["compatibility_original_job_id"] is None
    dest.submit_fit.assert_not_called()
