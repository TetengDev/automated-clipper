-- Commentary review (CLP-149b): "regenerate with note" requests and the daily Discord ping.
--
-- commentary_regenerations: one row per "regenerate with note" a reviewer asked for. The
-- row count per clip is the cap (3 per Short; a failed request counts, an interrupted one
-- is retried on the same row). from_version is the version the reviewer saw (the clip
-- stays on it until the new one is rendered), note the reviewer's note (fenced as
-- untrusted when it reaches the prompt). status: 'queued' (waiting for the worker),
-- 'running' (a worker holds the day's job lease for it, worker_id), 'done' (new_version
-- is the clip's version now), 'failed' (the Short went back to review on from_version;
-- error says why, short and without secrets). next_attempt_at: a queued request waits
-- until then (the render slot was busy, the worker stopped, or the model was deferred).
-- stops: how many times a worker stopped mid-run (a stop, or a worker that died); bounded.
CREATE TABLE commentary_regenerations (
    id              INTEGER PRIMARY KEY,
    clip_id         INTEGER NOT NULL REFERENCES clips (id),
    job_id          INTEGER NOT NULL REFERENCES jobs (id),
    from_version    INTEGER NOT NULL CHECK (from_version >= 1),
    note            TEXT NOT NULL DEFAULT '',
    status          TEXT NOT NULL CHECK (status IN ('queued', 'running', 'done', 'failed')),
    worker_id       TEXT,
    new_version     INTEGER,
    error           TEXT,
    next_attempt_at TEXT,
    stops           INTEGER NOT NULL DEFAULT 0 CHECK (stops >= 0),
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);
CREATE INDEX commentary_regenerations_clip ON commentary_regenerations (clip_id);
CREATE INDEX commentary_regenerations_status ON commentary_regenerations (status, created_at);
-- At most one open request per Short.
CREATE UNIQUE INDEX commentary_regenerations_open ON commentary_regenerations (clip_id)
    WHERE status IN ('queued', 'running');

-- commentary_pings: the once-a-day "N commentary Shorts ready for review" message, one row
-- per commentary day (its job). The row is written before the message is sent, so a
-- restart or a regenerate never sends it twice. pending and attention: the day's Shorts in
-- pending_review and in needs_attention when the row was written. outcome: 'sending'
-- (written, then the worker stopped before it knew), 'sent', 'logged' (no pings webhook:
-- the message only went to the log), 'failed' (not delivered; never retried),
-- 'nothing_pending' (the day reached clips_ready with no Short to review: no message),
-- 'before_ping' (the day was ready before this migration: no message).
CREATE TABLE commentary_pings (
    job_id     INTEGER PRIMARY KEY REFERENCES jobs (id),
    account_id TEXT NOT NULL,
    day        TEXT NOT NULL,
    pending    INTEGER NOT NULL CHECK (pending >= 0),
    attention  INTEGER NOT NULL DEFAULT 0 CHECK (attention >= 0),
    outcome    TEXT NOT NULL CHECK (
        outcome IN ('sending', 'sent', 'logged', 'failed', 'nothing_pending', 'before_ping')
    ),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (account_id, day)
);

-- Days already ready never get a ping on the first start after this migration.
INSERT INTO commentary_pings (job_id, account_id, day, pending, outcome, created_at, updated_at)
SELECT id, creator, substr(item_id, -10), 0, 'before_ping', updated_at, updated_at
FROM jobs WHERE platform = 'commentary' AND status = 'clips_ready';
