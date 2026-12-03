"""The ONLY module allowed to send mail.

Agents (agentco.agents.*, agentco.memory.*, agentco.eval) must never import this module;
tests/test_sender_isolation.py enforces that with an import-graph scan, and that `.send(` appears
only here.

Rules this module enforces for every send:
  * sending is OFF unless the live switch is on (UI "Turn sending ON" and not expired, or AGENTCO_ENABLE_SEND=1; never
    when AGENTCO_ENABLE_SEND=0 or after "Disable sending now"), checked AGAIN when the countdown ends and right before
    drafts.send, so switching OFF during the countdown (or an expiry) cancels the send;
  * it sends an EXISTING Gmail draft by id (drafts.send {"id": ...}); it never builds a message;
  * the approved content hash must equal the draft's hash at the moment of sending;
  * recipients must be thread participants (or you) unless you typed them to confirm;
  * recipient-count and rate limits;
  * exactly one attempt: nothing is ever retried, and an ambiguous outcome is FAILED
    ("outcome unknown, check the Sent folder").
"""
from __future__ import annotations

import json
import logging
import os
import threading
import weakref
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from agentco import approvals, config, contacts, net, recipients
from agentco.drafts import (DraftSnapshot, attachment_problems, review_recipients, thread_participants)
from agentco.memory.store import Memory
from agentco.sendcontrol import SendSwitch      # noqa: F401  (re-exported: the switch lives in agentco/sendcontrol.py)

log = logging.getLogger("agentco.sender")

OUTCOME_UNKNOWN = "outcome unknown, check the Sent folder"


@dataclass(frozen=True)
class Limits:
    max_recipients: int = config.MAX_RECIPIENTS
    per_hour: int = config.MAX_SENDS_PER_HOUR
    per_day: int = config.MAX_SENDS_PER_DAY


class Sender:
    """Executes an approved send. `gmail` needs: get_draft, get_thread, my_address, run_locked."""

    def __init__(self, db_path, gmail=None, switch: SendSwitch | None = None, limits: Limits | None = None):
        self.db_path, self.gmail = db_path, gmail
        self.switch = switch or SendSwitch()
        self.limits = limits or Limits()

    # ---- entry point -----------------------------------------------------------------------
    def execute(self, approval_id: int) -> str | None:
        """Returns the outcome ('sent', 'dryrun', 'blocked', 'failed') or None if this call did not
        win the claim (cancelled, not due, already executed). Safe to call any number of times."""
        store = Memory(self.db_path)
        try:
            if not approvals.claim_for_send(store, approval_id):   # PENDING -> SENDING, atomically
                return None
            a = approvals.get(store, approval_id)
            return self._run(store, a)
        except Exception as e:  # never leave a row stuck in 'sending' after a handled error
            log.exception("send failed unexpectedly")
            try:
                approvals.finish(store, approval_id, "failed", error=f"{OUTCOME_UNKNOWN} ({type(e).__name__})")
            except Exception:
                pass
            return "failed"
        finally:
            store.close()

    # ---- the pipeline ------------------------------------------------------------------------
    def _run(self, store: Memory, a: dict) -> str:
        aid = a["id"]
        meta = json.loads(a.get("payload_json") or "{}")
        # 1. sending must be switched on RIGHT NOW (this is the live check at the end of the countdown)
        if not self.switch.enabled() and meta.get("live") is True:
            reason = "sending was switched off before the countdown ended; nothing was sent"
            store.audit("sender", "cancelled", {"approval_id": aid, "thread_id": a["thread_id"]}, reason)
            approvals.finish(store, aid, "cancelled", error=reason)
            return "cancelled"
        if self.switch.enabled() and meta.get("live") is False:
            # approved as a DRY RUN while sending was OFF: turning sending on later never upgrades that approval
            reason = "approved while sending was OFF (dry run); not sent. Approve again to send for real"
            store.audit("sender", "would_send", {"approval_id": aid, "draft_id": a["draft_id"],
                                                 "thread_id": a["thread_id"]}, "dry run: approved while sending was OFF")
            approvals.finish(store, aid, "dryrun", error=reason)
            return "dryrun"
        if not self.switch.enabled():
            log.warning("WOULD SEND draft %s on thread %s (approval %s, hash %s...)  [dry run: sending is off]",
                        a["draft_id"], a["thread_id"], aid, a["content_hash"][:12])
            store.audit("sender", "would_send", {"approval_id": aid, "draft_id": a["draft_id"],
                                                 "thread_id": a["thread_id"]}, "dry run: nothing sent")
            approvals.finish(store, aid, "dryrun", error="sending is off (dry run)")
            return "dryrun"

        # 2-5. checks, in order. Anything that fails, or cannot be verified, blocks the send.
        try:
            reason = self._preflight(store, a)
        except Exception as e:
            reason = f"could not verify the draft before sending ({net.describe(e)[:140]}); nothing was sent"
        if reason:
            log.warning("BLOCKED approval %s: %s", aid, reason)
            store.audit("sender", "blocked", {"approval_id": aid, "thread_id": a["thread_id"]}, reason, ok=False)
            approvals.finish(store, aid, "blocked", error=reason)
            return "blocked"
        return self._send(store, a)

    def _preflight(self, store: Memory, a: dict) -> str | None:
        # 2. re-fetch the draft NOW and require the approved hash
        snap = DraftSnapshot.from_gmail(self.gmail.get_draft(a["draft_id"]))
        if snap.thread_id != a["thread_id"]:
            return "the draft is no longer in the approved thread"
        # 2b. the attachments must be exactly the files that were approved (names + SHA-256 of the bytes)
        approved_atts = {(x["filename"], x["sha256"]) for x in
                         (json.loads(a.get("payload_json") or "{}").get("attachments") or [])}
        now_atts = {(x.filename, x.sha256) for x in snap.attachments}
        if now_atts != approved_atts:
            added, gone = sorted(now_atts - approved_atts), sorted(approved_atts - now_atts)
            return ("attachments changed after you approved: "
                    + ("; ".join([f"added/changed {n}" for n, _ in added] + [f"missing/changed {n}" for n, _ in gone])
                       or "the file list differs"))
        problems = attachment_problems(snap.attachments)
        if problems:
            return "attachment not allowed: " + "; ".join(problems)
        if snap.content_hash != a["content_hash"]:
            return ("hash mismatch: the draft changed after you approved it "
                    f"(approved {a['content_hash'][:12]}..., now {snap.content_hash[:12]}...)")

        # 3. recipient guard: thread participants or you, unless typed-to-confirm
        confirmed = {c.strip().lower() for c in json.loads(a.get("confirmed_json") or "[]")}
        if a.get("action") == "send_compose":
            # A composed email has no conversation to vouch for its recipients (and its own draft
            # lists them in To), so only addresses in confirmed_contacts or typed fresh are trusted.
            participants = contacts.known_addresses(store)
        else:
            participants = thread_participants(self.gmail.get_thread(a["thread_id"]))
        # The app-entered list comes from the DATABASE (written only by the app's own save/compose
        # routes), never from the approval request, so a hand-posted approval cannot vouch for an address.
        entered = recipients.get(store, a["draft_id"])
        review = review_recipients(snap, participants, self.gmail.my_address(), self.limits.max_recipients,
                                   entered=entered, strict=config.REQUIRE_TYPED_CONFIRM)
        for addr in review["new"]:
            if addr not in confirmed:
                if review["entered_known"]:
                    return f"{addr} was not entered in the app and was not confirmed"
                return f"{addr} is not a participant in this thread and was not confirmed"

        # 4. recipient count; no-reply style recipients need an explicit confirm
        if review["count"] == 0:
            return "the draft has no recipients"
        if review["too_many"]:
            return f"{review['count']} recipients exceeds the limit of {self.limits.max_recipients}"
        for addr in review["noreply"]:
            if addr not in confirmed:
                return f"{addr} looks like a no-reply address and was not explicitly confirmed"

        # 5. rate limits (failed sends count too: they may have gone out)
        now = datetime.now(timezone.utc)
        counted = ("sent", "failed")
        hour = approvals.count_recent(store, counted, now - timedelta(hours=1))
        if hour >= self.limits.per_hour:
            return f"rate limit: {hour} sends in the last hour (max {self.limits.per_hour})"
        day = approvals.count_recent(store, counted, now - timedelta(days=1))
        if day >= self.limits.per_day:
            return f"rate limit: {day} sends in the last 24 hours (max {self.limits.per_day})"
        # 6. only one pending/sending approval: enforced by the database's unique index
        return None

    def _send(self, store: Memory, a: dict) -> str:
        aid, draft_id = a["id"], a["draft_id"]
        if not self.switch.enabled():       # the preflight talks to Gmail for a while: look again right before sending
            reason = "sending was switched off before it was sent; nothing was sent"
            store.audit("sender", "cancelled", {"approval_id": aid, "thread_id": a["thread_id"]}, reason)
            approvals.finish(store, aid, "cancelled", error=reason)
            return "cancelled"
        # Exactly ONE attempt, on an existing draft, by id. Nothing here builds a message.
        try:
            resp = self.gmail.run_locked(
                lambda c: c.svc.users().drafts().send(userId="me", body={"id": draft_id}).execute())
        except Exception as e:
            reason = f"{OUTCOME_UNKNOWN} ({net.describe(e)[:160]}); not retried"
            log.error("send errored for approval %s: %s", aid, reason)
            store.audit("sender", "send_failed", {"approval_id": aid, "draft_id": draft_id}, reason, ok=False)
            approvals.finish(store, aid, "failed", error=reason)
            return "failed"
        msg_id = (resp or {}).get("id")
        if not msg_id:
            reason = f"Gmail returned no message id; {OUTCOME_UNKNOWN}; not retried"
            store.audit("sender", "send_failed", {"approval_id": aid, "draft_id": draft_id}, reason, ok=False)
            approvals.finish(store, aid, "failed", error=reason)
            return "failed"

        approvals.finish(store, aid, "sent", sent_message_id=msg_id)
        meta = json.loads(a.get("payload_json") or "{}")
        store.audit("sender", "sent", {"approval_id": aid, "thread_id": a["thread_id"], "draft_id": draft_id,
                                       "to": meta.get("to"), "cc": meta.get("cc"), "bcc": meta.get("bcc"),
                                       "subject": meta.get("subject")}, f"sent message {msg_id}")
        self._close_task(store, a)
        self._confirm_in_sent(store, aid, msg_id)
        return "sent"

    def _close_task(self, store: Memory, a: dict) -> None:
        try:
            ref = f"email:thread:{a['thread_id']}"
            for t in store.list_tasks(owner="email"):
                if t["ref"] == ref and t["status"] != "done":
                    store.close_task(t["id"], "done")
                    store.audit("sender", "task.done", {"task_id": t["id"]}, "marked done after send")
        except Exception:
            log.exception("could not mark the task done (the email was sent)")

    def _confirm_in_sent(self, store: Memory, aid: int, msg_id: str) -> None:
        """After sending, look the message up and check it carries the SENT label."""
        try:
            m = self.gmail.run_locked(
                lambda c: c.svc.users().messages().get(userId="me", id=msg_id, format="minimal").execute())
            in_sent = "SENT" in (m.get("labelIds") or [])
        except Exception as e:
            in_sent, note = False, f"could not confirm in Sent: {type(e).__name__}"
        else:
            note = "confirmed in Sent folder" if in_sent else "message found but not labelled SENT"
        approvals.update_payload(store, aid, {"in_sent_folder": in_sent, "sent_check": note})
        store.audit("sender", "sent_check", {"approval_id": aid, "message_id": msg_id}, note, ok=in_sent)


class ThreadScheduler:
    """The real scheduler: a daemon threading.Timer per countdown (dies with the process, so a restart can never
    execute it). Tests inject a manual scheduler instead, so no test depends on real time passing."""

    def schedule(self, delay: float, fn, *args):
        t = threading.Timer(delay, fn, args=args)
        t.daemon = True
        t.start()
        return t                                     # anything with .cancel()


# Every PendingSends created in this process (weakly held). The test suite uses it to stop countdowns a test
# left running, so one test's timer can never fire during another test.
LIVE_PENDING: "weakref.WeakSet[PendingSends]" = weakref.WeakSet()


class PendingSends:
    """Server-side countdown. The timer only *asks* the sender to execute; the database decides
    whether that is still allowed (status must still be 'pending' and due)."""

    def __init__(self, sender: Sender, scheduler=None):
        self.sender = sender
        self.scheduler = scheduler or ThreadScheduler()
        self._timers: dict = {}
        self._lock = threading.Lock()
        LIVE_PENDING.add(self)

    def start(self, approval_id: int, delay_seconds: float) -> None:
        handle = self.scheduler.schedule(max(0.0, delay_seconds) + 0.05, self._fire, approval_id)
        with self._lock:
            old = self._timers.get(approval_id)
            self._timers[approval_id] = handle
        if old is not None and old is not handle:   # a second start for the same approval replaces the first
            old.cancel()

    def _fire(self, approval_id: int) -> str | None:
        with self._lock:
            self._timers.pop(approval_id, None)
        return self.sender.execute(approval_id)        # the outcome, or None if the database refused it

    def cancel(self, approval_id: int) -> None:
        with self._lock:
            t = self._timers.pop(approval_id, None)
        if t:
            t.cancel()

    def cancel_all(self) -> int:
        with self._lock:
            timers, self._timers = list(self._timers.values()), {}
        for t in timers:
            t.cancel()
        return len(timers)

    def active(self) -> int:
        with self._lock:
            return len(self._timers)
