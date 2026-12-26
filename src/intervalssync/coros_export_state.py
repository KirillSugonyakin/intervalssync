"""Transactional delivery state in the relay-owned SQLite schema."""

import sqlite3
from contextlib import closing
from pathlib import Path
from uuid import uuid4


TERMINAL_IMPORT_HOLD = 2**62


class DeliveryLedger:
    def __init__(self, path: Path, account: str, *, read_only: bool = False):
        self.path = Path(path)
        self.account = account
        self.read_only = read_only

    def __enter__(self):
        mode = "ro" if self.read_only else "rw"
        self.connection = sqlite3.connect(
            f"{self.path.resolve().as_uri()}?mode={mode}", uri=True, timeout=5,
        )
        self.connection.row_factory = sqlite3.Row
        try:
            self.connection.execute(
                "select state, job_id, compatibility_original_sha256, compatibility_original_job_id "
                "from coros_activity_exports limit 0"
            )
            self.connection.execute("select retry_at from coros_export_backoff limit 0")
        except sqlite3.Error:
            self.connection.close()
            raise
        return self

    def __exit__(self, *_):
        self.connection.close()

    def get(self, activity_id):
        return self.connection.execute(
            "select * from coros_activity_exports where account=? and activity_id=?",
            (self.account, activity_id),
        ).fetchone()

    def due(self, now):
        with closing(self.connection.execute(
            """select * from coros_activity_exports
               where account=? and (state in ('pending','retry','staging','submitting','accepted','held') or exists (
                   select 1 from coros_uncertain_matches m where m.account=coros_activity_exports.account
                   and m.activity_id=coros_activity_exports.activity_id))
                 and next_attempt_at <= ?
               order by next_attempt_at, activity_id limit 100""",
            (self.account, now),
        )) as cursor:
            return cursor.fetchall()

    def observe_match(self, activity_id, cycle, *, uncertain):
        with self.connection:
            if uncertain:
                self.connection.execute(
                    """insert into coros_uncertain_matches values (?,?,?,1)
                       on conflict(account,activity_id) do update set
                       last_cycle=excluded.last_cycle, checks=min(2,checks+1)
                       where last_cycle<>excluded.last_cycle""", (self.account, activity_id, cycle),
                )
            else:
                self.connection.execute(
                    "delete from coros_uncertain_matches where account=? and activity_id=?",
                    (self.account, activity_id),
                )

    def has_uncertain_match(self, activity_id):
        return self.connection.execute(
            "select 1 from coros_uncertain_matches where account=? and activity_id=?",
            (self.account, activity_id),
        ).fetchone() is not None

    def unresolved_matches(self):
        return self.connection.execute(
            "select count(*) from coros_uncertain_matches where account=? and checks=2", (self.account,),
        ).fetchone()[0]

    def throttled(self, now):
        return self.connection.execute(
            "select 1 from coros_export_backoff where account=? and retry_at>?",
            (self.account, now),
        ).fetchone() is not None

    def defer_account(self, until):
        with self.connection:
            self.connection.execute(
                """insert into coros_export_backoff(account,retry_at) values (?,?)
                   on conflict(account) do update set retry_at=max(retry_at,excluded.retry_at)""",
                (self.account, until),
            )

    def ensure(self, activity_id, now):
        with self.connection:
            self.connection.execute(
                """insert into coros_activity_exports
                   (account,activity_id,state,first_seen_at,next_attempt_at)
                   values (?,?,'pending',?,?) on conflict(account,activity_id) do nothing""",
                (self.account, activity_id, now, now),
            )

    def claim(
        self, activity_id, now, *, day, start, duration, digest, provider_id, trace=None,
        held_reason=None, approved_sport_pilot=False, rejected_digest=None, compatibility_rejected_job=None,
    ):
        """One process can enter registration for a source/FIT at a time."""
        token = uuid4().hex
        try:
            with self.connection:
                cursor = self.connection.execute(
                    """update coros_activity_exports
                       set state='staging', attempt_count=attempt_count+1,
                           claim_token=?, next_attempt_at=?, job_id=NULL,
                           local_day=?, start_time=?, duration_seconds=?, fit_sha256=?, trace_sha256=?, provider_id=?,
                           compatibility_original_sha256=case when ? is not null then fit_sha256
                                                               else compatibility_original_sha256 end,
                           compatibility_original_job_id=coalesce(?,compatibility_original_job_id)
                       where account=? and activity_id=? and (
                           (? is null and ? is null and next_attempt_at<=?
                            and state in ('pending','retry','staging'))
                           or (? is null and state='held' and reason=?
                               and reason not in ('coros_import_failed','coros_import_failed_final')
                               and (next_attempt_at<=? or (? and reason='coros_sport_unverified')))
                           or (state='held' and reason='coros_import_failed' and fit_sha256=?
                               and fit_sha256<>? and job_id is not null
                               and (next_attempt_at<=? or next_attempt_at=?))
                         )
                         and (? is null or (job_id=? and compatibility_original_sha256 is null))
                         and not exists (
                           select 1 from coros_activity_exports other
                           where other.account=? and other.activity_id<>?
                             and (other.compatibility_original_sha256=?
                                  or (other.state in ('staging','submitting','accepted','verified')
                                      and other.start_time between ? and ?))
                         )""",
                    (token, now + 300, day, start, duration, digest, trace, provider_id,
                     compatibility_rejected_job, compatibility_rejected_job,
                     self.account, activity_id, rejected_digest, held_reason, now,
                     rejected_digest, held_reason, now, approved_sport_pilot,
                     rejected_digest, digest, now, TERMINAL_IMPORT_HOLD,
                     compatibility_rejected_job, compatibility_rejected_job,
                     self.account, activity_id, digest, start - 300, start + 300),
                )
                return token if cursor.rowcount == 1 else None
        except sqlite3.IntegrityError:
            return None

    def begin_registration(self, activity_id, token, now):
        with self.connection:
            cursor = self.connection.execute(
                """update coros_activity_exports set state='submitting', next_attempt_at=?
                   where account=? and activity_id=? and state='staging'
                     and claim_token=? and next_attempt_at>?""",
                (now, self.account, activity_id, token, now),
            )
            return cursor.rowcount == 1

    def update(self, activity_id, state, now, *, reason=None, job=None, label=None, digest=None, provider_id=None, trace=None,
               day=None, start=None, token=None, matching_claim=False, expected):
        try:
            with self.connection:
                cursor = self.connection.execute(
                    """update coros_activity_exports set
                         state=?, next_attempt_at=?, reason=?,
                         job_id=coalesce(?,job_id), label_id=coalesce(?,label_id),
                         fit_sha256=coalesce(?,fit_sha256), trace_sha256=coalesce(?,trace_sha256),
                         provider_id=coalesce(?,provider_id),
                         local_day=coalesce(?,local_day), start_time=coalesce(?,start_time)
                       where account=? and activity_id=? and state=?
                         and ((not ? and ? is null) or claim_token is ?)""",
                    (state, now, reason, job, label, digest, trace, provider_id, day, start,
                     self.account, activity_id, expected, matching_claim, token, token),
                )
                return cursor.rowcount == 1
        except sqlite3.IntegrityError:
            return False
