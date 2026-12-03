"""Backend of the apply package: checks every generated text before it is shown, stores it, regenerates on request.

Honesty checks (in code, not trusted to the model):
  * a technology / tool from a known vocabulary may only appear if it appears in your profile.md;
  * every item the writer lists in "claims" must appear in your profile;
  * "N years" of experience may only appear if your profile says it;
  * lengths: cover note 120-180 words, each answer 60-100 words, LinkedIn note at most 300 characters;
  * the resume must be one of your Attachments labels.
A package that fails is never shown as if it were fine: the writer gets one more try with the failed checks, then the
problems are reported and nothing is stored.
"""
from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timezone

from agentco import config
from agentco.memory.store import Memory

log = logging.getLogger("agentco.jobs.package")

PARTS = {"cover_note": "Cover note", "why_role": "Why this role?", "why_hire": "Why should we hire you?",
         "linkedin_note": "LinkedIn note to a recruiter"}
WORDS = {"cover_note": (120, 180), "why_role": (60, 100), "why_hire": (60, 100)}
LINKEDIN_MAX = 300

# Technologies a job description often asks for. If one shows up in the generated text it must be in your profile.
SKILL_TERMS = [
    "Kubernetes", "K8s", "Docker", "Terraform", "Ansible", "Jenkins", "AWS", "Azure", "GCP", "Google Cloud", "Java",
    "Spring Boot", "Kotlin", "Scala", "Golang", "Rust", "C++", "C#", ".NET", "Ruby", "Rails", "PHP", "Laravel",
    "Objective-C", "React", "Angular", "Vue.js", "Node.js", "NodeJS", "Express.js", "Django", "Flask", "Next.js",
    "TypeScript", "MongoDB", "PostgreSQL", "Postgres", "MySQL", "Redis", "Kafka", "RabbitMQ", "Apache Spark", "PySpark", "Hadoop",
    "Airflow", "Snowflake", "Databricks", "Tableau", "Power BI", "Looker", "MS Excel", "Microsoft Excel", "PyTorch", "JAX", "Hugging Face",
    "LangChain", "LlamaIndex", "Pinecone", "Weaviate", "Milvus", "FAISS", "Chroma", "MLflow", "Kubeflow", "SageMaker",
    "Vertex AI", "OpenCV", "YOLO", "BERT", "GraphQL", "Microservices", "Selenium", "Figma", "Salesforce", "SAP",
    "Elasticsearch", "Linux", "Bash", "R language", "MATLAB", "Fine-tuning", "LoRA", "RLHF", "CUDA",
]
_YEARS = re.compile(r"\b\d+\s*\+?\s*(?:years?|yrs?)\b", re.I)


def _term_rx(term: str) -> re.Pattern:
    return re.compile(r"(?<![\w.+#-])" + re.escape(term) + r"(?![\w+#])", re.I)


def _in_profile(term: str, profile_text: str) -> bool:
    return bool(_term_rx(term).search(profile_text))


def word_count(text: str) -> int:
    return len(re.findall(r"[^\s]+", text or ""))


def skills_text(profile_text: str) -> str:
    """The profile WITHOUT its "Score HIGH" / "Score LOW" sections: those describe roles you want, not skills you have
    (a profile that wants "ML roles using TensorFlow/PyTorch" does not say you know PyTorch)."""
    return re.sub(r"(?ims)^#+\s*score\b.*?(?=^#+\s|\Z)", "", profile_text)


def check(out, profile_text: str, tags: list[str]) -> tuple[dict | None, list[str]]:
    """-> (clean package, []) or (None, problems)."""
    profile_text = skills_text(profile_text)
    keys ={"resume_tag", "cover_note", "why_role", "why_hire", "linkedin_note", "claims"}
    if not isinstance(out, dict) or set(out) != keys:
        return None, ["the answer did not have exactly the expected fields"]
    if not all(isinstance(out[k], str) for k in keys - {"claims"}) or not isinstance(out["claims"], list) \
            or not all(isinstance(c, str) for c in out["claims"]):
        return None, ["the answer had fields of the wrong type"]
    problems = []
    pkg = {k: out[k].replace("\r\n", "\n").strip() for k in PARTS}
    for k, (lo, hi) in WORDS.items():
        n = word_count(pkg[k])
        if not lo <= n <= hi:
            problems.append(f"{PARTS[k]} has {n} words; it must have {lo} to {hi}")
    if not pkg["linkedin_note"] or len(pkg["linkedin_note"]) > LINKEDIN_MAX:
        problems.append(f"the LinkedIn note has {len(pkg['linkedin_note'])} characters; it must have 1 to {LINKEDIN_MAX}")
    by_lower = {t.lower(): t for t in tags}
    tag = out["resume_tag"].strip()
    if tags:
        if tag.lower() not in by_lower:
            problems.append(f"the resume {tag!r} is not one of your Attachments labels")
        tag = by_lower.get(tag.lower(), tag)
    else:
        tag = ""
    text = "\n".join(pkg.values())
    for term in SKILL_TERMS:
        if _term_rx(term).search(text) and not _in_profile(term, profile_text):
            problems.append(f"mentions {term}, which is not in your profile")
    flat = " ".join(profile_text.split()).lower()
    for c in out["claims"]:
        c = " ".join(c.split())
        pieces = [p.strip(" ()") for p in re.split(r"\s*(?:/|,|\band\b|&|\+)\s*", c) if p.strip(" ()")]
        if c and not all(re.search(r"(?<!\w)" + re.escape(p.lower()) + r"(?!\w)", flat) for p in pieces):
            problems.append(f"claims {c!r}, which is not in your profile")
    for m in set(_YEARS.findall(text)):
        if " ".join(m.split()).lower() not in profile_text.lower():
            problems.append(f"claims {m.strip()!r} of experience, which your profile does not say")
    if problems:
        return None, sorted(set(problems))
    return {**pkg, "resume_tag": tag, "claims": [" ".join(c.split()) for c in out["claims"] if c.strip()]}, []


async def generate(writer, profile: dict, listing_view: dict, tags: list[str], tries: int = 2) -> tuple[dict | None, list[str]]:
    """Ask the writer; on failed checks ask once more, telling it what failed. Login / network errors are raised."""
    feedback: list[str] | None = None
    problems: list[str] = []
    for _ in range(tries):
        res = await writer(profile["text"], listing_view, tags, feedback)
        if res.get("is_error") or not res.get("structured"):
            problems = ["the writer did not return a usable answer"]
        else:
            pkg, problems = check(res["structured"], profile["text"], tags)
            if pkg:
                return pkg, []
        feedback = problems
    return None, problems


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def get(store: Memory, listing_id: int) -> dict | None:
    row = store.conn.execute("SELECT * FROM job_packages WHERE listing_id=?", (listing_id,)).fetchone()
    if not row:
        return None
    return {**json.loads(row["data_json"]), "model": row["model"], "updated_at": row["updated_at"]}


def save(store: Memory, listing_id: int, pkg: dict, part: str | None = None) -> dict:
    """Store a checked package. With `part`, only that piece replaces the stored one (Regenerate on one box)."""
    current = get(store, listing_id)
    if part and current:
        data = {**{k: current[k] for k in (*PARTS, "resume_tag", "claims")}, part: pkg[part]}
        data["claims"] = sorted(set(current.get("claims", [])) | set(pkg.get("claims", [])))
    else:
        data = {k: pkg[k] for k in (*PARTS, "resume_tag", "claims")}
    now = _now()
    store.conn.execute("INSERT INTO job_packages(listing_id,data_json,model,created_at,updated_at) VALUES (?,?,?,?,?) "
                       "ON CONFLICT(listing_id) DO UPDATE SET data_json=excluded.data_json, model=excluded.model, "
                       "updated_at=excluded.updated_at", (listing_id, json.dumps(data), config.JOBS_PACKAGE_MODEL, now, now))
    store.conn.commit()
    store.audit("jobs", "package", {"listing_id": listing_id, "part": part or "all"}, "apply package written (not sent anywhere)")
    return data
