"""A fake Gmail *service* (the googleapiclient resource) that stores drafts as real RFC 822 bytes and
serves them back in Gmail's payload format (attachments as attachmentId parts). A real GmailClient runs
on top of it, so the MIME building / re-reading code is exercised for real. Nothing here talks to Google."""
import base64
from email import message_from_bytes, policy


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode()


class _Exec:
    def __init__(self, fn):
        self.fn = fn

    def execute(self):
        return self.fn()


class MimeService:
    def __init__(self):
        self.drafts_db: dict[str, dict] = {}        # id -> {"raw": bytes, "thread": str, "msg": str}
        self.counter = 0
        self.calls: list[tuple] = []
        self.media_used = 0

    # resource chain
    def users(self):
        return self

    def messages(self):
        return _Messages(self)

    def getProfile(self, userId):
        return _Exec(lambda: {"emailAddress": "me@x.com"})

    def drafts(self):
        return _Drafts(self)


class _Messages:
    def __init__(self, svc):
        self.svc = svc

    def attachments(self):
        return self

    def get(self, userId, messageId, id):
        def run():
            self.svc.calls.append(("attachments.get", messageId, id))
            for d in self.svc.drafts_db.values():
                if d["msg"] == messageId:
                    return {"data": _b64(self.svc.attachment_bytes(d, id))}
            raise KeyError(id)
        return _Exec(run)


def _attachment_bytes(self, d, att_id):
    m = message_from_bytes(d["raw"], policy=policy.default)
    for i, part in enumerate(m.iter_attachments(), start=1):
        if f"att-{d['msg']}-{i}" == att_id:
            return part.get_payload(decode=True)
    raise KeyError(att_id)


MimeService.attachment_bytes = _attachment_bytes


class _Drafts:
    def __init__(self, svc):
        self.svc = svc

    def _store(self, draft_id, body, media_body):
        svc = self.svc
        svc.counter += 1
        msg = body["message"]
        if media_body is not None:
            svc.media_used += 1
            raw = media_body.getbytes(0, media_body.size())
        else:
            raw = base64.urlsafe_b64decode(msg["raw"])
        thread = msg.get("threadId") or f"abcd{svc.counter:06x}"
        did = draft_id or f"dr{svc.counter}"
        svc.drafts_db[did] = {"raw": raw, "thread": thread, "msg": f"msg{svc.counter}"}
        return {"id": did, "message": {"id": svc.drafts_db[did]["msg"], "threadId": thread}}

    def create(self, userId, body, media_body=None):
        def run():
            self.svc.calls.append(("drafts.create", bool(media_body)))
            return self._store(None, body, media_body)
        return _Exec(run)

    def update(self, userId, id, body, media_body=None):
        def run():
            self.svc.calls.append(("drafts.update", id))
            return self._store(id, body, media_body)
        return _Exec(run)

    def get(self, userId, id, format=None):
        def run():
            d = self.svc.drafts_db[id]
            m = message_from_bytes(d["raw"], policy=policy.default)
            headers = [{"name": k, "value": str(v)} for k, v in m.items()]
            body_part = m.get_body(preferencelist=("plain",))
            parts = [{"partId": "0", "mimeType": "text/plain", "filename": "",
                      "body": {"data": _b64(body_part.get_content().encode()), "size": 1}}]
            for i, att in enumerate(m.iter_attachments(), start=1):
                data = att.get_payload(decode=True)
                parts.append({"partId": str(i), "mimeType": att.get_content_type(), "filename": att.get_filename(),
                              "body": {"attachmentId": f"att-{d['msg']}-{i}", "size": len(data)}})
            payload = {"mimeType": "multipart/mixed" if len(parts) > 1 else "text/plain", "headers": headers}
            if len(parts) > 1:
                payload["parts"] = parts
            else:
                payload["body"] = parts[0]["body"]
            return {"id": id, "message": {"id": d["msg"], "threadId": d["thread"], "payload": payload}}
        return _Exec(run)

    def delete(self, userId, id):
        return _Exec(lambda: self.svc.drafts_db.pop(id))

    def list(self, userId, maxResults=100, pageToken=None):
        return _Exec(lambda: {"drafts": [{"id": i, "message": {"threadId": d["thread"]}}
                                         for i, d in self.svc.drafts_db.items()]})

    def send(self, userId, body):
        return _Exec(lambda: (_ for _ in ()).throw(AssertionError("tests must never send through MimeService")))
