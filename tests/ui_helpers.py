import base64
from email import message_from_bytes, policy

from fastapi.testclient import TestClient

from agentco.agents.email.triage_model import normalize_triage, task_title
from agentco.memory import Memory
from agentco.ui.app import create_app
from agentco.ui.security import Security

BASE = "http://127.0.0.1:8000"
INJECT = '<script>alert(1)</script><img src=x onerror=alert(2)><b>bold</b>"><svg onload=alert(3)>'


def att_dict(filename, data, mime="application/pdf"):
    import hashlib
    return {"filename": filename, "mime": mime, "size": len(data), "sha256": hashlib.sha256(data).hexdigest(),
            "data": data}


def make_draft(draft_id, thread_id, to="bob@x.com", cc="", bcc="", subject="Re: Hello", body="Draft body",
               in_reply_to="<orig@mail>", references="<root@mail> <orig@mail>", attachments=None):
    d = {"id": draft_id, "thread_id": thread_id, "message_id": "m-" + draft_id, "to": to, "cc": cc,
         "bcc": bcc, "subject": subject, "in_reply_to": in_reply_to, "references": references,
         "body": body}
    if attachments is not None:
        d["attachments"] = attachments
    return d


class _Exec:
    def __init__(self, fn):
        self.fn = fn

    def execute(self):
        return self.fn()


class _Drafts:
    def __init__(self, g):
        self.g = g

    def send(self, userId, body):
        def run():
            self.g.api_calls.append(("drafts.send", dict(body)))
            if getattr(self.g, "send_delay", 0):
                import time as _t
                _t.sleep(self.g.send_delay)                       # a slow Gmail: the 'sending' window is visible
            if self.g.send_error:
                raise self.g.send_error
            self.g.send_count += 1
            self.g.drafts.pop(body["id"], None)               # Gmail consumes the draft when it sends it
            return {"id": f"sent-{self.g.send_count}", "labelIds": ["SENT"]}
        return _Exec(run)

    def create(self, userId, body):                            # the send path must never call this
        return _Exec(lambda: self.g.api_calls.append(("drafts.create", body)) or {"id": "x"})


class _Msgs:
    def __init__(self, g):
        self.g = g

    def get(self, userId, id, format=None):
        def run():
            self.g.api_calls.append(("messages.get", id))
            if self.g.sent_check_error:
                raise self.g.sent_check_error
            return {"id": id, "labelIds": ["SENT"] if self.g.in_sent else ["INBOX"]}
        return _Exec(run)

    def send(self, userId, body=None):                         # must never be used: sends a NEW message
        return _Exec(lambda: self.g.api_calls.append(("messages.send", body)) or {"id": "x"})


class FakeSvc:
    def __init__(self, g):
        self.g = g

    def users(self):
        return self

    def drafts(self):
        return _Drafts(self.g)

    def messages(self):
        return _Msgs(self.g)


class FakeGmail:
    """Stands in for GmailClient: threads + drafts, records every API call. The `svc` records
    drafts.send so tests can assert exactly how often (and with what) the sender calls it."""

    def __init__(self, threads=None, error=None, drafts=None, me="me@x.com"):
        self.threads, self.error, self.drafts = threads or {}, error, drafts or {}
        self.updates, self.created = [], []
        self.me = me
        self.api_calls, self.send_count = [], 0
        self.send_error = self.sent_check_error = None
        self.in_sent = True
        self.svc = FakeSvc(self)

    @property
    def send_calls(self):
        return [c for c in self.api_calls if c[0] == "drafts.send"]

    def my_address(self):
        return self.me

    def run_locked(self, fn):
        return fn(self)

    def get_thread(self, tid):
        if self.error:
            raise RuntimeError(self.error)
        return self.threads[tid]

    def get_draft(self, draft_id):
        if draft_id not in self.drafts:
            raise KeyError(f"draft {draft_id} no longer exists")
        return dict(self.drafts[draft_id])

    def draft_attachment_data(self, draft_id):
        from agentco.drafts import AttachmentData
        return [AttachmentData(a["filename"], a["mime"], a["data"]) for a in self.drafts[draft_id].get("attachments", [])]

    def update_draft(self, draft_id, *, to, cc, subject, body, bcc=None, attachments=None):
        d = self.drafts[draft_id]
        d.update(to=to, cc=cc, subject=subject, body=body)
        if attachments is not None:                           # None keeps the draft's files, like the real client
            d["attachments"] = [att_dict(a.filename, a.data, a.mime) for a in attachments]
        if bcc is not None:                                   # None keeps the draft's Bcc, like the real client
            d["bcc"] = bcc
        self.updates.append((draft_id, to, cc, subject, body))
        return dict(d)

    def get_thread_html(self, tid):                      # job-alert import (parse only)
        return getattr(self, "html_threads", {})[tid]

    # ---- inbox + reply drafts (used by Check mail / drafting tests) ----
    def list_thread_ids(self, limit=10, query="in:inbox"):
        return list(self.inbox if hasattr(self, "inbox") else self.threads)[:limit]

    def thread_has_draft(self, tid):
        return any(d["thread_id"] == tid for d in self.drafts.values())

    def create_draft(self, thread_id, body):
        from email.utils import parseaddr
        th = self.threads[thread_id]
        did = f"r-{thread_id}"
        self.drafts[did] = make_draft(did, thread_id, to=parseaddr(th["messages"][-1]["from"])[1],
                                      subject="Re: " + th["subject"], body=body)
        return did

    def delete_draft(self, draft_id):
        self.api_calls.append(("drafts.delete", draft_id))
        self.drafts.pop(draft_id)

    def create_standalone_draft(self, to, subject, body, attachments=None):
        self.standalone_calls = getattr(self, "standalone_calls", []) + [(to, subject, body)]
        did = f"selftest-{len(self.drafts) + 1}"
        tid = f"aabbcc{len(self.drafts) + 1:04d}"
        self.drafts[did] = make_draft(did, tid, to=to, subject=subject, body=body, in_reply_to="", references="",
                                      attachments=[att_dict(a.filename, a.data, a.mime) for a in attachments or []])
        # like Gmail, the draft message lives in a thread of its own
        self.threads[tid] = {"id": tid, "subject": subject, "last_from_me": True, "messages": [
            {"id": "m", "from": self.me, "to": to, "cc": "", "date": "", "subject": subject, "body": body,
             "bulk_signals": []}]}
        return did


def make_thread(tid, subject="Hello", body="plain body", sender="Bob <bob@x.com>"):
    return {"id": tid, "subject": subject, "last_from_me": False,
            "messages": [{"id": "m1", "from": sender, "to": "me@x.com", "date": "Mon", "subject": subject,
                          "body": body, "bulk_signals": []}]}


def seed(store, tid, subject, sender="Bob <bob@x.com>", **kw):
    base = {"category": "needs_you", "action_type": "complete_task", "summary": "s", "deadline": None,
            "urgency": "low", "relevance": "low", "item_type": "", "label": "", "reason": "r"}
    t = normalize_triage({**base, **kw})
    store.set_fact("email", f"email:thread:{tid}:triage", {**t, "subject": subject, "from": sender})
    if t["category"] == "needs_you":
        store.create_task("email", task_title(t, subject), ref=f"email:thread:{tid}",
                          payload={"thread_id": tid, "summary": t["summary"], "draft_id": kw.get("draft_id")})


def seed_draft(store, gmail, tid, draft_id="d1", **draft_kw):
    store.set_fact("email", f"email:thread:{tid}:draft", {"draft_id": draft_id})
    gmail.drafts[draft_id] = make_draft(draft_id, tid, **draft_kw)
    return gmail.drafts[draft_id]


def make_client(tmp_path, gmail=None, login=True, port=None, **app_kw):
    db = tmp_path / "t.db"
    sec = Security(port=port)
    gmail = gmail if gmail is not None else FakeGmail()
    app_kw.setdefault("eval_csv", tmp_path / "private_eval.csv")
    app = create_app(db_path=db, gmail_factory=lambda: gmail, security=sec, **app_kw)
    client = TestClient(app, base_url=BASE, follow_redirects=False)
    if login:
        r = client.get(f"/login?token={sec.launch_token}")
        assert r.status_code == 303
    return client, sec, Memory(db)


def decode_raw(raw):
    """Parse the base64url RFC822 'raw' that update_draft sends to Gmail."""
    return message_from_bytes(base64.urlsafe_b64decode(raw), policy=policy.default)
