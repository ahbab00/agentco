"""Command line: agentco {auth,triage,digest,audit,eval}."""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

from agentco import config
from agentco.logging_setup import setup_logging
from agentco.memory import Memory

from agentco.agents.email.triage_model import CATEGORIES as ORDER, ACTION_LABELS


def _print_results(results: list[dict]) -> None:
    if not results:
        print("Nothing new to triage.")
        return
    by_cat: dict[str, list[dict]] = {}
    for r in results:
        by_cat.setdefault(r["category"], []).append(r)
    for cat in ORDER:
        for r in by_cat.get(cat, []):
            flag = "  [DRAFT: %s]" % r["draft_id"] if r.get("draft_id") else ""
            print(f"[{cat}] {r['subject'][:70]}\n    {r['summary']}{flag}")


def cmd_auth(args) -> int:
    from agentco.agents.email.gmail_client import GmailClient
    print("Authorized as:", GmailClient().me)
    return 0


def cmd_triage(args) -> int:
    from agentco.agents.email.agent import run_triage
    from agentco.agents.email.gmail_client import GmailClient
    store = Memory(config.DB_PATH)
    gmail = GmailClient()
    results = asyncio.run(run_triage(store, gmail, limit=args.limit,
                                     dry_run=args.dry_run, query=args.query))
    if args.dry_run:
        print("DRY RUN: nothing was saved and no drafts were created.\n")
    _print_results(results)
    return 0


def cmd_digest(args) -> int:
    from agentco.digest import render_digest
    print(render_digest(Memory(config.DB_PATH), expand=args.expand,
                        hide_overdue=args.hide_overdue))
    return 0


def cmd_audit(args) -> int:
    for r in reversed(Memory(config.DB_PATH).list_audit(args.limit)):
        print(f"{r['ts']} {r['agent']:6} {r['tool']:22} ok={r['ok']} {r['output_summary'][:80]}")
    return 0


def cmd_eval(args) -> int:
    """Triage accuracy on the labeled CSV, then the job-scoring cases (synthetic). Exit 1 if a required scoring case fails."""
    rc = 0
    if not args.jobs_only:
        from agentco.eval import run_eval
        rc = run_eval(Path(args.csv))
    if not args.skip_jobs:
        from agentco.eval_jobs import run_job_eval, run_outreach_eval, run_package_eval
        rc = max(rc, run_job_eval())
        rc = max(rc, run_package_eval())
        rc = max(rc, run_outreach_eval())
    return rc


def cmd_export_eval(args) -> int:
    from agentco.agents.email.gmail_client import GmailClient
    from agentco.eval import export_processed
    n = export_processed(Memory(config.DB_PATH), GmailClient(), Path(args.csv), args.limit)
    print(f"Added {n} row(s) to {args.csv}. Fill in `label` (and `action_type`) for each; "
          "blank-label rows are skipped by `agentco eval`.")
    return 0


def cmd_consistency(args) -> int:
    from agentco.eval import run_consistency
    return run_consistency(Path(args.csv), args.runs, args.concurrency)


def cmd_ui(args) -> int:
    from agentco.ui.server import run_ui
    run_ui(port=args.port, open_browser=not args.no_browser)
    return 0


def cmd_send_selftest(args) -> int:
    """Send ONE harmless test email, to ONE explicitly confirmed address, through the real send path
    (same Sender, same checks, same audit). Refuses to run unless sending is explicitly enabled."""
    import os
    import re
    from datetime import datetime, timezone

    to = (args.to or "").strip().lower()
    if os.getenv("AGENTCO_ENABLE_SEND") != "1":
        print("REFUSED: sending is off. Set AGENTCO_ENABLE_SEND=1 for this command (e.g. in .env).")
        return 2
    if not re.fullmatch(r"[^@\s,;<>]+@[^@\s,;<>]+\.[^@\s,;<>]+", to):
        print(f"REFUSED: {args.to!r} is not a single plain email address.")
        return 2
    if (args.confirm_address or "").strip().lower() != to:
        print("REFUSED: re-type the address with --confirm-address to confirm it, exactly as given to --to.")
        return 2

    from agentco import approvals
    from agentco.agents.email.gmail_client import GmailClient
    from agentco.drafts import DraftSnapshot
    from agentco.sender import Sender, SendSwitch

    gmail = GmailClient()
    store = Memory(config.DB_PATH)
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    draft_id = gmail.create_standalone_draft(
        to, "agentco send self-test",
        f"This is a harmless test message from agentco ({stamp}).\nIf you can read this, sending works. No action needed.\n")
    snap = DraftSnapshot.from_gmail(gmail.get_draft(draft_id))
    if snap.recipients != [to]:
        print(f"REFUSED: the draft's recipients are {snap.recipients}, expected only [{to}]. Draft {draft_id} left in Drafts.")
        return 2
    try:
        aid = approvals.create_pending(
            store, thread_id=snap.thread_id, draft_id=draft_id, content_hash=snap.content_hash,
            meta={"to": snap.to, "cc": "", "bcc": "", "subject": snap.subject, "body": snap.body, "kind": "selftest"},
            delay_seconds=0, confirmed=[to])
    except approvals.PendingExists:
        print(f"REFUSED: another send is already pending. Draft {draft_id} was left in your Drafts folder.")
        return 2
    outcome = Sender(config.DB_PATH, gmail, SendSwitch()).execute(aid)
    a = approvals.get(store, aid)
    print(f"outcome: {a['status']}" + (f" ({a['error']})" if a["error"] else ""))
    if a["status"] == "sent":
        print(f"sent message id: {a['sent_message_id']}")
        print("in Sent folder:", json.loads(a["payload_json"]).get("sent_check", "not checked"))
        return 0
    print(f"Nothing was sent. The test draft {draft_id} is still in your Gmail Drafts; delete it if you like.")
    return 1


def cmd_net_check(args) -> int:
    """Verify Google is reachable the way the app reaches it (IPv4-only by default). Read-only."""
    from agentco import net
    net.setup()
    ok, lines = net.diagnose()
    print(chr(10).join(lines))
    return 0 if ok else 1


def _print_parse(res) -> None:
    print(f"source={res.source} kind={res.kind} listings={len(res.listings)} invites={len(res.invites)} skipped={res.skipped}")
    for n in res.notes:
        print(f"  {n}" if getattr(res, "unverifiable", False) and n.startswith("Links are tracking") else f"  note: {n}")
    for l in res.listings:
        print(f"  - {l.title} | {l.company} | {l.location} | deadline={l.deadline} (has_time={l.deadline_has_time}) | email={l.app_email} | {l.link}")
        print(f"      experience_min_years={l.experience_min_years} experience_text={l.experience_text!r}")
        if l.extra:
            print(f"      {l.extra}")
    for i in res.invites:
        print(f"  * kind={i.kind} | company={i.company or 'unknown company'} | role={i.title} | deadline={i.deadline} "
              f"deadline_has_time={i.deadline_has_time} (raw: {i.deadline_text!r}) | suggested status: {i.suggested_status} | {i.link}")
        if i.flags:
            print(f"      flags: {', '.join(i.flags)}")


def cmd_jobs_parse_file(args) -> int:
    """Parse a saved alert (.html / .txt / .eml / the .json made by jobs-export-sample). Prints, saves nothing."""
    from agentco.jobs.parsers import parse_email
    p = Path(args.path)
    msgs: list[dict]
    if p.suffix.lower() == ".json":
        msgs = json.loads(p.read_text("utf-8"))
    elif p.suffix.lower() == ".eml":
        from email import message_from_bytes, policy
        m = message_from_bytes(p.read_bytes(), policy=policy.default)
        h, t = m.get_body(preferencelist=("html",)), m.get_body(preferencelist=("plain",))
        msgs = [{"from": m["From"] or "", "subject": m["Subject"] or "", "html": h.get_content() if h else "",
                 "text": t.get_content() if t else ""}]
    else:
        raw = p.read_text("utf-8", errors="replace")
        is_html = "<" in raw[:500]
        msgs = [{"from": args.sender, "subject": args.subject, "html": raw if is_html else "", "text": "" if is_html else raw}]
    for m in msgs:
        _print_parse(parse_email(m.get("from", ""), m.get("subject", ""), m.get("html", ""), m.get("text", "")))
    return 0


def cmd_jobs_import(args) -> int:
    """Import job listings/invites from alert threads already triaged (or one --thread). Never emails anyone."""
    from agentco.agents.email.gmail_client import GmailClient
    from agentco.jobs import store as jobs
    from agentco.jobs.model import source_of_host
    from email.utils import parseaddr
    store = Memory(config.DB_PATH)
    gmail = GmailClient()
    if args.thread:
        ids = [args.thread]
    else:
        ids = []
        for f in store.list_facts("email:thread:"):
            if not f["key"].endswith(":triage"):
                continue
            v = json.loads(f["value"])
            dom = parseaddr(v.get("from", ""))[1].rsplit("@", 1)[-1]
            if v.get("category") == "job_alert" or source_of_host(dom):
                ids.append(f["key"].split(":")[2])
        ids = ids[-args.limit:]
    if args.dry_run:
        print("DRY RUN: nothing is saved.\n")
    for tid in ids:
        r = jobs.import_thread(store, gmail, tid, force=args.force, dry_run=args.dry_run)
        print(f"{tid}: {r['kind']}, {r['listings']} found, {r['new']} new, {r.get('merged', 0)} duplicate(s) merged"
              + (" (already imported)" if r["skipped"] else "")
              + (f"  [{r['note']}]" if r["note"] else ""))
        for res in r.get("parsed") or []:
            _print_parse(res)
    return 0


def cmd_jobs_export_sample(args) -> int:
    """Save ONE real alert thread (raw HTML + text) into tests/fixtures_private/ (gitignored) for parser work."""
    from agentco.agents.email.gmail_client import GmailClient
    out = config.ROOT / "tests" / "fixtures_private" / f"thread_{args.thread}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(GmailClient().get_thread_html(args.thread), ensure_ascii=False, indent=1), "utf-8")
    print(f"Saved {out}\nThis folder is gitignored. It contains REAL email: never copy it into tests/fixtures/ "
          "without redacting (see README).")
    return 0


def cmd_jobs_backfill_dates(args) -> int:
    """Store the alert-email date for listings imported before dates were kept (reads Gmail, read-only)."""
    from agentco.agents.email.gmail_client import GmailClient
    from agentco.jobs import store as jobs
    r = jobs.backfill_alert_dates(Memory(config.DB_PATH), GmailClient(), limit_threads=args.limit)
    print(f"{r['threads']} alert thread(s) read, {r['filled']} listing date(s) filled, {r['failed']} unreadable")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="agentco")
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("auth", help="Run Gmail OAuth and print the account").set_defaults(fn=cmd_auth)
    t = sub.add_parser("triage", help="Triage inbox, draft replies (never sends)")
    t.add_argument("--limit", type=int, default=10, help="max NEW threads to process")
    t.add_argument("--dry-run", action="store_true", help="classify only; save nothing, draft nothing")
    t.add_argument("--query", default="in:inbox", help="Gmail search query")
    t.set_defaults(fn=cmd_triage)
    d = sub.add_parser("digest", help="Open tasks that need you, grouped")
    d.add_argument("--expand", action="store_true", help="list every thread inside each group")
    d.add_argument("--hide-overdue", action="store_true", help="hide items whose deadline has passed")
    d.set_defaults(fn=cmd_digest)
    a = sub.add_parser("audit", help="Show recent agent actions")
    a.add_argument("--limit", type=int, default=30)
    a.set_defaults(fn=cmd_audit)
    e = sub.add_parser("eval", help="Triage accuracy on a labeled CSV, plus the job-scoring cases")
    e.add_argument("--csv", default=str(config.ROOT / "eval" / "labeled_emails.csv"))
    e.add_argument("--jobs-only", action="store_true", help="only the job-scoring cases")
    e.add_argument("--skip-jobs", action="store_true", help="only the triage CSV")
    e.set_defaults(fn=cmd_eval)
    c = sub.add_parser("consistency", help="Re-triage eval emails N times (nothing saved); report flips")
    c.add_argument("--csv", default=str(config.ROOT / "eval" / "labeled_emails.csv"))
    c.add_argument("--runs", type=int, default=3)
    c.add_argument("--concurrency", type=int, default=4)
    c.set_defaults(fn=cmd_consistency)
    u = sub.add_parser("ui", help="Local web UI on 127.0.0.1 (opens your browser)")
    u.add_argument("--port", type=int, default=0, help="0 = pick a free port")
    u.add_argument("--no-browser", action="store_true")
    u.set_defaults(fn=cmd_ui)
    st = sub.add_parser("send-selftest", help="Send one harmless test email to your own second address")
    st.add_argument("--to", required=True, help="the single address to send the test to")
    st.add_argument("--confirm-address", dest="confirm_address", default="",
                    help="type the same address again to confirm it")
    st.set_defaults(fn=cmd_send_selftest)
    jp = sub.add_parser("jobs-parse-file", help="Parse a saved job-alert email and print the listings (saves nothing)")
    jp.add_argument("path")
    jp.add_argument("--sender", default="")
    jp.add_argument("--subject", default="")
    jp.set_defaults(fn=cmd_jobs_parse_file)
    ji = sub.add_parser("jobs-import", help="Import job listings from alert threads (parse only; no emails)")
    ji.add_argument("--thread", help="one Gmail thread id")
    ji.add_argument("--limit", type=int, default=20)
    ji.add_argument("--dry-run", action="store_true")
    ji.add_argument("--force", action="store_true", help="re-parse threads already imported")
    ji.set_defaults(fn=cmd_jobs_import)
    jb = sub.add_parser("jobs-backfill-dates", help="Fill in listing dates from their alert emails (read-only Gmail)")
    jb.add_argument("--limit", type=int, default=200)
    jb.set_defaults(fn=cmd_jobs_backfill_dates)
    je = sub.add_parser("jobs-export-sample", help="Save one real alert thread to tests/fixtures_private/ (gitignored)")
    je.add_argument("thread")
    je.set_defaults(fn=cmd_jobs_export_sample)
    sub.add_parser("net-check", help="Check Google is reachable (resolution, TCP, HTTPS)").set_defaults(fn=cmd_net_check)
    x = sub.add_parser("export-eval", help="Add real processed threads to the eval CSV (labels blank)")
    x.add_argument("--csv", default=str(config.ROOT / "eval" / "labeled_emails.csv"))
    x.add_argument("--limit", type=int, default=100)
    x.set_defaults(fn=cmd_export_eval)
    args = p.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")  # odd characters in subjects must not crash output
        except Exception:
            pass
    setup_logging(args.verbose)
    from agentco import net
    net.setup()          # scoped IPv4-only resolution for Google hosts (AGENTCO_FORCE_IPV4, default on)
    return args.fn(args)


if __name__ == "__main__":
    raise SystemExit(main())
