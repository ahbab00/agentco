"""The Reach out panel on a listing page (agent 2: Outreach). Every action is your click. Nothing here sends: an email
becomes an ordinary Gmail draft that goes through Review & approve (typed address, Undo, the sending switch); a
LinkedIn note is copied by you and marked "I sent it" by you."""
from __future__ import annotations

import asyncio
import threading

from fastapi import Form, HTTPException, Request

from agentco import config, net
from agentco.jobs import scoring
from agentco.outreach import checks, service
from agentco.outreach import store as ostore
from agentco.outreach.store import OutreachError
from agentco.ui.context import Ctx, redirect


def register(app, ctx: Ctx) -> None:
    ctx.outreach_jobs = {}                      # contact id -> {"status": "running"} | {"status": "idle", "error": ...}
    ctx.outreach_lock = threading.Lock()
    ctx.outreach_msg = {}                        # listing id -> one message to show once

    def say(listing_id: int, msg: str) -> None:
        ctx.outreach_msg[listing_id] = msg

    def job_state(cid: int) -> dict:
        with ctx.outreach_lock:
            return dict(ctx.outreach_jobs.get(cid) or {"status": "idle"})

    def run_generate(cid: int, listing_id: int, profile_text: str) -> None:
        from agentco.memory.store import Memory
        err = None
        store = Memory(ctx.db_path)
        try:
            ids, problems = asyncio.run(service.generate(store, ctx.outreach_writer, profile_text, cid, listing_id))
            if not ids:
                err = "The written message did not pass the checks, so it was not used: " + "; ".join(problems[:4]) + "."
        except OutreachError as e:
            err = str(e)
        except Exception as e:                          # login / network: shown in plain words
            err = net.describe(e)
            store.audit("outreach", "outreach.generate", {"contact_id": cid}, f"failed: {err}", ok=False)
        finally:
            store.close()
        with ctx.outreach_lock:
            ctx.outreach_jobs[cid] = {"status": "idle", "error": err}

    def panel(store, listing_id: int) -> dict:
        """View-model of the panel. Syncs queued emails with the approval pipeline and looks for replies first."""
        row = service.listing_row(store, listing_id)
        people = []
        for c in ostore.contacts_for_listing(store, listing_id):
            for m in ostore.messages_for(store, c["id"]):
                if m["status"] == "queued":
                    ostore.sync(store, m["id"])
            replies = ostore.detect_replies(store, c["id"])
            msgs = [m for m in ostore.messages_for(store, c["id"]) if m["status"] != "discarded"
                    and (m["listing_id"] == listing_id or m["status"] != "draft")]
            kind = ostore.next_kind(store, c, listing_id)
            block = ostore.block_reason(store, c, listing_id, kind)
            for m in msgs:
                m["status_label"] = ostore.STATUS_LABELS[m["status"]]
                m["chars"] = len(m["body"])
                m["words"] = len(m["body"].split())
                m["here"] = m["listing_id"] == listing_id
            people.append({**c, "messages": msgs, "kind": kind, "block": block, "replies": replies,
                           "follow_up_badge": kind == "follow_up" and not block, "job": job_state(c["id"])})
        return {"listing": row, "people": people, "running": any(p["job"]["status"] == "running" for p in people),
                "cap": config.OUTREACH_MAX_PER_DAY, "gap": config.OUTREACH_GAP_DAYS, "drafted_today": ostore.emails_drafted_last_day(store),
                "message": ctx.outreach_msg.pop(listing_id, None)}

    ctx.outreach_panel = panel

    def contact_or_404(store, cid: int) -> dict:
        c = ostore.get_contact(store, cid)
        if not c:
            raise HTTPException(404)
        return c

    def message_or_404(store, mid: int) -> dict:
        m = ostore.get_message(store, mid)
        if not m:
            raise HTTPException(404)
        return m

    def back(listing_id) -> str:
        return f"/jobs/{listing_id}" if listing_id else "/jobs"

    @app.get("/jobs/{listing_id}/outreach")
    def outreach_fragment(request: Request, listing_id: int):
        with ctx.store() as s:
            if not service.listing_row(s, listing_id):
                raise HTTPException(404)
            o = panel(s, listing_id)
        return ctx.render(request, "_outreach.html", o=o, lid=listing_id)

    @app.post("/jobs/{listing_id}/outreach/contacts")
    def add_contact(listing_id: int, name: str = Form(""), title: str = Form(""), company: str = Form(""),
                    email: str = Form(""), linkedin_url: str = Form("")):
        with ctx.store() as s:
            if not service.listing_row(s, listing_id):
                raise HTTPException(404)
            try:
                ostore.add_contact(s, listing_id, name=name, title=title, company=company, email=email,
                                   linkedin_url=linkedin_url)
                say(listing_id, "Contact saved (only in your local database).")
            except OutreachError as e:
                say(listing_id, str(e))
        return redirect(back(listing_id))

    @app.post("/outreach/contacts/{cid}/dnc")
    def do_not_contact(cid: int, value: str = Form("1"), listing_id: int = Form(0)):
        with ctx.store() as s:
            contact_or_404(s, cid)
            ostore.set_do_not_contact(s, cid, value == "1")
        say(listing_id, "Marked Do not contact: nothing will be written for this person." if value == "1"
            else "Do not contact removed.")
        return redirect(back(listing_id))

    @app.post("/outreach/contacts/{cid}/generate")
    def generate(cid: int, listing_id: int = Form(0)):
        try:
            profile = scoring.load_profile()
        except scoring.ProfileMissing as e:
            say(listing_id, str(e))
            return redirect(back(listing_id))
        with ctx.store() as s:
            contact_or_404(s, cid)
            if not service.listing_row(s, listing_id):
                raise HTTPException(404)
            try:
                service.prepare(s, cid, listing_id)              # do_not_contact, 7-day rule, follow-up limit: before any writing
            except OutreachError as e:
                say(listing_id, str(e))
                return redirect(back(listing_id))
        with ctx.outreach_lock:
            if (ctx.outreach_jobs.get(cid) or {}).get("status") == "running":
                return redirect(back(listing_id))
            ctx.outreach_jobs[cid] = {"status": "running"}
        threading.Thread(target=run_generate, args=(cid, listing_id, profile["text"]), daemon=True).start()
        return redirect(back(listing_id))

    @app.post("/outreach/messages/{mid}/save")
    def save(mid: int, subject: str = Form(""), body: str = Form("")):
        with ctx.store() as s:
            m = message_or_404(s, mid)
            try:
                ostore.save_edit(s, mid, subject, body)
                warn = []
                try:
                    warn = checks.edit_warnings(subject, body, scoring.load_profile()["text"])
                except scoring.ProfileMissing:
                    pass
                say(m["listing_id"], "Saved." + (" Note: " + "; ".join(warn[:3]) + "." if warn else ""))
            except OutreachError as e:
                say(m["listing_id"], str(e))
        return redirect(back(m["listing_id"]))

    @app.post("/outreach/messages/{mid}/email-draft")
    def email_draft(mid: int):
        with ctx.store() as s:
            m = message_or_404(s, mid)
            try:
                tid = service.create_email_draft(ctx, s, mid)
            except OutreachError as e:
                say(m["listing_id"], str(e))
                return redirect(back(m["listing_id"]))
            except Exception as e:
                say(m["listing_id"], f"Could not create the draft: {net.describe(e)} Nothing was sent.")
                return redirect(back(m["listing_id"]))
        return redirect(f"/compose/{tid}", "outreach_draft")

    @app.post("/outreach/messages/{mid}/linkedin-sent")
    def linkedin_sent(mid: int):
        with ctx.store() as s:
            m = message_or_404(s, mid)
            try:
                ostore.mark_linkedin_sent(s, mid)
                say(m["listing_id"], "Marked as sent by you on LinkedIn. A follow-up is suggested later if there is no reply.")
            except OutreachError as e:
                say(m["listing_id"], str(e))
        return redirect(back(m["listing_id"]))

    @app.post("/outreach/messages/{mid}/discard")
    def discard(mid: int):
        with ctx.store() as s:
            m = message_or_404(s, mid)
            try:
                ostore.discard(s, mid)
            except OutreachError as e:
                say(m["listing_id"], str(e))
        return redirect(back(m["listing_id"]))

    @app.post("/outreach/messages/{mid}/replied")
    def replied(mid: int):
        with ctx.store() as s:
            m = message_or_404(s, mid)
            try:
                ostore.mark_replied(s, mid)
                say(m["listing_id"], "Marked as replied. No follow-up will be suggested.")
            except OutreachError as e:
                say(m["listing_id"], str(e))
        return redirect(back(m["listing_id"]))

    @app.post("/outreach/messages/{mid}/no-reply")
    def no_reply(mid: int):
        with ctx.store() as s:
            m = message_or_404(s, mid)
            try:
                ostore.mark_no_reply(s, mid)
            except OutreachError as e:
                say(m["listing_id"], str(e))
        return redirect(back(m["listing_id"]))
