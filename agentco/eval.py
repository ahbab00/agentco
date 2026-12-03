"""Triage accuracy eval over a labeled CSV. No Gmail needed.

CSV columns: id, from, subject, body, label, action_type, last_from_me, predicted_label, predicted_action_type
`label` must be a category; `action_type` (optional) is scored only for needs_you rows.
Rows with a blank `label` are skipped (unconfirmed). predicted_* columns are ignored.
"""
from __future__ import annotations

import asyncio
import csv
import json
from collections import Counter
from pathlib import Path

from agentco.agents.email.agent import classify
from agentco.agents.email.triage_model import ACTION_TYPES, CATEGORIES


def load_rows(path: Path) -> list[dict]:
    with path.open(newline="", encoding="utf-8") as f:
        rows = [r for r in csv.DictReader(f) if (r.get("label") or "").strip()]
    bad = [r for r in rows if r["label"].strip() not in CATEGORIES]
    if bad:
        raise SystemExit(f"Invalid labels {sorted({r['label'] for r in bad})}; use {CATEGORIES}")
    return rows


def _as_thread(r: dict) -> dict:
    return {"subject": r["subject"],
            "last_from_me": (r.get("last_from_me") or "no").strip().lower() == "yes",
            "messages": [{"from": r["from"], "date": "", "body": r["body"],
                          "bulk_signals": [x for x in (r.get("bulk_signals") or "").split("|") if x]}]}


FIELDS = ["id", "from", "subject", "body", "label", "action_type", "last_from_me",
          "predicted_label", "predicted_action_type", "bulk_signals", "tag"]


def score_actions(rows: list[dict], preds: list[dict]) -> tuple[int, int]:
    pairs = [(r["action_type"].strip(), p.get("action_type")) for r, p in zip(rows, preds)
             if (r.get("action_type") or "").strip() and r["label"].strip() == "needs_you"]
    return sum(1 for a, b in pairs if a == b), len(pairs)


def score(rows: list[dict], predictions: list[str]) -> dict:
    correct = sum(1 for r, p in zip(rows, predictions) if r["label"].strip() == p)
    confusion = Counter((r["label"].strip(), p) for r, p in zip(rows, predictions))
    return {"total": len(rows), "correct": correct,
            "accuracy": correct / len(rows) if rows else 0.0, "confusion": confusion}


async def _predict(rows: list[dict]) -> list[dict]:
    preds = []
    for r in rows:
        try:
            preds.append(await classify(_as_thread(r)))
        except Exception as e:
            print(f"  ! {r.get('id')}: {e}")
            preds.append({"category": "ERROR", "action_type": "ERROR"})
    return preds


def run_eval(path: Path) -> int:
    rows = load_rows(path)
    if not rows:
        print("No labeled rows found.")
        return 1
    full = asyncio.run(_predict(rows))
    preds = [p["category"] for p in full]
    s = score(rows, preds)
    print(f"\nTriage accuracy: {s['correct']}/{s['total']} = {s['accuracy']:.1%}")
    ok, n = score_actions(rows, full)
    if n:
        print(f"Action-type accuracy (needs_you rows): {ok}/{n} = {ok / n:.1%}")
        for r, p in zip(rows, full):
            a = (r.get("action_type") or "").strip()
            if a and r["label"].strip() == "needs_you" and a != p.get("action_type"):
                print(f"  ACTION MISS id={r.get('id')} label={a} predicted={p.get('action_type')}")
    print()
    wrong = [(r, p) for r, p in zip(rows, preds) if r["label"].strip() != p]
    for r, p in wrong:
        print(f"  MISS id={r.get('id')} label={r['label'].strip()} predicted={p} | {r['subject'][:60]}")
    print("\nConfusion (label -> predicted):")
    for (lab, pred), n in sorted(s["confusion"].items()):
        print(f"  {lab:18} -> {pred:18} {n}")
    return 0


def export_processed(store, gmail, path: Path, limit: int = 100) -> int:
    """Append real processed threads to the CSV with predictions filled in and `label` BLANK,
    so you confirm labels by hand (pre-filling them would make the eval circular)."""
    existing: list[dict] = []
    if path.exists():
        with path.open(newline="", encoding="utf-8") as f:
            existing = [r for r in csv.DictReader(f) if (r.get("id") or "").strip().isdigit()
                        or (r.get("label") or "").strip() or (r.get("predicted_label") or "").strip()]
    seen = {r["id"] for r in existing}
    added = 0
    for fact in store.list_facts("email:thread:"):
        if not fact["key"].endswith(":triage") or added >= limit:
            continue
        tid = fact["key"].split(":")[2]
        if tid in seen:
            continue
        tri = json.loads(fact["value"])
        from agentco.agents.email.triage_model import normalize_triage
        tri = normalize_triage(tri)
        try:
            th = gmail.get_thread(tid)
        except Exception as e:
            print(f"  ! {tid}: {e}")
            continue
        last = th["messages"][-1]
        existing.append({"id": tid, "from": last["from"], "subject": th["subject"],
                         "body": last["body"][:1500], "label": "", "action_type": "",
                         "last_from_me": "yes" if th["last_from_me"] else "no",
                         "predicted_label": tri["category"],
                         "predicted_action_type": tri["action_type"],
                         "bulk_signals": "|".join(last.get("bulk_signals", []))})
        added += 1
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS, extrasaction="ignore")
        w.writeheader()
        for r in existing:
            w.writerow({k: r.get(k, "") for k in FIELDS})
    return added


def load_all_rows(path: Path) -> list[dict]:
    """Every row with a body, labeled or not (for consistency checks)."""
    with path.open(newline="", encoding="utf-8") as f:
        return [r for r in csv.DictReader(f) if (r.get("body") or "").strip()]


async def consistency_runs(rows: list[dict], runs: int, classify_fn=None,
                           concurrency: int = 4) -> dict[str, list[list[tuple]]]:
    """Classify every row `runs` times (nothing saved). Returns {id: [[(category, action_type)...]]}."""
    classify_fn = classify_fn or classify
    sem = asyncio.Semaphore(concurrency)

    async def one(r):
        async with sem:
            try:
                out = await classify_fn(_as_thread(r))
                return (out["category"], out["action_type"])
            except Exception:
                return ("ERROR", "ERROR")

    results = {}
    for r in rows:
        results[r["id"]] = []
    tasks = [(r["id"], asyncio.create_task(one(r))) for _ in range(runs) for r in rows]
    for rid, t in tasks:
        results[rid].append(await t)
    return results


def find_flips(rows: list[dict], results: dict) -> list[dict]:
    """Rows whose category changed between runs (action_type changes reported separately)."""
    flips = []
    for r in rows:
        runs = results[r["id"]]
        cats = [c for c, _ in runs]
        acts = [a for _, a in runs]
        if len(set(cats)) > 1 or len(set(acts)) > 1:
            flips.append({"id": r["id"], "subject": r["subject"], "label": (r.get("label") or "").strip(),
                          "categories": cats, "actions": acts,
                          "category_flip": len(set(cats)) > 1})
    return flips


def run_consistency(path: Path, runs: int, concurrency: int = 4) -> int:
    rows = load_all_rows(path)
    if not rows:
        print("No rows with a body found.")
        return 1
    print(f"Re-triaging {len(rows)} email(s) x {runs} runs (nothing is saved)...")
    results = asyncio.run(consistency_runs(rows, runs, concurrency=concurrency))
    flips = find_flips(rows, results)
    stable = len(rows) - len(flips)
    print(f"Stable across {runs} runs: {stable}/{len(rows)}")
    for f in flips:
        kind = "CATEGORY CHANGED" if f["category_flip"] else "action_type changed"
        lab = f" (your label: {f['label']})" if f["label"] else ""
        print(f"  {kind} id={f['id']}{lab} | {f['subject'][:60]}")
        print(f"      categories: {' / '.join(f['categories'])}")
        if len(set(f["actions"])) > 1:
            print(f"      actions:    {' / '.join(f['actions'])}")
    return 0


def upsert_correction(path: Path, *, thread_id: str, sender: str, subject: str, body: str,
                      label: str, predicted_label: str, predicted_action_type: str = "",
                      last_from_me: bool = False, bulk_signals: list[str] | None = None) -> str:
    """Save a human correction as a labeled row in the PRIVATE eval CSV (never the example file).
    Returns 'added' or 'updated'."""
    path = Path(path)
    if label not in CATEGORIES:
        raise ValueError(f"unknown category {label!r}")
    if path.name.endswith(".example.csv"):
        raise ValueError("refusing to write real email text into an example file")
    rows: list[dict] = []
    if path.exists():
        with path.open(newline="", encoding="utf-8") as f:
            rows = list(csv.DictReader(f))
    new = {"id": thread_id, "from": sender, "subject": subject, "body": body[:1500], "label": label,
           "action_type": "", "last_from_me": "yes" if last_from_me else "no",
           "predicted_label": predicted_label, "predicted_action_type": predicted_action_type,
           "bulk_signals": "|".join(bulk_signals or []), "tag": "correction"}
    for r in rows:
        if r.get("id") == thread_id:
            r.update({"label": label, "tag": "correction"})
            result = "updated"
            break
    else:
        rows.append(new)
        result = "added"
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with tmp.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k, "") for k in FIELDS})
    tmp.replace(path)
    return result
