"""Thin Gmail wrapper. Read + draft ONLY: there is deliberately no send function."""
from __future__ import annotations

import base64
import hashlib
import html
import io
import re
from email.message import EmailMessage
from email.mime.text import MIMEText
from email.utils import parseaddr

from agentco import config, net
from agentco.drafts import AttachmentData

INLINE_RAW_LIMIT = 3 * 1024 * 1024      # bigger messages go to Gmail as a media upload instead of inline JSON


def build_service(creds):
    """The Gmail API service with an explicit HTTP timeout (AGENTCO_HTTP_TIMEOUT, default 30 s)."""
    from google_auth_httplib2 import AuthorizedHttp
    from googleapiclient.discovery import build

    net.setup()
    http = AuthorizedHttp(creds, http=net.NoResendHttp(timeout=config.HTTP_TIMEOUT))
    return build("gmail", "v1", http=http, cache_discovery=False)


def authorize():
    """Return Gmail API credentials, running the one-time browser consent if needed."""
    from google_auth_httplib2 import Request as HttpRequest
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow

    net.setup()                                   # IPv4-only resolution for Google hosts (unless turned off)
    creds = None
    if config.GMAIL_TOKEN.exists():
        creds = Credentials.from_authorized_user_file(str(config.GMAIL_TOKEN), config.GMAIL_SCOPES)
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            try:   # token refresh over the same 30 s timeout as every other Gmail call
                creds.refresh(HttpRequest(net.NoResendHttp(timeout=config.HTTP_TIMEOUT)))
            except Exception as e:
                if net.is_network_error(e):
                    raise net.NetworkError() from e
                raise
        else:
            if not config.GMAIL_CREDENTIALS.exists():
                raise FileNotFoundError(
                    f"{config.GMAIL_CREDENTIALS} not found. See README 'Gmail setup'.")
            flow = InstalledAppFlow.from_client_secrets_file(
                str(config.GMAIL_CREDENTIALS), config.GMAIL_SCOPES)
            creds = flow.run_local_server(port=0)
        config.GMAIL_TOKEN.write_text(creds.to_json(), encoding="utf-8")
    return creds


def _header(headers: list[dict], name: str) -> str:
    for h in headers:
        if h["name"].lower() == name.lower():
            return h["value"]
    return ""


def _decode(data: str) -> str:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)).decode("utf-8", "replace")


def _b64bytes(data: str) -> bytes:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))


def _attachment_parts(payload: dict) -> list[dict]:
    """The leaf MIME parts that are files (they carry a filename)."""
    out: list[dict] = []

    def walk(part: dict) -> None:
        if part.get("parts"):
            for p in part["parts"]:
                walk(p)
        elif part.get("filename"):
            out.append(part)

    walk(payload)
    return out


def build_mime(*, to: str, cc: str = "", bcc: str = "", subject: str, body: str, in_reply_to: str = "",
               references: str = "", attachments=()) -> EmailMessage:
    """The RFC 822 message for a draft: plain-text body plus, when there are any, file attachments
    (multipart/mixed). Header values must be single-line (callers check)."""
    msg = EmailMessage()
    msg["To"] = to
    if cc.strip():
        msg["Cc"] = cc
    if bcc.strip():
        msg["Bcc"] = bcc
    msg["Subject"] = subject
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
    if references:
        msg["References"] = references
    msg.set_content(body)
    for a in attachments:
        maintype, _, subtype = (a.mime or "application/octet-stream").partition("/")
        msg.add_attachment(a.data, maintype=maintype or "application", subtype=subtype or "octet-stream",
                           filename=a.filename)
    return msg


def _extract_text(payload: dict) -> str:
    """Prefer text/plain; fall back to tag-stripped text/html."""
    plain, htmls = [], []

    def walk(part: dict) -> None:
        mime, body = part.get("mimeType", ""), part.get("body", {})
        if part.get("parts"):
            for p in part["parts"]:
                walk(p)
        elif part.get("filename"):
            return                                   # an attached file, never part of the body text
        elif body.get("data"):
            if mime == "text/plain":
                plain.append(_decode(body["data"]))
            elif mime == "text/html":
                htmls.append(_decode(body["data"]))

    walk(payload)
    if plain:
        return "\n".join(plain).strip()
    if htmls:
        text = re.sub(r"(?is)<(script|style).*?</\1>", " ", "\n".join(htmls))
        text = html.unescape(re.sub(r"<[^>]+>", " ", text))
        return re.sub(r"\s+", " ", text).strip()
    return ""


def bulk_signals(hdrs: list[dict]) -> list[str]:
    """Header-level evidence that a message is mass mail."""
    sig = []
    if _header(hdrs, "List-Unsubscribe"):
        sig.append("List-Unsubscribe header")
    if _header(hdrs, "List-Id"):
        sig.append("List-Id header")
    if _header(hdrs, "Precedence").lower() in {"bulk", "list", "junk"}:
        sig.append("Precedence: bulk")
    if _header(hdrs, "X-Mailer"):
        sig.append(f"X-Mailer: {_header(hdrs, 'X-Mailer')[:40]}")
    if _header(hdrs, "Feedback-ID"):
        sig.append("Feedback-ID header (bulk sender)")
    return sig


class GmailClient:
    def __init__(self, service=None, *, retries: int | None = None, backoff=(0.5, 1.0), sleep=None):
        if service is None:
            service = build_service(authorize())
        # Every .execute() goes through the retry rules: reads retry, writes and sends run exactly once.
        policy = net.RetryPolicy(retries=retries, backoff=backoff, **({"sleep": sleep} if sleep else {}))
        self.svc = net.wrap_service(service, policy)
        self._me: str | None = None
        # sha256 + size of attachment bytes, keyed by (draft message id, part id, name). A Gmail message
        # is immutable and every drafts.update creates a NEW message id, so a hit can never be stale.
        self._att_hashes: dict[tuple, tuple[str, int]] = {}

    @property
    def me(self) -> str:
        if self._me is None:
            self._me = self.svc.users().getProfile(userId="me").execute()["emailAddress"].lower()
        return self._me

    def my_address(self) -> str:
        return self.me

    def run_locked(self, fn):
        """Run fn(client). (A plain client has nothing to lock; the UI's LockedGmail serializes.)"""
        return fn(self)

    def list_thread_ids(self, limit: int = 10, query: str = "in:inbox") -> list[str]:
        resp = self.svc.users().threads().list(userId="me", q=query, maxResults=limit).execute()
        return [t["id"] for t in resp.get("threads", [])]

    def get_thread(self, thread_id: str) -> dict:
        t = self.svc.users().threads().get(userId="me", id=thread_id, format="full").execute()
        messages = []
        for m in t.get("messages", []):
            hdrs = m["payload"].get("headers", [])
            messages.append({
                "id": m["id"],
                "from": _header(hdrs, "From"),
                "to": _header(hdrs, "To"),
                "cc": _header(hdrs, "Cc"),
                "reply_to": _header(hdrs, "Reply-To"),
                "date": _header(hdrs, "Date"),
                "subject": _header(hdrs, "Subject"),
                "message_id": _header(hdrs, "Message-ID"),
                "references": _header(hdrs, "References"),
                "bulk_signals": bulk_signals(hdrs),
                "body": _extract_text(m["payload"])[: config.MAX_BODY_CHARS],
            })
        last = messages[-1] if messages else {}
        return {
            "id": thread_id,
            "subject": messages[0]["subject"] if messages else "",
            "messages": messages,
            "last_from_me": self.me in parseaddr(last.get("from", ""))[1].lower(),
        }

    def get_thread_html(self, thread_id: str) -> list[dict]:
        """Each message's sender, subject and its HTML + plain text (capped), for the job-alert parsers.
        Read-only. Kept apart from get_thread so the agents' tools never receive raw HTML."""
        t = self.svc.users().threads().get(userId="me", id=thread_id, format="full").execute()
        out = []
        for m in t.get("messages", []):
            hdrs = m["payload"].get("headers", [])
            htmls, plains = [], []

            def walk(part: dict) -> None:
                if part.get("parts"):
                    for p in part["parts"]:
                        walk(p)
                elif part.get("body", {}).get("data") and not part.get("filename"):
                    (htmls if part.get("mimeType") == "text/html" else plains if part.get("mimeType") == "text/plain" else []).append(
                        _decode(part["body"]["data"]))
            walk(m["payload"])
            out.append({"id": m["id"], "from": _header(hdrs, "From"), "subject": _header(hdrs, "Subject"),
                        "date": _header(hdrs, "Date"), "html": "\n".join(htmls)[:300_000],
                        "text": "\n".join(plains)[:100_000]})
        return out

    def thread_has_draft(self, thread_id: str) -> bool:
        page = None
        while True:
            resp = self.svc.users().drafts().list(
                userId="me", maxResults=100, pageToken=page).execute()
            for d in resp.get("drafts", []):
                if d.get("message", {}).get("threadId") == thread_id:
                    return True
            page = resp.get("nextPageToken")
            if not page:
                return False

    def create_draft(self, thread_id: str, body: str) -> str:
        """Create a reply draft on the thread. Returns the draft id. Never sends."""
        thread = self.get_thread(thread_id)
        last_in = next((m for m in reversed(thread["messages"])
                        if self.me not in parseaddr(m["from"])[1].lower()), thread["messages"][-1])
        to = last_in["reply_to"] or last_in["from"]
        subject = thread["subject"]
        msg = MIMEText(body, "plain", "utf-8")
        msg["To"] = to
        msg["Subject"] = subject if subject.lower().startswith("re:") else f"Re: {subject}"
        if last_in["message_id"]:
            msg["In-Reply-To"] = last_in["message_id"]
            msg["References"] = (last_in["references"] + " " + last_in["message_id"]).strip()
        raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
        draft = self.svc.users().drafts().create(
            userId="me", body={"message": {"raw": raw, "threadId": thread_id}}).execute()
        return draft["id"]

    # ---- draft read / edit (never sends) -------------------------------------------
    def _fetch_draft(self, draft_id: str) -> dict:
        return self.svc.users().drafts().get(userId="me", id=draft_id, format="full").execute()

    def _part_bytes(self, message_id: str, part: dict) -> bytes:
        body = part.get("body", {})
        if body.get("data"):
            return _b64bytes(body["data"])
        if not body.get("attachmentId"):
            return b""
        resp = self.svc.users().messages().attachments().get(
            userId="me", messageId=message_id, id=body["attachmentId"]).execute()
        return _b64bytes(resp.get("data", ""))

    def _attachment_info(self, message_id: str, payload: dict) -> list[dict]:
        out = []
        for part in _attachment_parts(payload):
            key = (message_id, part.get("partId", ""), part["filename"], part.get("body", {}).get("size", 0))
            if key not in self._att_hashes:
                data = self._part_bytes(message_id, part)
                self._att_hashes[key] = (hashlib.sha256(data).hexdigest(), len(data))
            sha, size = self._att_hashes[key]
            out.append({"filename": part["filename"], "mime": part.get("mimeType", ""), "size": size,
                        "sha256": sha})
        return out

    def get_draft(self, draft_id: str) -> dict:
        d = self._fetch_draft(draft_id)
        msg = d["message"]
        hdrs = msg["payload"].get("headers", [])
        return {
            "id": d["id"], "thread_id": msg.get("threadId", ""), "message_id": msg.get("id", ""),
            "to": _header(hdrs, "To"), "cc": _header(hdrs, "Cc"), "bcc": _header(hdrs, "Bcc"),
            "subject": _header(hdrs, "Subject"),
            "in_reply_to": _header(hdrs, "In-Reply-To"), "references": _header(hdrs, "References"),
            "body": _extract_text(msg["payload"]),
            "attachments": self._attachment_info(msg.get("id", ""), msg["payload"]),
        }

    def draft_attachment_data(self, draft_id: str) -> list[AttachmentData]:
        """The draft's current attachments WITH their bytes (so a rebuilt draft can keep them)."""
        return self._data_from(self._fetch_draft(draft_id))

    def _data_from(self, d: dict) -> list[AttachmentData]:
        msg = d["message"]
        return [AttachmentData(p["filename"], p.get("mimeType", "application/octet-stream"),
                               self._part_bytes(msg.get("id", ""), p))
                for p in _attachment_parts(msg["payload"])]

    def _save(self, draft_id: str | None, msg: EmailMessage, thread_id: str = "") -> dict:
        """drafts.create / drafts.update for `msg`. Small messages go inline as base64 `raw`; big ones
        (attachments) as a media upload (message/rfc822). Never sends."""
        raw = msg.as_bytes()
        meta = {"threadId": thread_id} if thread_id else {}
        drafts = self.svc.users().drafts()
        kw: dict = {}
        if len(raw) <= INLINE_RAW_LIMIT:
            message = {"raw": base64.urlsafe_b64encode(raw).decode(), **meta}
        else:
            from googleapiclient.http import MediaIoBaseUpload
            message = dict(meta)
            kw["media_body"] = MediaIoBaseUpload(io.BytesIO(raw), mimetype="message/rfc822", resumable=False)
        if draft_id is None:
            return drafts.create(userId="me", body={"message": message}, **kw).execute()
        return drafts.update(userId="me", id=draft_id, body={"id": draft_id, "message": message}, **kw).execute()

    def update_draft(self, draft_id: str, *, to: str, cc: str, subject: str, body: str,
                     bcc: str | None = None, attachments: list[AttachmentData] | None = None) -> dict:
        """drafts.update that keeps the draft in its thread: threadId, In-Reply-To, References and any
        existing Bcc are carried over from the current draft. ATTACHMENTS are carried over too unless the
        caller (only the owner-driven UI routes) passes an explicit new list: `None` means "keep exactly
        what is attached now", so no body/subject/recipient edit can ever drop a file."""
        raw_cur = self._fetch_draft(draft_id)
        msg0 = raw_cur["message"]
        hdrs = msg0["payload"].get("headers", [])
        cur = {"bcc": _header(hdrs, "Bcc"), "in_reply_to": _header(hdrs, "In-Reply-To"),
               "references": _header(hdrs, "References"), "thread_id": msg0.get("threadId", "")}
        for name, val in (("to", to), ("cc", cc), ("subject", subject), ("bcc", bcc or "")):
            if "\r" in val or "\n" in val:
                raise ValueError(f"line breaks are not allowed in {name}")  # header injection
        keep = self._data_from(raw_cur) if attachments is None else list(attachments)
        bcc_value = cur["bcc"] if bcc is None else bcc.strip()    # None: keep the draft's Bcc as it is
        msg = build_mime(to=to, cc=cc, bcc=bcc_value, subject=subject, body=body,
                         in_reply_to=cur["in_reply_to"], references=cur["references"], attachments=keep)
        self._save(draft_id, msg, cur["thread_id"])
        return self.get_draft(draft_id)


    def create_standalone_draft(self, to: str, subject: str, body: str, attachments=None) -> str:
        """A brand-new DRAFT (not a reply). Used by Compose and the send self-test; `attachments`
        (AttachmentData, chosen by the owner) are optional. It creates a draft, never a sent message."""
        for name, val in (("to", to), ("subject", subject)):
            if "\r" in val or "\n" in val:
                raise ValueError(f"line breaks are not allowed in {name}")
        msg = build_mime(to=to, subject=subject, body=body, attachments=attachments or ())
        return self._save(None, msg)["id"]

    def delete_draft(self, draft_id: str) -> None:
        """Delete one of our own drafts (used by Compose > Discard)."""
        self.svc.users().drafts().delete(userId="me", id=draft_id).execute()
