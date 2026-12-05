"""Honesty checks shared by every text the app writes on your behalf (apply package, outreach).

Nothing here trusts the model:
  * a technology / tool from a known vocabulary may only appear if it is in your profile's skills;
  * every item the writer lists in "claims" must appear in your profile, as whole words;
  * "N years" of experience may only appear if your profile says it.
"Your profile" means profile.md WITHOUT its "Score HIGH" / "Score LOW" sections: those describe roles you want, not
skills you have.
"""
from __future__ import annotations

import re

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


def claim_in_profile(claim: str, profile_text: str) -> bool:
    """Every piece of a claim ("TensorFlow/Keras", "Pandas and NumPy") appears in the profile as whole words."""
    flat = " ".join(skills_text(profile_text).split()).lower()
    c = " ".join((claim or "").split())
    pieces = [p.strip(" ()") for p in re.split(r"\s*(?:/|,|\band\b|&|\+)\s*", c) if p.strip(" ()")]
    return bool(c) and all(re.search(r"(?<!\w)" + re.escape(p.lower()) + r"(?!\w)", flat) for p in pieces)


def problems(text: str, claims: list[str], profile_text: str) -> list[str]:
    """Everything in `text` / `claims` that your profile does not support. Empty list = honest."""
    skills = skills_text(profile_text)
    out = []
    for term in SKILL_TERMS:
        if _term_rx(term).search(text) and not _in_profile(term, skills):
            out.append(f"mentions {term}, which is not in your profile")
    for c in claims:
        c = " ".join(c.split())
        if c and not claim_in_profile(c, skills):
            out.append(f"claims {c!r}, which is not in your profile")
    for m in set(_YEARS.findall(text)):
        if " ".join(m.split()).lower() not in skills.lower():
            out.append(f"claims {m.strip()!r} of experience, which your profile does not say")
    return out
