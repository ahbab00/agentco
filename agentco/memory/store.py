"""Memory API. All writes go through here; ownership is enforced in code."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from importlib import resources
from pathlib import Path
from typing import Any


class OwnershipError(PermissionError):
    """An agent tried to modify a record owned by another agent."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Memory:
    def __init__(self, path: str | Path):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.path)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        self._pre_migrate()
        schema = resources.files("agentco.memory").joinpath("schema.sql").read_text("utf-8")
        self.conn.executescript(schema)
        self._post_migrate()

    # ---- migrations ------------------------------------------------------
    def _pre_migrate(self) -> None:
        """Old approvals table (Phase 1) had different states/columns: move it aside."""
        row = self.conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='approvals'").fetchone()
        if row and "'dryrun'" not in row["sql"]:
            self.conn.execute("DROP INDEX IF EXISTS ux_one_inflight_send")
            self.conn.execute("ALTER TABLE approvals RENAME TO approvals_legacy")
            self.conn.commit()

    def _post_migrate(self) -> None:
        legacy = self.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='approvals_legacy'").fetchone()
        if legacy:
            status_map = {"pending": "cancelled", "approved": "cancelled",
                          "rejected": "rejected", "executed": "sent"}
            for r in self.conn.execute("SELECT * FROM approvals_legacy").fetchall():
                self.conn.execute(
                    "INSERT INTO approvals(agent,action,payload_json,status,created_at,resolved_at)"
                    " VALUES (?,?,?,?,?,?)",
                    (r["agent"], r["action"], r["payload_json"], status_map.get(r["status"], "cancelled"),
                     r["created_at"], r["resolved_at"]))
            self.conn.execute("DROP TABLE approvals_legacy")
        cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(tasks)")}
        for col in ("snooze_until", "closed_reason", "closed_at"):
            if col not in cols:
                self.conn.execute(f"ALTER TABLE tasks ADD COLUMN {col} TEXT")
        jl = {r["name"] for r in self.conn.execute("PRAGMA table_info(job_listings)")}
        if jl:                                        # databases created before these columns existed
            for col, typ in (("experience_min_years", "INTEGER"), ("experience_text", "TEXT"),
                             ("deadline_has_time", "INTEGER"), ("dedupe_key", "TEXT"), ("merged_into", "INTEGER"),
                             ("snippet", "TEXT"), ("score_status", "TEXT"), ("score_profile_sha", "TEXT"),
                             ("scored_at", "TEXT"), ("resume_tags_json", "TEXT"), ("description", "TEXT"),
                             ("description_at", "TEXT"), ("description_email", "TEXT"), ("applied_at", "TEXT"),
                             ("alert_date", "TEXT")):
                if col not in jl:
                    self.conn.execute(f"ALTER TABLE job_listings ADD COLUMN {col} {typ}")
            self.conn.execute("CREATE INDEX IF NOT EXISTS ix_job_listings_dedupe ON job_listings(dedupe_key)")
        ji = {r["name"] for r in self.conn.execute("PRAGMA table_info(job_invites)")}
        if ji:
            for col, typ in (("deadline_has_time", "INTEGER"), ("flags_json", "TEXT NOT NULL DEFAULT '[]'"),
                             ("merged_into", "INTEGER")):
                if col not in ji:
                    self.conn.execute(f"ALTER TABLE job_invites ADD COLUMN {col} {typ}")
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    # ---- tasks -----------------------------------------------------------
    def create_task(self, agent: str, title: str, *, kind: str = "routine",
                    ref: str | None = None, payload: dict | None = None) -> int | None:
        """Create a task. If `ref` already exists for this agent, returns None (idempotent)."""
        now = _now()
        try:
            cur = self.conn.execute(
                "INSERT INTO tasks(owner_agent, ref, title, kind, payload_json, created_at, updated_at)"
                " VALUES (?,?,?,?,?,?,?)",
                (agent, ref, title, kind, json.dumps(payload or {}), now, now),
            )
        except sqlite3.IntegrityError as e:
            if "UNIQUE" in str(e):
                return None
            raise
        self.conn.commit()
        return cur.lastrowid

    def update_task_status(self, agent: str, task_id: int, status: str) -> None:
        row = self.conn.execute("SELECT owner_agent FROM tasks WHERE id=?", (task_id,)).fetchone()
        if row is None:
            raise KeyError(f"task {task_id} not found")
        if row["owner_agent"] != agent:
            raise OwnershipError(f"task {task_id} is owned by {row['owner_agent']}, not {agent}")
        self.conn.execute("UPDATE tasks SET status=?, updated_at=? WHERE id=?", (status, _now(), task_id))
        self.conn.commit()

    # ---- user-driven task actions (the human is not an agent: no ownership check) ----
    def get_task(self, task_id: int) -> dict | None:
        row = self.conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        return dict(row) if row else None

    def close_task(self, task_id: int, reason: str = "done") -> bool:
        if reason not in ("done", "not_relevant", "recategorized", "not_needed"):
            raise ValueError(reason)
        now = _now()
        cur = self.conn.execute(
            "UPDATE tasks SET status='done', closed_reason=?, closed_at=?, snooze_until=NULL, updated_at=?"
            " WHERE id=? AND status!='done'", (reason, now, now, task_id))
        self.conn.commit()
        return cur.rowcount == 1

    def snooze_task(self, task_id: int, until_utc_iso: str) -> bool:
        cur = self.conn.execute(
            "UPDATE tasks SET snooze_until=?, updated_at=? WHERE id=? AND status!='done'",
            (until_utc_iso, _now(), task_id))
        self.conn.commit()
        return cur.rowcount == 1

    def restore_task(self, snap: dict) -> bool:
        """Put a task back exactly as it was in `snap` (a get_task() dict taken before an action)."""
        cur = self.conn.execute(
            "UPDATE tasks SET status=?, closed_reason=?, closed_at=?, snooze_until=?, updated_at=? WHERE id=?",
            (snap["status"], snap.get("closed_reason"), snap.get("closed_at"), snap.get("snooze_until"),
             _now(), snap["id"]))
        self.conn.commit()
        return cur.rowcount == 1

    def reopen_task(self, task_id: int) -> bool:
        cur = self.conn.execute(
            "UPDATE tasks SET status='open', closed_reason=NULL, closed_at=NULL, snooze_until=NULL,"
            " updated_at=? WHERE id=?", (_now(), task_id))
        self.conn.commit()
        return cur.rowcount == 1

    def list_tasks(self, *, owner: str | None = None, status: str | None = None) -> list[dict]:
        q, args = "SELECT * FROM tasks WHERE 1=1", []
        if owner:
            q += " AND owner_agent=?"; args.append(owner)
        if status:
            q += " AND status=?"; args.append(status)
        return [dict(r) for r in self.conn.execute(q + " ORDER BY id", args)]

    # ---- facts -----------------------------------------------------------
    def set_fact(self, agent: str, key: str, value: Any, *, source: str | None = None,
                 confidence: float | None = None) -> None:
        text = value if isinstance(value, str) else json.dumps(value)
        now = _now()
        row = self.conn.execute("SELECT owner_agent FROM facts WHERE key=?", (key,)).fetchone()
        if row is None:
            self.conn.execute(
                "INSERT INTO facts(owner_agent,key,value,source,confidence,created_at,updated_at)"
                " VALUES (?,?,?,?,?,?,?)", (agent, key, text, source, confidence, now, now))
        elif row["owner_agent"] != agent:
            raise OwnershipError(f"fact {key!r} is owned by {row['owner_agent']}, not {agent}")
        else:
            self.conn.execute(
                "UPDATE facts SET value=?, source=?, confidence=?, updated_at=? WHERE key=?",
                (text, source, confidence, now, key))
        self.conn.commit()

    def delete_fact(self, key: str) -> bool:
        """Remove a fact. Used only by user actions (e.g. discarding a draft); audited by the caller."""
        cur = self.conn.execute("DELETE FROM facts WHERE key=?", (key,))
        self.conn.commit()
        return cur.rowcount == 1

    def get_fact(self, key: str) -> dict | None:
        row = self.conn.execute("SELECT * FROM facts WHERE key=?", (key,)).fetchone()
        return dict(row) if row else None

    def list_facts(self, prefix: str = "") -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM facts WHERE key LIKE ? ORDER BY id", (prefix + "%",))
        return [dict(r) for r in rows]

    # ---- decisions (append-only; used from Phase 3) ----------------------
    def add_decision(self, *, topic: str, options: list, scores: dict, winner: str, reason: str,
                     decided_by: str = "judge", overrides_id: int | None = None) -> int:
        cur = self.conn.execute(
            "INSERT INTO decisions(topic,options_json,scores_json,winner,reason,decided_by,overrides_id,created_at)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (topic, json.dumps(options), json.dumps(scores), winner, reason, decided_by,
             overrides_id, _now()))
        self.conn.commit()
        return cur.lastrowid

    def list_decisions(self) -> list[dict]:
        return [dict(r) for r in self.conn.execute("SELECT * FROM decisions ORDER BY id")]

    # ---- audit log -------------------------------------------------------
    def audit(self, agent: str, tool: str, tool_input: Any = None, output: str = "",
              ok: bool = True) -> None:
        self.conn.execute(
            "INSERT INTO audit_log(ts,agent,tool,input_json,output_summary,ok) VALUES (?,?,?,?,?,?)",
            (_now(), agent, tool, json.dumps(tool_input, default=str)[:2000],
             (output or "")[:500], 1 if ok else 0))
        self.conn.commit()

    def list_audit(self, limit: int = 50) -> list[dict]:
        return [dict(r) for r in self.conn.execute(
            "SELECT * FROM audit_log ORDER BY id DESC LIMIT ?", (limit,))]
