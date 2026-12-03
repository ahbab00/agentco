"""The attachment library: files the OWNER uploads once and later attaches to emails.

UI side only. Agents must never import this module (tests/test_sender_isolation.py enforces it), so
no agent can pick, add or remove an attachment.

Validation is by CONTENT (magic bytes), not by file name: a file is accepted only if its extension is on
the allow-list AND its bytes really are that type. Executables, scripts, archives and HTML are never
accepted, whatever they are called. The stored name is the SHA-256, so nothing a user types ever becomes
part of a path.
"""
from __future__ import annotations

import hashlib
import io
import os
import re
import zipfile
from datetime import datetime, timezone

from agentco import config
from agentco.drafts import ALLOWED_EXT, MAX_ATTACH_FILE, MAX_ATTACH_TOTAL, AttachmentData
from agentco.memory.store import Memory

MAX_LABEL = 60
MAX_NAME = 100
_BAD_NAME_CHARS = re.compile(r"[^\w .,()+&'@\[\]-]", re.UNICODE)


class AttachmentError(Exception):
    """The message is safe to show (it is escaped by the template)."""


# ---- names ---------------------------------------------------------------------------------------
def clean_filename(raw: str) -> str:
    """'C:\\fakepath\\My Resume.pdf' -> 'My Resume.pdf'. A traversal attempt ('..' segments), a NUL, or a
    name with nothing left is refused; directory parts are dropped; odd characters become '_'."""
    raw = raw or ""
    if "\0" in raw:
        raise AttachmentError("The file name is not valid.")
    parts = raw.replace("\\", "/").split("/")
    if any(p.strip() == ".." for p in parts):
        raise AttachmentError("The file name is not valid (it contains a path).")
    name = parts[-1]
    name = "".join(ch for ch in name if ch.isprintable())
    name = _BAD_NAME_CHARS.sub("_", name).strip(" .")
    if not name or "." not in name:
        raise AttachmentError("The file needs a name with an extension, such as resume.pdf.")
    stem, _, ext = name.rpartition(".")
    if len(name) > MAX_NAME:
        name = stem[: MAX_NAME - len(ext) - 1] + "." + ext
    return name


# ---- content sniffing -------------------------------------------------------------------------------
_HTMLISH = (b"<!doctype", b"<html", b"<script", b"<?php", b"<svg", b"<?xml", b"<head", b"<body", b"#!")


def _is_text(data: bytes) -> bool:
    if b"\0" in data:
        return False
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return False
    head = data[:512].lstrip().lower()
    return not head.startswith(_HTMLISH)


def sniff(data: bytes) -> str:
    """What these bytes really are: pdf, png, jpg, doc, docx, zip, exe, elf, text or unknown."""
    if data.startswith(b"%PDF-"):
        return "pdf"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if data.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
        return "doc"
    if data.startswith(b"MZ"):
        return "exe"
    if data.startswith(b"\x7fELF") or data[:4] in (b"\xcf\xfa\xed\xfe", b"\xfe\xed\xfa\xcf", b"\xca\xfe\xba\xbe"):
        return "elf"
    if data.startswith((b"PK\x03\x04", b"PK\x05\x06")):
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                names = {i.filename for i in z.infolist()}
                if sum(i.file_size for i in z.infolist()) > 200 * 1024 * 1024:
                    return "zip"                                         # decompression bomb
        except zipfile.BadZipFile:
            return "zip"
        if {"[Content_Types].xml", "word/document.xml"} <= names and not any(
                n.lower().endswith("vbaproject.bin") for n in names):
            return "docx"
        return "zip"
    if _is_text(data):
        return "txt"
    return "unknown"


def validate(filename: str, data: bytes) -> tuple[str, str, str]:
    """-> (clean name, extension, mime). Raises AttachmentError with a reason that is safe to show."""
    name = clean_filename(filename)
    ext = name.rsplit(".", 1)[-1].lower()
    if ext == "jpeg":
        ext = "jpg"
    if ext not in ALLOWED_EXT:
        raise AttachmentError(f"This file type is not allowed. Allowed: {', '.join(sorted(ALLOWED_EXT))}.")
    if not data:
        raise AttachmentError("The file is empty.")
    if len(data) > MAX_ATTACH_FILE:
        raise AttachmentError(f"The file is larger than {MAX_ATTACH_FILE // (1024 * 1024)} MB.")
    kind = sniff(data)
    if kind != ext:
        raise AttachmentError(
            f"The file's contents do not match its .{ext} name"
            + (f" (it looks like {kind})" if kind in ("pdf", "png", "jpg", "doc", "docx", "exe", "elf", "zip") else "")
            + ". It was not accepted.")
    return name, ext, ALLOWED_EXT[ext]


# ---- the library ------------------------------------------------------------------------------------
def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _path(stored_name: str):
    if not re.fullmatch(r"[0-9a-f]{64}\.(pdf|doc|txt|docx|png|jpg)", stored_name):
        raise AttachmentError("Invalid library entry.")
    return config.ATTACH_DIR / stored_name


def clean_label(label: str, default: str) -> str:
    label = " ".join("".join(ch if ch.isprintable() else " " for ch in (label or "")).split())[:MAX_LABEL]
    return label or default


def add(store: Memory, filename: str, data: bytes, label: str = "") -> tuple[dict, bool]:
    """Validate and store an uploaded file. Returns (entry, created). The same bytes uploaded twice
    give the existing entry back (created=False)."""
    name, ext, mime = validate(filename, data)
    sha = hashlib.sha256(data).hexdigest()
    row = store.conn.execute("SELECT * FROM attachment_library WHERE sha256=?", (sha,)).fetchone()
    if row:
        return dict(row), False
    stored = f"{sha}.{ext}"
    config.ATTACH_DIR.mkdir(parents=True, exist_ok=True)
    target = _path(stored)
    tmp = target.with_suffix(target.suffix + ".part")
    tmp.write_bytes(data)
    os.replace(tmp, target)
    cur = store.conn.execute(
        "INSERT INTO attachment_library(label,filename,mime,size,sha256,stored_name,created_at) VALUES (?,?,?,?,?,?,?)",
        (clean_label(label, name.rsplit(".", 1)[0]), name, mime, len(data), sha, stored, _now()))
    store.conn.commit()
    store.audit("user", "attachment.upload", {"id": cur.lastrowid, "filename": name, "size": len(data),
                                              "sha256": sha}, "added to the library")
    return get(store, cur.lastrowid), True


def list_all(store: Memory) -> list[dict]:
    return [dict(r) for r in store.conn.execute("SELECT * FROM attachment_library ORDER BY id DESC")]


def get(store: Memory, lib_id: int) -> dict | None:
    row = store.conn.execute("SELECT * FROM attachment_library WHERE id=?", (lib_id,)).fetchone()
    return dict(row) if row else None


def load(store: Memory, lib_id: int) -> AttachmentData:
    """The bytes of a library file, re-hashed: a file changed or removed on disk is refused."""
    row = get(store, lib_id)
    if not row:
        raise AttachmentError("That file is not in your library any more.")
    try:
        data = _path(row["stored_name"]).read_bytes()
    except OSError:
        raise AttachmentError(f"The stored file for '{row['label']}' is missing from the attachments folder.") from None
    if hashlib.sha256(data).hexdigest() != row["sha256"]:
        raise AttachmentError(f"The stored file for '{row['label']}' no longer matches its recorded SHA-256. "
                              "It was not attached.")
    return AttachmentData(row["filename"], row["mime"], data)


def remove(store: Memory, lib_id: int) -> bool:
    row = get(store, lib_id)
    if not row:
        return False
    store.conn.execute("DELETE FROM attachment_library WHERE id=?", (lib_id,))
    store.conn.commit()
    try:
        _path(row["stored_name"]).unlink(missing_ok=True)
    except (OSError, AttachmentError):
        pass
    store.audit("user", "attachment.remove", {"id": lib_id, "filename": row["filename"], "sha256": row["sha256"]},
                "removed from the library")
    return True


def check_total(existing, new) -> None:
    """Raise if existing + new attachments would exceed the per-email limit."""
    total = sum(a.size if hasattr(a, "size") else len(a.data) for a in list(existing) + list(new))
    if total > MAX_ATTACH_TOTAL:
        raise AttachmentError(f"Attachments would total more than {MAX_ATTACH_TOTAL // (1024 * 1024)} MB for one email.")
