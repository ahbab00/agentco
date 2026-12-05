-- Shared memory. One owner agent per record; ownership enforced in store.py.

CREATE TABLE IF NOT EXISTS tasks (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_agent   TEXT NOT NULL,
    ref           TEXT,                       -- idempotency key, e.g. 'email:thread:<id>'
    title         TEXT NOT NULL,
    kind          TEXT NOT NULL DEFAULT 'routine' CHECK (kind IN ('routine','decision')),
    status        TEXT NOT NULL DEFAULT 'open'
                  CHECK (status IN ('open','in_progress','done','needs_user','failed')),
    payload_json  TEXT NOT NULL DEFAULT '{}',
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL,
    snooze_until  TEXT,                       -- open task hidden until this UTC time
    closed_reason TEXT,                       -- done | not_relevant | recategorized
    closed_at     TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_tasks_owner_ref
    ON tasks(owner_agent, ref) WHERE ref IS NOT NULL;

CREATE TABLE IF NOT EXISTS facts (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_agent TEXT NOT NULL,
    key         TEXT NOT NULL UNIQUE,
    value       TEXT NOT NULL,
    source      TEXT,
    confidence  REAL,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

-- Decisions are append-only (used from Phase 3). A user override is a NEW row
-- pointing at the one it overrides.
CREATE TABLE IF NOT EXISTS decisions (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    topic         TEXT NOT NULL,
    options_json  TEXT NOT NULL,
    scores_json   TEXT NOT NULL,
    winner        TEXT NOT NULL,
    reason        TEXT NOT NULL,
    decided_by    TEXT NOT NULL CHECK (decided_by IN ('judge','user')),
    overrides_id  INTEGER REFERENCES decisions(id),
    created_at    TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS decisions_no_update BEFORE UPDATE ON decisions
BEGIN SELECT RAISE(ABORT, 'decisions is append-only'); END;
CREATE TRIGGER IF NOT EXISTS decisions_no_delete BEFORE DELETE ON decisions
BEGIN SELECT RAISE(ABORT, 'decisions is append-only'); END;

-- Send approvals. State machine (see agentco/approvals.py):
--   pending -> cancelled | sending | (blocked)
--   sending -> sent | dryrun | failed | blocked
--   (a draft the user rejects is recorded as rejected)
CREATE TABLE IF NOT EXISTS approvals (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    agent            TEXT NOT NULL,
    action           TEXT NOT NULL,
    payload_json     TEXT NOT NULL DEFAULT '{}',
    status           TEXT NOT NULL DEFAULT 'pending'
                     CHECK (status IN ('pending','cancelled','sending','sent','failed',
                                       'blocked','rejected','dryrun')),
    created_at       TEXT NOT NULL,
    resolved_at      TEXT,
    thread_id        TEXT,
    draft_id         TEXT,
    content_hash     TEXT,
    execute_at       TEXT,
    sent_message_id  TEXT,
    error            TEXT,
    confirmed_json   TEXT NOT NULL DEFAULT '[]'
);
-- At most ONE send in flight, enforced by the database itself.
CREATE UNIQUE INDEX IF NOT EXISTS ux_one_inflight_send
    ON approvals((1)) WHERE status IN ('pending','sending');

-- Every action by every agent. Append-only.
CREATE TABLE IF NOT EXISTS audit_log (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    ts             TEXT NOT NULL,
    agent          TEXT NOT NULL,
    tool           TEXT NOT NULL,
    input_json     TEXT,
    output_summary TEXT,
    ok             INTEGER NOT NULL DEFAULT 1
);
CREATE TRIGGER IF NOT EXISTS audit_no_update BEFORE UPDATE ON audit_log
BEGIN SELECT RAISE(ABORT, 'audit_log is append-only'); END;
CREATE TRIGGER IF NOT EXISTS audit_no_delete BEFORE DELETE ON audit_log
BEGIN SELECT RAISE(ABORT, 'audit_log is append-only'); END;

-- Versions of the reply draft for a thread (agent draft, regenerations, your edits, restores).
-- Append-only. The Gmail draft itself is what gets approved; this is history + a fast display cache.
CREATE TABLE IF NOT EXISTS draft_versions (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    thread_id     TEXT NOT NULL,
    draft_id      TEXT NOT NULL,
    to_addr       TEXT NOT NULL DEFAULT '',
    cc            TEXT NOT NULL DEFAULT '',
    subject       TEXT NOT NULL DEFAULT '',
    body          TEXT NOT NULL,
    content_hash  TEXT NOT NULL,
    source        TEXT NOT NULL CHECK (source IN ('agent','regenerate','edit','restore','gmail')),
    instruction   TEXT,
    created_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_draft_versions_thread ON draft_versions(thread_id, id);
CREATE TRIGGER IF NOT EXISTS draft_versions_no_update BEFORE UPDATE ON draft_versions
BEGIN SELECT RAISE(ABORT, 'draft_versions is append-only'); END;
CREATE TRIGGER IF NOT EXISTS draft_versions_no_delete BEFORE DELETE ON draft_versions
BEGIN SELECT RAISE(ABORT, 'draft_versions is append-only'); END;

-- Addresses the owner has explicitly confirmed (by typing them on the approve screen). A composed
-- email may only go to addresses in this table or to addresses typed fresh for that approval.
CREATE TABLE IF NOT EXISTS confirmed_contacts (
    address         TEXT PRIMARY KEY,
    first_confirmed TEXT NOT NULL,
    last_confirmed  TEXT NOT NULL,
    times_confirmed INTEGER NOT NULL DEFAULT 1
);

-- Recipients the owner ENTERED THROUGH THE APP for a draft (Compose To/Cc, or an address typed into
-- To/Cc/Bcc in an editor). Written only by server-side code, never from an approval request and never
-- by an agent. The send-time guard in sender.py reads this to decide which recipients need typing.
CREATE TABLE IF NOT EXISTS entered_recipients (
    draft_id   TEXT PRIMARY KEY,
    thread_id  TEXT NOT NULL,
    to_json    TEXT NOT NULL DEFAULT '[]',
    cc_json    TEXT NOT NULL DEFAULT '[]',
    bcc_json   TEXT NOT NULL DEFAULT '[]',
    source     TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- Files the owner uploaded once and can attach to emails. The bytes live in the attachments/ folder
-- (gitignored) under their SHA-256; this table is the label + hash record. Written only by the UI's
-- upload route, never by an agent.
CREATE TABLE IF NOT EXISTS attachment_library (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    label       TEXT NOT NULL,
    filename    TEXT NOT NULL,
    mime        TEXT NOT NULL,
    size        INTEGER NOT NULL,
    sha256      TEXT NOT NULL UNIQUE,
    stored_name TEXT NOT NULL,
    created_at  TEXT NOT NULL
);

-- Display cache: the attachments the app last saw on each Gmail draft (names, sizes, hashes; never bytes).
CREATE TABLE IF NOT EXISTS draft_attachments (
    draft_id   TEXT PRIMARY KEY,
    items_json TEXT NOT NULL DEFAULT '[]',
    updated_at TEXT NOT NULL
);

-- ===== Job apply assistant =====================================================================
-- Listings parsed from job-alert emails. `status` is changed ONLY by the owner (a form), never by code.
CREATE TABLE IF NOT EXISTS job_listings (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    source        TEXT NOT NULL,
    source_job_id TEXT NOT NULL,
    title         TEXT NOT NULL,
    company       TEXT NOT NULL DEFAULT '',
    location      TEXT NOT NULL DEFAULT '',
    link          TEXT NOT NULL DEFAULT '',
    app_email     TEXT,
    posted_at     TEXT,
    deadline      TEXT,
    extra_json    TEXT NOT NULL DEFAULT '{}',
    status        TEXT NOT NULL DEFAULT 'new' CHECK (status IN ('new','reviewing','applied','interview','rejected','closed')),
    fit           TEXT,
    fit_reason    TEXT,
    fit_json      TEXT,
    resume_sha256 TEXT,
    experience_min_years INTEGER,
    experience_text      TEXT,
    deadline_has_time    INTEGER,
    dedupe_key           TEXT,
    merged_into          INTEGER,          -- set when this copy was merged into another listing (kept for history)
    snippet              TEXT,             -- a short excerpt of the listing text (untrusted)
    score_status         TEXT,             -- scored | unscored (invalid model output) | NULL (not scored yet)
    score_profile_sha    TEXT,             -- the profile the score was computed against: a changed profile = stale
    scored_at            TEXT,
    resume_tags_json     TEXT,
    description          TEXT,             -- job description YOU pasted (untrusted data; the app never fetches pages)
    description_at       TEXT,
    description_email    TEXT,             -- an application address found in the pasted description
    applied_at           TEXT,             -- first time you set the status to Applied
    alert_date           TEXT,             -- date of the alert email that first brought this listing (UTC ISO)
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL,
    UNIQUE (source, source_job_id)
);
CREATE INDEX IF NOT EXISTS ix_job_listings_status ON job_listings(status, deadline);

-- Every (source, job id) seen for a listing. The same job arriving from several alerts (or sites) is ONE listing:
-- matched on normalised company + title + location, with all its source alerts kept here and in job_listing_threads.
CREATE TABLE IF NOT EXISTS job_listing_sources (
    source        TEXT NOT NULL,
    source_job_id TEXT NOT NULL,
    listing_id    INTEGER NOT NULL REFERENCES job_listings(id),
    link          TEXT NOT NULL DEFAULT '',
    thread_id     TEXT NOT NULL DEFAULT '',
    created_at    TEXT NOT NULL,
    PRIMARY KEY (source, source_job_id)
);

-- Which emails relate to a listing: the alert it came from, invites, the application draft, replies.
CREATE TABLE IF NOT EXISTS job_listing_threads (
    listing_id INTEGER NOT NULL REFERENCES job_listings(id),
    thread_id  TEXT NOT NULL,
    role       TEXT NOT NULL CHECK (role IN ('alert','invite','application','reply','manual')),
    created_at TEXT NOT NULL,
    PRIMARY KEY (listing_id, thread_id, role)
);

-- Assessment / interview invites (Internshala). `suggested_status` is only a suggestion.
CREATE TABLE IF NOT EXISTS job_invites (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    source           TEXT NOT NULL,
    kind             TEXT NOT NULL CHECK (kind IN ('assessment','interview')),
    company          TEXT NOT NULL DEFAULT '',
    title            TEXT NOT NULL DEFAULT '',
    deadline         TEXT,
    deadline_text    TEXT NOT NULL DEFAULT '',
    deadline_has_time INTEGER,
    flags_json       TEXT NOT NULL DEFAULT '[]',
    link             TEXT NOT NULL DEFAULT '',
    suggested_status TEXT NOT NULL DEFAULT '',
    details          TEXT NOT NULL DEFAULT '',
    thread_id        TEXT NOT NULL,
    message_id       TEXT NOT NULL,
    listing_id       INTEGER REFERENCES job_listings(id),
    merged_into      INTEGER,                 -- the same company + kind arrived again: folded into this invite
    created_at       TEXT NOT NULL,
    UNIQUE (thread_id, message_id)
);

-- Every email behind an invite (the same company + kind can arrive many times: one invite, all emails linked).
CREATE TABLE IF NOT EXISTS job_invite_messages (
    invite_id  INTEGER NOT NULL REFERENCES job_invites(id),
    thread_id  TEXT NOT NULL,
    message_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (thread_id, message_id)
);

-- One row per alert/invite thread the importer has looked at (idempotence + "could not parse" notes).
CREATE TABLE IF NOT EXISTS job_imports (
    thread_id  TEXT PRIMARY KEY,
    kind       TEXT NOT NULL,
    listings   INTEGER NOT NULL DEFAULT 0,
    new_count  INTEGER NOT NULL DEFAULT 0,
    note       TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

-- Append-only history of everything that happens to a listing (import, status changes by the owner...).
CREATE TABLE IF NOT EXISTS job_events (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    listing_id INTEGER REFERENCES job_listings(id),
    kind       TEXT NOT NULL,
    old        TEXT,
    new        TEXT,
    note       TEXT NOT NULL DEFAULT '',
    at         TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS job_events_no_update BEFORE UPDATE ON job_events
BEGIN SELECT RAISE(ABORT, 'job_events is append-only'); END;
CREATE TRIGGER IF NOT EXISTS job_events_no_delete BEFORE DELETE ON job_events
BEGIN SELECT RAISE(ABORT, 'job_events is append-only'); END;

-- The apply package for a listing (resume to use, cover note, answers, LinkedIn note). Text for YOU to copy; nothing is
-- submitted anywhere. Regenerated only when you click.
CREATE TABLE IF NOT EXISTS job_packages (
    listing_id INTEGER PRIMARY KEY REFERENCES job_listings(id),
    data_json  TEXT NOT NULL,
    model      TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- Agent 2 (Outreach): people YOU added by hand for a listing (recruiters, hiring managers). Local database only; never
-- imported from anywhere. Name / title / company are untrusted text (escaped on every page, inert data for the writer).
CREATE TABLE IF NOT EXISTS outreach_contacts (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    listing_id     INTEGER REFERENCES job_listings(id),
    name           TEXT NOT NULL,
    title          TEXT NOT NULL DEFAULT '',
    company        TEXT NOT NULL DEFAULT '',
    email          TEXT,
    linkedin_url   TEXT,
    do_not_contact INTEGER NOT NULL DEFAULT 0,
    source         TEXT NOT NULL DEFAULT 'manual' CHECK (source = 'manual'),
    created_at     TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_outreach_contact_email ON outreach_contacts(email) WHERE email IS NOT NULL;

-- One row per channel of a written message. sent_at is set ONLY when it was really sent: an approval that ended in
-- 'sent', or your "I sent it" for a LinkedIn note. Dry runs, failures, cancels and discarded drafts never set it.
CREATE TABLE IF NOT EXISTS outreach_messages (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    contact_id    INTEGER NOT NULL REFERENCES outreach_contacts(id),
    listing_id    INTEGER REFERENCES job_listings(id),
    channel       TEXT NOT NULL CHECK (channel IN ('email','linkedin')),
    kind          TEXT NOT NULL DEFAULT 'first' CHECK (kind IN ('first','follow_up')),
    subject       TEXT NOT NULL DEFAULT '',
    body          TEXT NOT NULL,
    status        TEXT NOT NULL DEFAULT 'draft'
                  CHECK (status IN ('draft','queued','sent_by_me','replied','no_reply','discarded')),
    status_note   TEXT NOT NULL DEFAULT '',
    thread_id     TEXT,                    -- the Gmail draft's thread once you clicked "Create email draft"
    sent_at       TEXT,
    follow_up_due TEXT,
    created_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_outreach_messages_contact ON outreach_messages(contact_id, status);

-- Append-only history of outreach (contact added, written, drafted, sent, reply suggested...).
CREATE TABLE IF NOT EXISTS outreach_events (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    contact_id INTEGER REFERENCES outreach_contacts(id),
    message_id INTEGER REFERENCES outreach_messages(id),
    kind       TEXT NOT NULL,
    note       TEXT NOT NULL DEFAULT '',
    at         TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS outreach_events_no_update BEFORE UPDATE ON outreach_events
BEGIN SELECT RAISE(ABORT, 'outreach_events is append-only'); END;
CREATE TRIGGER IF NOT EXISTS outreach_events_no_delete BEFORE DELETE ON outreach_events
BEGIN SELECT RAISE(ABORT, 'outreach_events is append-only'); END;
