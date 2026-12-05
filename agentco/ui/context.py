"""Shared UI plumbing: per-request DB access, serialized Gmail access, rendering, safe redirects."""
from __future__ import annotations

import re
import secrets
import threading
import time
from contextlib import contextmanager
from urllib.parse import urlencode

from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates
from starlette.requests import Request

from agentco.memory.store import Memory

# Notices are looked up by code, so no request text is ever reflected into a page.
NOTICES = {
    "saved": "Draft saved to Gmail.",
    "save_failed": "Could not save the draft to Gmail.",
    "save_locked": "This draft has a send pending. Undo it before editing.",
    "approved": "Approved. Sending in a moment unless you Undo.",
    "pending_exists": "Another send is already pending. Only one at a time.",
    "draft_changed": "The Gmail draft changed since this page loaded. Review it and approve again.",
    "no_recipient": "The draft has no recipient.",
    "wrong_thread": "That draft does not belong to this thread.",
    "rejected": "Draft rejected. Nothing will be sent.",
    "undone": "Send cancelled.",
    "task_done": "Marked done.",
    "task_snoozed": "Snoozed.",
    "task_dismissed": "Marked not relevant.",
    "task_reopened": "Reopened.",
    "group_done": "All marked done.",
    "bad_snooze": "Choose a snooze time in the future (within a year).",
    "corrected": "Correction saved; it was added to your private eval file.",
    "correct_noop": "That is already the category.",
    "eval_failed": "Could not save the correction (the email text could not be loaded).",
    "bad_request": "That request was not valid.",
    "task_undone": "Undone.",
    "sending_on": "Sending is ON. Approved emails will really be sent when their countdown ends.",
    "sending_disabled": "Sending is now OFF until the server restarts. Any pending sends were cancelled.",
    "need_confirm": "Type each listed address exactly to confirm it, then approve again.",
    "placeholders_remain": "Replace every [PLACEHOLDER] in the draft with your own text before approving.",
    "draft_stale": "The draft changed in Gmail since this page loaded. Reload to see the latest, then edit again.",
    "compose_discarded": "Draft discarded. It was deleted from your Gmail drafts.",
    "regenerating": "Regenerating the draft with your instruction.",
    "restored": "Restored that version into the Gmail draft.",
    "auto_saved": "Auto-check setting saved.",
    "bad_minutes": "Choose one of the listed intervals.",
    "version_missing": "That version does not exist for this thread.",
    "too_many_recipients": "Too many recipients for one send. Remove some, save the draft, and review again.",
    "attached": "File attached to the draft.",
    "attach_removed": "File removed from the draft.",
    "attach_already": "That file is already attached.",
    "attach_failed": "Could not change the attachments (the file is missing, changed, or too large for one email).",
    "attach_uploaded": "File added to your library.",
    "attach_deleted": "File removed from your library.",
    "job_status": "Status updated.",
    "job_description_saved": "Job description saved (as untrusted text) and this listing was scored again with it.",
    "job_no_email": "This listing has no application email address.",
    "job_need_package": "Generate the apply package first: its cover note becomes the email body.",
    "job_apply_draft": "Application email drafted. Review it, then Review & approve: you will type the address to confirm it. Nothing is sent before that.",
    "job_applied": "Marked Applied. A follow-up is suggested after a week without a reply.",
    "job_rescored": "Scored again with your current profile. The score is a suggestion; the status is unchanged.",
    "job_status_same": "That is already the status.",
    "job_linked": "Email linked to this listing.",
    "job_link_bad": "That does not look like a thread id.",
    "outreach_draft": "Outreach email drafted. Review it, then Review & approve: you will type the address to confirm it. Nothing is sent before that.",
    "undo_expired": "Too late to undo that (or it was already undone).",
}

FLASH_TTL = 10.0   # seconds a confirmation (and its Undo) stays available; CSS fades it at ~5s

_NEXT_OK = re.compile(r"^/[A-Za-z0-9_\-./?=&%]*$")


def safe_next(value: str | None, default: str = "/") -> str:
    """Only same-site relative paths: no scheme, no '//host', no backslashes."""
    if value and _NEXT_OK.match(value) and not value.startswith("//"):
        return value
    return default


def redirect(next_url: str, notice: str | None = None) -> RedirectResponse:
    url = safe_next(next_url)
    if notice:
        url += ("&" if "?" in url else "?") + urlencode({"n": notice})
    return RedirectResponse(url, status_code=303)


class LockedGmail:
    """Serializes every call: googleapiclient/httplib2 objects are not thread-safe, and both
    request threads and background draft jobs use the same client."""

    def __init__(self, factory):
        self._factory, self._client, self._lock = factory, None, threading.RLock()

    def _get(self):
        if self._client is None:
            self._client = self._factory()
        return self._client

    def run_locked(self, fn):
        """Run fn(client) while holding the lock (used by the sender for the actual Gmail send)."""
        with self._lock:
            return fn(self._get())

    def __getattr__(self, name):
        def call(*a, **kw):
            with self._lock:
                return getattr(self._get(), name)(*a, **kw)
        return call


def redirect_flash(next_url: str, token: str) -> RedirectResponse:
    url = safe_next(next_url)
    return RedirectResponse(url + ("&" if "?" in url else "?") + urlencode({"f": token}), status_code=303)


class Ctx:
    def __init__(self, *, security, db_path, gmail, templates: Jinja2Templates, send_delay: float,
                 drafter, eval_csv, sender, pending, switch, checker=None, regenerator=None,
                 check_limit: int = 15, composer=None, compose_rewriter=None):
        self.security, self.db_path, self.gmail, self.templates = security, db_path, gmail, templates
        self.send_delay, self.drafter, self.eval_csv = send_delay, drafter, eval_csv
        self.sender, self.pending, self.switch = sender, pending, switch
        self.jobs: dict[str, dict] = {}
        self.jobs_lock = threading.Lock()
        self.flashes: dict[str, dict] = {}
        self.flash_lock = threading.Lock()
        self.checker, self.regenerator, self.check_limit = checker, regenerator, check_limit
        self.composer, self.compose_rewriter = composer, compose_rewriter
        self.check_lock = threading.Lock()
        self.check = {"status": "idle", "manual": False, "finished": None, "result": None, "error": None,
                      "refresh": False, "progress": ""}
        self.check_timeout = 300.0
        self.draft_sync: dict[str, float] = {}      # thread id -> monotonic time of last Gmail draft read

    # ---- settings kept in the database (facts owned by 'user') ----------------------------------
    AUTO_KEY = "ui:setting:auto_check_minutes"

    def auto_minutes(self) -> int:
        from agentco import config
        with self.store() as s:
            f = s.get_fact(self.AUTO_KEY)
        try:
            return int(f["value"]) if f else config.AUTO_CHECK_MINUTES
        except ValueError:
            return 0

    def reply_count(self) -> int:
        from agentco.ui.replies import reply_items
        with self.store() as s:
            return len(reply_items(s))

    SENT_SEEN_KEY = "ui:sent_seen_id"

    def sent_banner(self) -> dict | None:
        """The next full page after a send completes shows 'Sent to ...' once (then it is marked seen)."""
        import json as _json
        with self.store() as s:
            top = s.conn.execute("SELECT COALESCE(MAX(id), 0) FROM approvals WHERE status='sent'").fetchone()[0]
            f = s.get_fact(self.SENT_SEEN_KEY)
            if f is None:                          # first use: older sends are history, not news
                s.set_fact("user", self.SENT_SEEN_KEY, str(top), source="ui-setting")
                return None
            seen = int(f["value"])
            if top <= seen:
                return None
            rows = s.conn.execute("SELECT id, payload_json FROM approvals WHERE status='sent' AND id > ? ORDER BY id",
                                  (seen,)).fetchall()
            s.set_fact("user", self.SENT_SEEN_KEY, str(top), source="ui-setting")
        last = _json.loads(rows[-1]["payload_json"] or "{}")
        return {"to": last.get("to", ""), "subject": last.get("subject", ""), "more": len(rows) - 1}

    def check_view(self) -> dict:
        with self.check_lock:
            return dict(self.check)

    # ---- flash confirmations with Undo (server-side; no scripts, nothing user-supplied in the URL) --
    def new_flash(self, kind: str, message: str, detail: str, snapshots: list[dict], ghosts: list[str]) -> str:
        token = secrets.token_urlsafe(9)
        now = time.monotonic()
        with self.flash_lock:
            self.flashes = {k: v for k, v in self.flashes.items() if now - v["at"] < 60}
            self.flashes[token] = {"kind": kind, "message": message, "detail": detail,
                                   "snapshots": snapshots, "ghosts": ghosts, "at": now, "token": token}
        return token

    def get_flash(self, token: str | None) -> dict | None:
        if not token:
            return None
        with self.flash_lock:
            f = self.flashes.get(token)
        return f if f and time.monotonic() - f["at"] <= FLASH_TTL else None

    def take_flash(self, token: str) -> dict | None:
        """Single use: returns the flash once, only while it is still within its window."""
        with self.flash_lock:
            f = self.flashes.pop(token, None)
        return f if f and time.monotonic() - f["at"] <= FLASH_TTL else None

    @contextmanager
    def store(self):
        m = Memory(self.db_path)  # per-request connection: safe across the threadpool
        try:
            yield m
        finally:
            m.close()

    def render(self, request: Request, name: str, **context):
        keep = [(k, v) for k, v in request.query_params.multi_items() if k not in ("f", "n")]
        here = request.url.path + ("?" + urlencode(keep) if keep else "")
        header = {}
        if not name.startswith("_"):   # full pages carry the header: reply badge + Check mail status
            header = {"reply_count": self.reply_count(), "check": self.check_view(),
                      "auto_minutes": self.auto_minutes(), "sent_banner": self.sent_banner()}
        base = {**header, "csrf": self.security.csrf_token(), "notice": NOTICES.get(request.query_params.get("n", "")),
                "path": request.url.path, "flash_next": here, "sending_on": self.switch.enabled(),
                "send": self.send_view(),
                "flash": self.get_flash(request.query_params.get("f"))}
        return self.templates.TemplateResponse(request, name, {**base, **context})

    def send_view(self) -> dict:
        st = self.switch.status()
        r = st["remaining"]
        st["left_text"] = "" if r is None else (f"{-(-r // 60)} min left" if r >= 60 else f"{r}s left")
        return st

    @staticmethod
    def is_htmx(request: Request) -> bool:
        return request.headers.get("hx-request") == "true"
