"""Central configuration. Everything overridable via environment / .env."""
from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")

DATA_DIR = ROOT / "data"
DB_PATH = Path(os.getenv("AGENTCO_DB", DATA_DIR / "agentco.db"))
LOG_PATH = DATA_DIR / "agentco.log.jsonl"

GMAIL_CREDENTIALS = Path(os.getenv("GMAIL_CREDENTIALS", ROOT / "credentials.json"))
GMAIL_TOKEN = Path(os.getenv("GMAIL_TOKEN", ROOT / "token.json"))
# gmail.compose is the narrowest scope that allows creating drafts. It also
# technically permits sending, which is why NO send function exists anywhere in
# this codebase (enforced by tests/test_no_send.py).
GMAIL_SCOPES = [
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/gmail.compose",
]

TRIAGE_MODEL = os.getenv("AGENTCO_TRIAGE_MODEL", "claude-haiku-5-5")
DRAFT_MODEL = os.getenv("AGENTCO_DRAFT_MODEL", "claude-sonnet-5-5")

# Safety cap on emails fed to the model per thread
MAX_BODY_CHARS = 4000
MAX_MESSAGES_PER_THREAD = 3

# Who the owner is / what they want. Used for the `relevance` field in triage.
PROFILE = os.getenv(
    "AGENTCO_PROFILE",
    "Targets: Generative AI / machine learning roles, and SDE-1 (software development engineer) "
    "roles. Wants both internships and full-time positions.",
)

# Approval-gated sending (Stage B: the sender is a dry-run stub)
SEND_DELAY_SECONDS = float(os.getenv("AGENTCO_SEND_DELAY", "30"))

# PRIVATE eval file (real email text; gitignored). Never write corrections to the *.example.csv.
EVAL_PRIVATE_CSV = ROOT / "eval" / "labeled_emails.csv"

# Real sending (Stage C). OFF unless AGENTCO_ENABLE_SEND=1 is set in the environment / .env.
MAX_RECIPIENTS = int(os.getenv("AGENTCO_MAX_RECIPIENTS", "5"))
MAX_SENDS_PER_HOUR = int(os.getenv("AGENTCO_MAX_SENDS_PER_HOUR", "5"))
MAX_SENDS_PER_DAY = int(os.getenv("AGENTCO_MAX_SENDS_PER_DAY", "20"))

# Reply workflow
TONE = os.getenv("AGENTCO_TONE", "polite, concise, professional, plain English")
CHECK_MAIL_LIMIT = int(os.getenv("AGENTCO_CHECK_LIMIT", "15"))      # max NEW threads per Check mail run
CHECK_MAIL_QUERY = os.getenv("AGENTCO_CHECK_QUERY", "in:inbox")
AUTO_CHECK_MINUTES = int(os.getenv("AGENTCO_AUTO_CHECK_MINUTES", "0"))   # 0 = off (default)

# Compose (new emails written from a topic + description)
COMPOSE_MAX_PER_HOUR = int(os.getenv("AGENTCO_MAX_COMPOSE_PER_HOUR", "10"))   # generations per hour


# ---- outbound network behaviour for Google (Gmail API + OAuth token refresh) ----------------------
def env_flag(name: str, default: bool) -> bool:
    """AGENTCO_X=1/true/yes/on -> True; 0/false/no/off -> False; unset or empty -> default."""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() not in ("0", "false", "no", "off")


FORCE_IPV4 = env_flag("AGENTCO_FORCE_IPV4", True)             # default ON: Google hosts resolve to IPv4 only
HTTP_TIMEOUT = float(os.getenv("AGENTCO_HTTP_TIMEOUT", "30"))  # seconds, Gmail HTTP client and token refresh
READ_RETRIES = int(os.getenv("AGENTCO_READ_RETRIES", "2"))     # extra attempts for READ-ONLY Gmail calls


# Recipient confirmation. Default (off): recipients you entered through the app need no typing;
# anything else must be a thread participant, you, a confirmed contact, or typed. Set to 1 to ignore
# the app-entered list and always require typing every address that is not a thread participant /
# you / a confirmed contact (the strict, original behaviour).
REQUIRE_TYPED_CONFIRM = env_flag("AGENTCO_REQUIRE_TYPED_CONFIRM", False)

# Attachment library: uploaded files live here (gitignored). Override with AGENTCO_ATTACH_DIR.
ATTACH_DIR = Path(os.getenv("AGENTCO_ATTACH_DIR", ROOT / "attachments"))

# Check mail: overall time limit for one run (seconds). It ends with a clear error instead of an endless spinner.
CHECK_MAIL_TIMEOUT = float(os.getenv("AGENTCO_CHECK_TIMEOUT", "300"))

# Job scoring (Stage 3): your profile file (gitignored) and the model (Haiku, no tools)
PROFILE_FILE = Path(os.getenv("AGENTCO_PROFILE_FILE", ROOT / "profile.md"))
JOBS_SCORE_MODEL = os.getenv("AGENTCO_JOBS_SCORE_MODEL", TRIAGE_MODEL)
JOBS_SCORE_BATCH = int(os.getenv("AGENTCO_JOBS_SCORE_BATCH", "60"))     # listings scored per click

# Apply package (Stage 4): Sonnet writes the text; a follow-up is suggested this many days after you applied
JOBS_PACKAGE_MODEL = os.getenv("AGENTCO_JOBS_PACKAGE_MODEL", DRAFT_MODEL)
FOLLOW_UP_DAYS = int(os.getenv("AGENTCO_FOLLOW_UP_DAYS", "7"))

# Outreach (agent 2): Sonnet writes the note; never two first messages to one person within GAP days; at most
# MAX_PER_DAY outreach email drafts in 24 hours; one follow-up per person after FOLLOW_UP_DAYS without a reply
OUTREACH_MODEL = os.getenv("AGENTCO_OUTREACH_MODEL", DRAFT_MODEL)
OUTREACH_GAP_DAYS = int(os.getenv("AGENTCO_OUTREACH_GAP_DAYS", "7"))
OUTREACH_MAX_PER_DAY = int(os.getenv("AGENTCO_OUTREACH_MAX_PER_DAY", "10"))

# Freshness: listings whose alert is older than this many days show "may be closed" and sort after fresh ones
JOBS_STALE_DAYS = int(os.getenv("AGENTCO_JOBS_STALE_DAYS", "7"))
