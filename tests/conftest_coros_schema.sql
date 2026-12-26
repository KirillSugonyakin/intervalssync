create table coros_activity_exports (
  account text not null, activity_id text not null, state text not null,
  first_seen_at integer not null, next_attempt_at integer not null,
  local_day text, start_time integer, duration_seconds integer, provider_id text, fit_sha256 text, trace_sha256 text,
  claim_token text, job_id text, label_id text, attempt_count integer not null default 0,
  reason text, compatibility_original_sha256 text, compatibility_original_job_id text,
  primary key (account, activity_id),
  unique (account, provider_id), unique (account, fit_sha256), unique (account, label_id)
);

create table coros_export_backoff (account text primary key, retry_at integer not null);

create table coros_uncertain_matches (
    account text not null, activity_id text not null, last_cycle text not null,
    checks integer not null check (checks between 1 and 2),
    primary key (account, activity_id)
);
