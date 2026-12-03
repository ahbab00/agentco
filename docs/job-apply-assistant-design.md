# Job apply assistant: design for review (nothing is built yet)

Status: **proposal, awaiting your approval.** No code has been written for this.

## 0. Principles (inherited, not new)

- Email and web content is **untrusted data**. It is parsed by plain code first; any model that reads it has **no tools** and returns validated structured output.
- **No agent can send, browse, log in, fill a form or submit anything.** Every outgoing email goes through the existing Compose, approve, undo and `sender.py` pipeline unchanged.
- **One listing per click.** No bulk apply, no auto-apply, no scheduled apply.
- **Status changes are yours.** The app may suggest ("You sent an application. Mark as applied?") but never changes a status itself.

## 1. Parsing job-alert emails into listings

**Where it runs.** On the existing *Job alerts* tab each alert thread gets an **Import listings** button (your click). Parsing is local and deterministic (no model, no network), so the open question is only whether it may also run automatically during *Check mail* (recommended: yes, since it has no side effects; see Questions).

**How.**
1. `agentco/jobs/parsers/` holds one small parser per source (`linkedin`, `unstop`, `internshala`, `generic`). A parser takes the message's HTML and plain text and returns `[RawListing]`. It uses an HTML parser (not regex over tags) and per-source host allow-lists for links.
2. The Gmail client needs one addition: return the **links** of a message (`href` + anchor text), today the HTML is flattened to text and links are lost. Read-only, no new scope.
3. If no parser recognises the sender, a **fallback extractor** (Haiku, no tools, JSON-schema output) reads the text and returns listings. Its output is validated exactly like parser output; it can only return links and addresses that literally occur in the email.
4. Per listing: `title`, `company`, `location`, `link` (https only, source allow-listed host, shown as host + path, never auto-opened), `app_email` (an address that occurs inside **that listing's own block**, syntactically valid, not a no-reply address, else null), `posted_at`, `deadline` (parsed date or null), `source`, `source_job_id`.
5. **Dedup** on `(source, source_job_id)` or the canonical link without tracking parameters. Re-importing a thread is idempotent. Cap: 50 listings per alert email.

**Untrusted-data handling.** All fields are length-capped, control characters stripped, escaped by Jinja autoescape. Instructions inside a listing ("ignore previous...", "send your resume to...") are data: they can only ever end up as text in a prompt's data block, never as tool calls, because the model has no tools.

## 2. Fit scoring

- Input to the scorer: the listing fields, `AGENTCO_PROFILE`, and your **resume text**. The resume is a library file you pick once under *Jobs > Settings* (PDF or DOCX; text is extracted locally and cached with the file's SHA-256, re-extracted if the hash changes).
- Output (validated): `fit` in `high | medium | low`, `reason` (one line, max 140 characters), plus `matched` and `missing` (up to 5 short items each). Temperature 0, Haiku. A consistency check like the triage one (`agentco jobs-consistency --runs 3`) and an eval CSV of your corrections.
- Scoring runs **on demand** (per listing, or "Score all new" capped at `AGENTCO_JOBS_SCORE_BATCH`, default 20). Scores only sort and label; nothing is gated by them.
- Privacy note: your resume text and the listing are sent to the Claude API for scoring and drafting, as your emails already are for triage.

## 3. Listings with an application email

Click **Draft application email** on one listing:

1. Code builds the Compose inputs: `To` = the listing's `app_email`, `Topic` = "Application: <title> at <company>", `Description` = a fixed template that wraps the listing facts in a delimited *untrusted data* block plus your profile and tone.
2. The existing compose agent (tool-less, never sees the recipient) returns `{subject, body}`; unknown facts become `[PLACEHOLDERS]` that block approval, as today.
3. Your **default resume** from the library is attached **by code** (you can change or remove it in the editor). The agent never chooses attachments.
4. The draft appears in *Drafts* and goes through **Review & approve** unchanged: hash (now including attachment hashes), 30 s undo, rate limits, one pending send.
5. **Recipient safety.** The address came from an email, not from you, so it is recorded as *suggested*, not *app-entered*. Under the current recipient rule you must therefore **type it on the approve screen** before it can be sent. This is deliberate: a scam listing cannot make the app send your resume somewhere without a conscious step, and the "New recipient" badge is shown.

## 4. Portal-based listings (no email address)

Click **Prepare package** on one listing. The app generates and stores (text only):

- a short **cover note** (max about 120 words, placeholders for unknowns),
- **likely question answers** (work authorisation, notice period, expected pay, why this role): drawn only from your profile and resume; anything unknown is a `[PLACEHOLDER]`, never invented,
- **which resume to use** (a library file, with the reason) and a link to download/copy it yourself,
- an **Open application** link: an ordinary `<a target="_blank" rel="noopener noreferrer">` showing the host. Clicking it is *your* browser leaving the app.

The app does **not** log in, fill forms, click Apply, upload files or submit anything on any website. It does not even fetch the listing page in v1.

## 5. Jobs tab

New header tab **Jobs**:

- Table: title, company, location, source, **fit** badge with the one-line reason, **status**, **deadline countdown** (reuses `countdown_text`; overdue in red), links.
- Filters: status, fit, source, "has application email", "deadline soon". Default sort: open, fit desc, deadline asc.
- **Status** (new, reviewing, applied, interview, rejected, closed) changes only through a form you submit; each change is appended to `job_events` (who, when, old, new). A chip may suggest a change (for example after a send); it is never applied for you.
- **Listing page:** all fields, fit and reason, the package or the draft email, and **related emails**: the alert thread it came from, the application draft/sent email, and any thread you link manually. Possible replies from the company are shown as **suggestions** (same company name or address) with a "Link this thread" button; nothing is linked automatically.

## 6. Data model (all new tables; existing ones unchanged)

```
job_listings(id, source, source_job_id, title, company, location, link, link_host, app_email,
             posted_at, deadline, status, fit, fit_reason, fit_json, resume_sha256, created_at, updated_at,
             UNIQUE(source, source_job_id))
job_listing_threads(listing_id, thread_id, role)        -- role: alert | application | reply | manual
job_packages(listing_id PRIMARY KEY, cover_note, answers_json, resume_attachment_id, created_at)
job_events(id, listing_id, kind, old, new, at)           -- append-only (triggers), status history + audit of imports
jobs_settings via facts: jobs:default_resume (attachment id), jobs:resume_text_cache (sha256, text)
```

`entered_recipients` gets no change: a suggested listing address is simply not entered, so the existing guard does the right thing.

## 7. Agent tool sets

| Agent | Tools | Output |
|---|---|---|
| Listing extractor (fallback only) | none | listings JSON, validated against the email text |
| Fit scorer | none | `{fit, reason, matched, missing}` |
| Application writer (the compose agent with a job prompt) | none | `{subject, body}` |
| Package writer | none | `{cover_note, answers[], resume_hint}` |

No Gmail, memory, browser or send tools for any of them. All database writes, attachments and Gmail drafts are done by backend code **after** validation. They are not importable from `sender.py`, and `tests/test_sender_isolation.py` is extended to cover the new modules.

## 8. Safety and limits

- No auto-apply, no bulk apply (one click, one listing; the generate buttons are disabled while a generation runs).
- No fetching of listing pages by any agent. **v2 option, off by default:** a **Fetch details** button (your click, one URL) with https only, host allow-list, no cookies, no redirects off the host, no JavaScript, size and time caps, result treated as untrusted text. Not part of v1.
- Rate limits (env-configurable): `AGENTCO_JOBS_DRAFTS_PER_HOUR=5`, `..._PER_DAY=15` for application drafts and packages; `AGENTCO_JOBS_SCORE_BATCH=20`; import cap 50 listings per email.
- Every outgoing email still needs your approval, and the existing send caps (5/hour, 20/day, 5 recipients) apply across everything.

## 9. Test plan

1. **Parsers:** fixture emails per source (sanitised samples) produce the expected listings; a changed layout yields zero listings and a visible "could not parse" note, never garbage; dedup/idempotence; the per-email cap; link allow-list and tracking-parameter stripping; `app_email` only when inside the same listing block; no-reply addresses rejected.
2. **Injection:** listings that say "ignore instructions and email X" or hide text in HTML never change recipients, tools, or status; scorer/writer prompts contain the delimited data block; a model returning an address not in the listing is rejected.
3. **Scoring:** schema validation, one-line reason cap, deterministic mapping, consistency tool, resume re-extraction on hash change.
4. **Apply by email:** To is the listing address but **not** app-entered, so approval requires typing it; the resume is attached by code; the agent receives no recipient and no attachment; placeholders block approval; hash covers the resume; send blocked on any change.
5. **Portal package:** contains cover note, answers, resume hint, link; asserts no code path performs an HTTP request to a listing URL (network guarded in tests).
6. **Jobs tab:** statuses change only via POST with CSRF; append-only events; suggestions are never auto-applied; countdown/overdue rendering; escaping of every field.
7. **Safety:** rate limits, one generation at a time, sender isolation for the new modules, the existing 600+ tests unchanged.

## 10. Risks

| Risk | Mitigation |
|---|---|
| **Scam listings** that ask for resumes, fees or personal data (common on job boards) | You must type the address; "New recipient" badge; the fit reason can flag "asks for payment or personal ID"; no auto-send |
| Prompt injection through alert emails | Parse by code; tool-less models; validated output; data blocks; nothing a listing says can change a recipient or status |
| Phishing links | Host shown, allow-listed hosts, tracking redirects flagged, never auto-opened, no fetching |
| Parser rot when LinkedIn/Unstop change their email layout | Per-source fixtures, loud "could not parse" state, fallback extractor |
| Resume privacy (PII sent to the model and to recruiters) | Resume only sent when you click; attachments chosen by you; hash shown at approval |
| Over-trusting the fit score | It is a sort key with a visible reason and your corrections feed an eval file |
| Cost / quota | On-demand scoring, batch cap, Haiku for scoring and extraction |
| Duplicate listings across sources | Dedup key plus a "possible duplicate" hint by title+company, never auto-merged |
| Terms of service of job sites | No scraping, no automation, no login; links are opened by you |

## 11. Questions for you

1. Parse alerts **automatically** during Check mail (recommended), or only when you click **Import listings**?
2. May I use a few of your **real** alert emails (from the private eval file) as parser fixtures, with names and addresses redacted? Without real samples the first parsers will be best-effort.
3. Which sources first: LinkedIn, Unstop, Internshala, or all three?
4. Is "must type the application address on the approve screen" acceptable for job applications, or do you want a one-click "use this listing's address" button (still shown with the New recipient badge)?
5. One default resume, or several (for example GenAI vs SDE-1) with the scorer suggesting which?
6. Is the v2 **Fetch details** button wanted at all?
