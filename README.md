# agentco

A local-first email and job-alert assistant. It triages your Gmail, turns job-alert emails into a ranked list, scores each listing against your own profile, and drafts an honest apply package. **Nothing is sent or submitted without your explicit approval.**

## What it does
- Reads Gmail (read-only + compose scopes) and triages mail into needs-you / FYI / noise.
- Drafts replies and new emails for you to review, edit and approve.
- Parses LinkedIn, Unstop and Internshala job alerts, removes duplicates, marks stale listings, and ranks by freshness and fit.
- Scores fit with a model plus a rule layer on top (level, location, stack), and shows the reason.
- Writes an apply package per job: resume pick, short cover note, answers, and a LinkedIn note. Claims are checked in code against your profile (no invented skills or years).
- Tracks status (New, Applied, Closed) and follow-ups.
- Outreach (agent 2): for a listing, writes a short honest email and LinkedIn note to a recruiter or hiring manager you
  added yourself. The email becomes a Gmail draft you approve like any other; the LinkedIn note is copied by you.
  One follow-up at most, never two first messages to one person within 7 days, 10 outreach emails a day.

## Safety design
- The app never opens, fills in or submits a job application. Links are plain links.
- Email sending is **off by default** (dry run). Turning it on is timed and expires on its own.
- Every send needs an approved draft whose content hash still matches, then a 30-second countdown with Undo. One send attempt only, and only one module (`agentco/sender.py`) may call the send API.
- The UI binds to 127.0.0.1 with a launch token, CSRF protection and an Origin check.
- Email and job text is treated as untrusted data. There are prompt-injection tests.

## Tech
Python 3.12, SQLite, FastAPI + Jinja2 + htmx, Gmail API, Claude Agent SDK (Haiku for triage and scoring, Sonnet for drafting).

## Setup (Windows, PowerShell)
```powershell
git clone https://github.com/ahbab00/agentco.git
cd agentco
python -m venv .venv
.\.venv\Scripts\python -m pip install -e ".[dev]"
copy .env.example .env
copy profile.example.md profile.md    # then describe yourself in profile.md
```
**Claude auth:** set `ANTHROPIC_API_KEY` in `.env`, or run `claude` once and sign in.

**Gmail (one time):** create a Google Cloud project, enable the Gmail API, set up the OAuth consent screen (External, add yourself as a test user), create a Desktop-app OAuth client, save the JSON as `credentials.json`, then run `.\.venv\Scripts\agentco auth`.

## Run
```powershell
.\.venv\Scripts\agentco ui
```
Click **Check mail**, then **Score listings** on the Jobs page.

## Other commands
```powershell
.\.venv\Scripts\agentco triage --dry-run --limit 5   # classify only, saves nothing
.\.venv\Scripts\agentco digest                       # open tasks
.\.venv\Scripts\agentco eval --jobs-only             # job scoring and package eval
.\.venv\Scripts\python -m pytest                     # tests
```

## Known limits
- Needs a Claude login (Agent SDK) or an API key.
- The Gmail OAuth app runs in Testing mode, so the token expires every 7 days (`agentco auth`).
- Some alert layouts and tracking-redirect alerts are not imported, by design.
- Fit scoring is a suggestion from your profile, not a guarantee. The apply package's tech check only knows a fixed technology list.
- Built and tested on Windows with Python 3.12. Single user, local only.

## More
Full technical notes: [docs/DETAILS.md](docs/DETAILS.md)
