"""Attachment library + attaching files to drafts. Owner-driven only: no agent can reach these routes
(or the library module). Multipart bodies are accepted on the upload route ONLY (see security.py)."""
from __future__ import annotations

import json
import time

from fastapi import File, Form, HTTPException, Request, UploadFile

from agentco import approvals, attachments, versions
from agentco.drafts import MAX_ATTACH_FILE, DraftSnapshot, attachment_problems
from agentco.memory.store import Memory
from agentco.ui import compose_ops, views
from agentco.ui.context import Ctx, redirect


def register(app, ctx: Ctx) -> None:
    def library_rows(s: Memory) -> list[dict]:
        return [{**f, "size_text": views.human_size(f["size"])} for f in attachments.list_all(s)]

    def lib_page(request: Request, s: Memory, error: str | None = None, status: int = 200):
        resp = ctx.render(request, "attachments.html", items=library_rows(s), error=error, tab="attachments")
        resp.status_code = status
        return resp

    def draft_id_for(s: Memory, tid: str) -> str | None:
        f = s.get_fact(f"email:thread:{tid}:draft")
        if not f:
            return None
        meta = compose_ops.compose_meta(s, tid)
        if meta and meta.get("status") == "discarded":
            return None
        return json.loads(f["value"]).get("draft_id")

    def change_attachments(s: Memory, tid: str, mutate) -> str:
        """Rebuild the draft with a new attachment list. Everything else (recipients, subject, body,
        threading) is carried over unchanged. Returns a notice code."""
        if not views.THREAD_ID_RE.match(tid):
            raise HTTPException(404)
        draft_id = draft_id_for(s, tid)
        if not draft_id:
            raise HTTPException(404, "no draft for this thread")
        last = approvals.latest_for_thread(s, tid)
        if last and last["status"] in approvals.IN_FLIGHT:
            return "save_locked"
        try:
            cur = ctx.gmail.get_draft(draft_id)
            if cur["thread_id"] != tid:
                return "wrong_thread"
            existing = ctx.gmail.draft_attachment_data(draft_id)
            final, notice = mutate(existing)
            if final is None:
                return notice
            attachments.check_total([], final)
            updated = ctx.gmail.update_draft(draft_id, to=cur["to"], cc=cur["cc"], subject=cur["subject"],
                                             body=cur["body"], attachments=final)
            versions.record(s, DraftSnapshot.from_gmail(updated), "edit", "attachments changed")
            ctx.draft_sync[tid] = time.monotonic()
        except attachments.AttachmentError:
            return "attach_failed"
        except Exception as e:
            s.audit("user", "ui.attachments", {"thread_id": tid}, f"failed: {e}", ok=False)
            return "save_failed"
        s.audit("user", "ui.attachments", {"thread_id": tid, "draft_id": draft_id,
                                           "files": [a.filename for a in final]}, notice)
        return notice

    @app.get("/attachments")
    def library(request: Request):
        with ctx.store() as s:
            return lib_page(request, s)

    @app.post("/attachments/upload")
    def upload(request: Request, file: UploadFile = File(...), label: str = Form(""), tid: str = Form(""),
               next_url: str = Form("/attachments", alias="next")):
        """The ONLY route that accepts multipart. Reads at most the size limit, validates by content."""
        data = file.file.read(MAX_ATTACH_FILE + 1)
        with ctx.store() as s:
            try:
                entry, created = attachments.add(s, file.filename or "", data, label)
            except attachments.AttachmentError as e:
                s.audit("user", "attachment.rejected", {"filename": (file.filename or "")[:80], "size": len(data)},
                        str(e), ok=False)
                return lib_page(request, s, error=str(e), status=400)
            if tid:
                def add(existing):
                    if entry["sha256"] in {a.sha256 for a in existing}:
                        return None, "attach_already"
                    return list(existing) + [attachments.load(s, entry["id"])], "attached"
                notice = change_attachments(s, tid, add)
                return redirect(next_url, notice)
        return redirect(next_url, "attach_uploaded")

    @app.post("/attachments/{lib_id}/delete")
    def delete_from_library(request: Request, lib_id: int):
        with ctx.store() as s:
            attachments.remove(s, lib_id)
        return redirect("/attachments", "attach_deleted")

    @app.post("/thread/{tid}/attachments/add")
    def attach(request: Request, tid: str, lib_id: int = Form(0), next_url: str = Form("", alias="next")):
        with ctx.store() as s:
            def add(existing):
                data = attachments.load(s, lib_id)
                if data.sha256 in {a.sha256 for a in existing}:
                    return None, "attach_already"
                return list(existing) + [data], "attached"
            notice = change_attachments(s, tid, add)
        return redirect(next_url or f"/thread/{tid}", notice)

    @app.post("/thread/{tid}/attachments/remove")
    def detach(request: Request, tid: str, sha256: str = Form(""), next_url: str = Form("", alias="next")):
        with ctx.store() as s:
            def drop(existing):
                kept = [a for a in existing if a.sha256 != sha256]
                if len(kept) == len(existing):
                    return None, "attach_failed"
                return kept, "attach_removed"
            notice = change_attachments(s, tid, drop)
        return redirect(next_url or f"/thread/{tid}", notice)
