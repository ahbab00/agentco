"""The Jobs tab. Status changes happen ONLY here, from a form you submit. Nothing on these pages
emails anyone, opens a listing, or fetches a web page: the 'Open listing' link is an ordinary link
that your own browser follows when you click it."""
from __future__ import annotations

import logging
import threading

from fastapi import Form, HTTPException, Request

import asyncio

from agentco import config, net
from agentco.jobs import scoring
from agentco.jobs import store as jobs
from agentco.jobs.model import SOURCE_LABELS, STATUSES
from agentco.ui import jobs_views, views
from agentco.ui.context import Ctx, redirect

IMPORT_PER_CLICK = 20


def register(app, ctx: Ctx) -> None:
    ctx.job_import_lock = threading.Lock()
    ctx.job_import_msg = None

    ctx.score_lock = threading.Lock()
    ctx.score_state = {"status": "idle", "progress": "", "result": None, "error": None}

    def profile_or_none():
        try:
            return scoring.load_profile(), None
        except scoring.ProfileMissing as e:
            return None, str(e)

    def score_view():
        with ctx.score_lock:
            return dict(ctx.score_state)

    def run_scoring(ids: list[int], profile: dict) -> None:
        def progress(done, total):
            with ctx.score_lock:
                ctx.score_state["progress"] = f"Scoring {done} of {total}\u2026"
        result, err = None, None
        store = __import__("agentco.memory.store", fromlist=["Memory"]).Memory(ctx.db_path)
        try:
            result = asyncio.run(scoring.score_ids(store, ctx.job_scorer, ids, profile, progress))
        except Exception as e:                         # login / network: shown in plain words
            err = net.describe(e)
            store.audit("jobs", "score", {"listings": len(ids)}, f"failed: {err}", ok=False)
        finally:
            store.close()
        with ctx.score_lock:
            ctx.score_state.update(status="idle", progress="", result=result, error=err)

    def pop_message():
        msg, ctx.job_import_msg = ctx.job_import_msg, None
        return msg

    @app.get("/jobs")
    def jobs_page(request: Request, status: str = "open", source: str = "", email: int = 0, soon: int = 0, q: str = "",
                  fit: str = "", sort: str = "fresh", recent: int = 0):
        if status != "open" and status != "all" and status not in STATUSES:
            status = "open"
        if source and source not in SOURCE_LABELS:
            source = ""
        if fit not in jobs_views.FIT_FILTERS:
            fit = ""
        if sort not in jobs_views.SORTS:
            sort = "fresh"
        recent = 3 if recent == 3 else 0
        profile, profile_err = profile_or_none()
        with ctx.store() as s:
            data = jobs_views.list_jobs(s, status=status, source=source, has_email=bool(email), soon=bool(soon), q=q[:80],
                                        fit=fit, sort=sort, profile_sha=profile["sha"] if profile else None, recent=recent)
            stale_new = len(jobs_views.stale_new_listings(s))
            stale = scoring.stale_count(s, profile["sha"]) if profile else 0
            to_score = len(scoring.ids_to_score(s, profile["sha"], 10_000)) if profile else 0
            invites = jobs_views.pending_invites(s)
            skipped = jobs_views.not_imported(s)
            dup_groups = len(jobs.duplicate_groups(s))
        return ctx.render(request, "jobs.html", tab="jobtracker", status=status, source=source, email=bool(email),
                          soon=bool(soon), q=q[:80], invites=invites, not_imported=skipped, dup_groups=dup_groups, sources=SOURCE_LABELS,
                          status_labels=jobs_views.STATUS_LABELS, import_msg=pop_message(), fit=fit, sort=sort,
                          fit_filters=jobs_views.FIT_FILTERS, sorts=jobs_views.SORTS, profile_err=profile_err,
                          profile_name=config.PROFILE_FILE.name, stale=stale, recent=recent, stale_new=stale_new,
                          stale_days=config.JOBS_STALE_DAYS, to_score=to_score, score=score_view(), **data)

    @app.get("/jobs/duplicates")
    def duplicates_page(request: Request):
        """Preview only: nothing changes until you press Merge."""
        with ctx.store() as s:
            groups = jobs.duplicate_groups(s)
            for g in groups:
                for r in g["rows"]:
                    r["source_label"] = SOURCE_LABELS.get(r["source"], r["source"])
        return ctx.render(request, "job_duplicates.html", tab="jobtracker", groups=groups,
                          safe=[g for g in groups if g["safe"]], decide=[g for g in groups if not g["safe"]])

    @app.post("/jobs/duplicates/merge")
    def merge_duplicates():
        with ctx.store() as s:
            r = jobs.merge_safe_duplicates(s)
        ctx.job_import_msg = (f"Merged {r['groups']} group(s) of duplicates ({r['merged']} extra listing(s) folded in)."
                              + (f" {r['needs_decision']} group(s) need your decision and were left alone."
                                 if r["needs_decision"] else ""))
        return redirect("/jobs")

    @app.post("/jobs/score")
    def score_listings():
        """Score listings that are not scored yet, or were scored against an older profile. Background job; the page
        shows 'Scoring 6 of 38...'. Scores are suggestions: nothing here changes a status."""
        profile, err = profile_or_none()
        if not profile:
            ctx.job_import_msg = err
            return redirect("/jobs")
        with ctx.score_lock:
            if ctx.score_state["status"] == "running":
                return redirect("/jobs")
            ctx.score_state.update(status="running", progress="Starting\u2026", result=None, error=None)
        with ctx.store() as s:
            ids = scoring.ids_to_score(s, profile["sha"], config.JOBS_SCORE_BATCH)
        threading.Thread(target=run_scoring, args=(ids, profile), daemon=True).start()
        return redirect("/jobs")

    @app.get("/jobs/score/status")
    def score_status(request: Request):
        return ctx.render(request, "_score_status.html", score=score_view())

    @app.post("/jobs/{listing_id}/rescore")
    def rescore(listing_id: int, next_url: str = Form("", alias="next")):
        """Score ONE listing again now (your click), whatever its cached score."""
        profile, err = profile_or_none()
        if not profile:
            ctx.job_import_msg = err
            return redirect(next_url or f"/jobs/{listing_id}")
        with ctx.store() as s:
            if not s.conn.execute("SELECT 1 FROM job_listings WHERE id=?", (listing_id,)).fetchone():
                raise HTTPException(404)
            try:
                asyncio.run(scoring.score_ids(s, ctx.job_scorer, [listing_id], profile))
                notice = "job_rescored"
            except Exception as e:
                ctx.job_import_msg = f"Rescore failed: {net.describe(e)}"
                notice = None
        return redirect(next_url or f"/jobs/{listing_id}", notice)

    # ---- pasted job description -----------------------------------------------------------------------------
    @app.post("/jobs/{listing_id}/description")
    def save_description(listing_id: int, description: str = Form("")):
        """Store the description YOU pasted (untrusted data; the app never fetches pages) and rescore this listing."""
        if len(description) > jobs.MAX_DESCRIPTION * 2:
            return redirect(f"/jobs/{listing_id}", "bad_request")
        with ctx.store() as s:
            if not s.conn.execute("SELECT 1 FROM job_listings WHERE id=?", (listing_id,)).fetchone():
                raise HTTPException(404)
            jobs.save_description(s, listing_id, description)
            profile, err = profile_or_none()
            if profile:
                try:
                    asyncio.run(scoring.score_ids(s, ctx.job_scorer, [listing_id], profile))
                except Exception as e:
                    ctx.job_import_msg = f"Saved, but rescoring failed: {net.describe(e)}"
        return redirect(f"/jobs/{listing_id}", "job_description_saved")

    # ---- apply package (your click only; text for you to copy, nothing is submitted) -------------------------------
    ctx.package_jobs = {}
    ctx.package_lock = threading.Lock()

    def package_state(listing_id: int) -> dict:
        with ctx.package_lock:
            return dict(ctx.package_jobs.get(listing_id) or {"status": "idle"})

    def run_package(listing_id: int, part: str | None, profile: dict) -> None:
        from agentco.jobs import package as pkg_mod
        from agentco.memory.store import Memory
        err = None
        store = Memory(ctx.db_path)
        try:
            row = dict(store.conn.execute("SELECT * FROM job_listings WHERE id=?", (listing_id,)).fetchone())
            done, problems = asyncio.run(pkg_mod.generate(ctx.job_packager, profile, scoring.listing_view(row),
                                                          scoring.resume_tags(store)))
            if done:
                pkg_mod.save(store, listing_id, done, part)
            else:
                err = "The generated text did not pass the checks, so it was not used: " + "; ".join(problems[:4]) + "."
        except Exception as e:
            err = net.describe(e)
        finally:
            store.close()
        with ctx.package_lock:
            ctx.package_jobs[listing_id] = {"status": "idle", "error": err}

    @app.post("/jobs/{listing_id}/applied")
    def mark_applied(listing_id: int, next_url: str = Form("", alias="next")):
        """'Did you submit the application?' -> Yes. Sets Applied (the date is recorded once) unless the listing is
        already further along (interview, rejected, closed). 'Not yet' sends nothing."""
        with ctx.store() as s:
            row = s.conn.execute("SELECT status FROM job_listings WHERE id=?", (listing_id,)).fetchone()
            if not row:
                raise HTTPException(404)
            changed = row["status"] in ("new", "reviewing") and jobs.set_status(s, listing_id, "applied")
            s.audit("user", "ui.job_applied", {"listing_id": listing_id}, "marked Applied" if changed else "unchanged")
        return redirect(next_url or f"/jobs/{listing_id}", "job_applied" if changed else "job_status_same")

    @app.post("/jobs/{listing_id}/package")
    def make_package(listing_id: int, part: str = Form("")):
        from agentco.jobs import package as pkg_mod
        if part and part not in pkg_mod.PARTS:
            return redirect(f"/jobs/{listing_id}", "bad_request")
        profile, err = profile_or_none()
        if not profile:
            ctx.job_import_msg = err
            return redirect(f"/jobs/{listing_id}")
        with ctx.store() as s:
            if not s.conn.execute("SELECT 1 FROM job_listings WHERE id=?", (listing_id,)).fetchone():
                raise HTTPException(404)
        with ctx.package_lock:
            if (ctx.package_jobs.get(listing_id) or {}).get("status") == "running":
                return redirect(f"/jobs/{listing_id}")
            ctx.package_jobs[listing_id] = {"status": "running", "part": part or None}
        threading.Thread(target=run_package, args=(listing_id, part or None, profile), daemon=True).start()
        return redirect(f"/jobs/{listing_id}")

    @app.get("/jobs/{listing_id}/package")
    def package_fragment(request: Request, listing_id: int):
        with ctx.store() as s:
            d = jobs_views.listing_detail(s, listing_id)
        if not d:
            raise HTTPException(404)
        return ctx.render(request, "_package.html", j=d, pkg_state=package_state(listing_id))

    # ---- apply by email: a composed draft you review and approve like any other ---------------------------------------
    @app.post("/jobs/{listing_id}/apply-email")
    def apply_by_email(listing_id: int):
        from agentco import attachments
        from agentco.jobs import package as pkg_mod
        from agentco.ui import compose_ops
        with ctx.store() as s:
            row = s.conn.execute("SELECT * FROM job_listings WHERE id=?", (listing_id,)).fetchone()
            if not row:
                raise HTTPException(404)
            to = row["app_email"] or row["description_email"]
            pkg = pkg_mod.get(s, listing_id)
            if not to:
                return redirect(f"/jobs/{listing_id}", "job_no_email")
            if not pkg:
                return redirect(f"/jobs/{listing_id}", "job_need_package")
            files = []
            if pkg.get("resume_tag"):
                lib = s.conn.execute("SELECT id FROM attachment_library WHERE label=? ORDER BY id LIMIT 1",
                                     (pkg["resume_tag"],)).fetchone()
                if lib:
                    try:
                        files = [attachments.load(s, lib["id"])]
                    except attachments.AttachmentError as e:
                        ctx.job_import_msg = f"The resume could not be attached: {e}"
                        return redirect(f"/jobs/{listing_id}")
            subject = f"Application: {row['title']}" + (f" at {row['company']}" if row["company"] else "")
            try:
                tid = compose_ops.create_composed_draft(
                    ctx, s, [to.lower()], " ".join(subject.split())[:150], pkg["cover_note"], files,
                    topic=subject[:120], description="Application email from the apply package", entered=False)
            except compose_ops.ComposeError as e:
                ctx.job_import_msg = str(e)
                return redirect(f"/jobs/{listing_id}")
            except Exception as e:
                ctx.job_import_msg = f"Could not create the draft: {net.describe(e)} Nothing was sent."
                return redirect(f"/jobs/{listing_id}")
            jobs.link_thread(s, listing_id, tid, "application")
            jobs.event(s, listing_id, "application_draft", None, None, f"application email drafted (thread {tid}); not sent")
        return redirect(f"/compose/{tid}", "job_apply_draft")

    # ---- bulk: close stale listings (preview first; only status New; recomputed on confirm) ---------------------------
    @app.get("/jobs/stale-close")
    def stale_preview(request: Request):
        with ctx.store() as s:
            rows = jobs_views.stale_new_listings(s)
        return ctx.render(request, "job_stale_close.html", tab="jobtracker", rows=rows, stale_days=config.JOBS_STALE_DAYS)

    @app.post("/jobs/stale-close")
    def stale_close(confirm: str = Form(""), ids: list[int] = Form(default=[])):
        """Close EXACTLY the listings you saw in the preview. Each one is re-checked now (still stale, still New, not
        merged); one that changed since the preview is left alone and reported. Every outcome is in the audit log."""
        previewed = list(dict.fromkeys(ids))[:1000]
        with ctx.store() as s:
            if confirm != "yes" or not previewed:
                s.audit("user", "jobs.close_stale", {"listings": previewed, "confirm": confirm == "yes"},
                        "refused: the confirmation or the previewed list was missing; nothing changed", ok=False)
                return redirect("/jobs/stale-close", "bad_request")
            eligible = {r["id"] for r in jobs_views.stale_new_listings(s)}     # checked now, never trusted from the form
            closed, skipped = [], []
            for lid in previewed:
                if lid in eligible and jobs.set_status(s, lid, "closed"):
                    closed.append(lid)
                else:
                    skipped.append(lid)
            s.audit("user", "jobs.close_stale", {"previewed": previewed, "closed": closed, "skipped": skipped},
                    f"{len(closed)} of {len(previewed)} previewed stale listing(s) marked Closed by you"
                    + (f"; {len(skipped)} changed since the preview and were left alone" if skipped else ""))
        logging.getLogger("agentco.jobs").info("bulk close: %d of %d previewed stale listing(s) closed, %d skipped",
                                               len(closed), len(previewed), len(skipped))
        ctx.job_import_msg = (f"Marked {len(closed)} of {len(previewed)} previewed listing(s) Closed."
                              + (f" {len(skipped)} changed since the preview (no longer New, or no longer stale) and "
                                 "were left alone." if skipped else ""))
        return redirect("/jobs")

    @app.get("/jobs/{listing_id}")
    def job_page(request: Request, listing_id: int):
        with ctx.store() as s:
            d = jobs_views.listing_detail(s, listing_id)
            o = ctx.outreach_panel(s, d["id"]) if d else None
        if not d:
            raise HTTPException(404)
        return ctx.render(request, "job_detail.html", tab="jobtracker", j=d, pkg_state=package_state(listing_id),
                          message=pop_message(), o=o, lid=d["id"])

    @app.post("/jobs/import")
    def import_alerts():
        """Parse triaged job-alert / invite threads that have not been imported yet (reads Gmail, saves
        listings, sends nothing). At most IMPORT_PER_CLICK threads per click."""
        if not ctx.job_import_lock.acquire(blocking=False):
            return redirect("/jobs")
        try:
            with ctx.store() as s:
                r = jobs.import_pending(s, ctx.gmail, IMPORT_PER_CLICK)
            ctx.job_import_msg = (f"Looked at {r['threads']} email(s): {r['listings']} listing(s) or invite(s) found, "
                                  f"{r['new']} new, {r['merged']} duplicate(s) merged." + (f" {r['failed']} could not be read." if r["failed"] else "")
                                  + (" Nothing new to import." if not r["threads"] else ""))
        except Exception as e:
            ctx.job_import_msg = f"Import failed: {net.describe(e)}"
        finally:
            ctx.job_import_lock.release()
        return redirect("/jobs")

    @app.post("/jobs/{listing_id}/status")
    def change_status(listing_id: int, status: str = Form(""), next_url: str = Form("", alias="next")):
        """The ONLY way a status changes: you pressed Save (or 'Apply this status')."""
        with ctx.store() as s:
            if status not in STATUSES:
                return redirect(next_url or f"/jobs/{listing_id}", "bad_request")
            if not s.conn.execute("SELECT 1 FROM job_listings WHERE id=?", (listing_id,)).fetchone():
                raise HTTPException(404)
            changed = jobs.set_status(s, listing_id, status)
            s.audit("user", "ui.job_status", {"listing_id": listing_id, "status": status}, "changed" if changed else "unchanged")
        return redirect(next_url or f"/jobs/{listing_id}", "job_status" if changed else "job_status_same")

    @app.post("/jobs/{listing_id}/link-thread")
    def link_thread(listing_id: int, thread_id: str = Form(""), next_url: str = Form("", alias="next")):
        tid = thread_id.strip()
        if not views.THREAD_ID_RE.match(tid):
            return redirect(next_url or f"/jobs/{listing_id}", "job_link_bad")
        with ctx.store() as s:
            if not s.conn.execute("SELECT 1 FROM job_listings WHERE id=?", (listing_id,)).fetchone():
                raise HTTPException(404)
            jobs.link_thread(s, listing_id, tid, "manual")
            jobs.event(s, listing_id, "linked", None, tid, "thread linked by you")
        return redirect(next_url or f"/jobs/{listing_id}", "job_linked")
