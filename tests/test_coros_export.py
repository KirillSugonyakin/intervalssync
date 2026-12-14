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
    encoder = Encoder()
    encoder.on_mesg(Profile["mesg_num"]["FILE_ID"], {"manufacturer": "concept2", "type": "activity"})
    intervals.original_fit.return_value = bytes(encoder.close())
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
    assert destination.submit_fit.call_args.args[0] == intervals.original_fit.return_value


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


def test_existing_concept2_virtual_row_is_linked_without_registering(database, concept2_export):
    from intervalssync.coros_export import export_coros_activities
    from intervalssync.coros_export_state import DeliveryLedger

    intervals, destination = concept2_export
    destination.list_activities.return_value = [CorosActivity("label-1", START, 1200, local_day=DAY)]
    destination.fit_identity.return_value = FitIdentity.from_fit(intervals.original_fit.return_value)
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
