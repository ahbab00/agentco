"""Attachments: the library, multipart-only-on-upload, MIME drafts that keep their files, approval hash,
send-time verification, Sent snapshot, and agent isolation. Fake Gmail only: nothing here sends mail."""
import ast
import hashlib
import io
import json
import re
import time
import zipfile
from pathlib import Path

import pytest

import agentco
from agentco import approvals, attachments, config
from agentco.agents.email import tools as email_tools
from agentco.agents.email.gmail_client import GmailClient, build_mime
from agentco.drafts import (MAX_ATTACH_FILE, AttachmentData, DraftSnapshot, attachment_problems, compute_hash)
from agentco.memory import Memory
from agentco.sender import Limits, Sender, SendSwitch
from tests.mime_service import MimeService
from tests.test_compose import GOOD, compose_env, csrf
from tests.ui_helpers import FakeGmail, att_dict, make_client, make_draft, make_thread, seed, seed_draft

PKG = Path(agentco.__file__).parent
PDF = b"%PDF-1.4\n1 0 obj<<>>endobj\n%%EOF\n"
PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 20
JPG = b"\xff\xd8\xff\xe0" + b"\0" * 20
DOC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\0" * 40
TXT = b"Plain text resume.\n"
EXE = b"MZ\x90\x00" + b"\0" * 60
TID = "aa000001"


def make_zip(names, junk=b"x"):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for n in names:
            z.writestr(n, junk)
    return buf.getvalue()


DOCX = make_zip(["[Content_Types].xml", "word/document.xml"])
GOOD_FILES = {"resume.pdf": PDF, "photo.png": PNG, "pic.jpg": JPG, "old.doc": DOC, "notes.txt": TXT, "cv.docx": DOCX}


@pytest.fixture(autouse=True)
def isolated_library(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "ATTACH_DIR", tmp_path / "attachments")


def upload(client, sec, name, data, label="", tid="", nxt="/attachments", csrf_token=True, headers=None):
    url = "/attachments/upload" + (f"?csrf={sec.csrf_token()}" if csrf_token else "")
    return client.post(url, files={"file": (name, data, "application/octet-stream")},
                       data={"label": label, "tid": tid, "next": nxt}, headers=headers or {})


def library(store):
    return attachments.list_all(store)


def stored_files():
    d = config.ATTACH_DIR
    return sorted(p.name for p in d.rglob("*")) if d.exists() else []


# ---- 1. the library: what is accepted ----------------------------------------------------------------------
@pytest.mark.parametrize("name,data", sorted(GOOD_FILES.items()))
def test_allowed_types_are_accepted_by_content_and_stored_by_hash(tmp_path, name, data):
    client, sec, store = make_client(tmp_path)
    r = upload(client, sec, name, data, label="My file")
    assert r.status_code == 303, r.text[:300]
    rows = library(store)
    assert len(rows) == 1 and rows[0]["filename"] == name and rows[0]["size"] == len(data)
    sha = hashlib.sha256(data).hexdigest()
    assert rows[0]["sha256"] == sha and rows[0]["stored_name"] == f"{sha}.{name.rsplit('.', 1)[1]}"
    assert (config.ATTACH_DIR / rows[0]["stored_name"]).read_bytes() == data
    assert "My file" in client.get("/attachments").text


def test_same_bytes_uploaded_twice_is_one_library_entry(tmp_path):
    client, sec, store = make_client(tmp_path)
    upload(client, sec, "resume.pdf", PDF)
    upload(client, sec, "copy-of-resume.pdf", PDF)
    assert len(library(store)) == 1 and len(stored_files()) == 1


# ---- 2. what is refused ---------------------------------------------------------------------------------------
@pytest.mark.parametrize("name,data", [
    ("setup.exe", EXE), ("run.sh", b"#!/bin/sh\necho hi\n"), ("x.js", b"alert(1)"), ("x.py", b"print(1)"),
    ("bundle.zip", make_zip(["a.txt"])), ("page.html", b"<html><script>1</script></html>"),
    ("pic.svg", b"<svg onload=alert(1)></svg>"), ("macro.docm", DOCX), ("x.bat", b"@echo off"),
    ("noextension", PDF), ("resume.pdf.exe", PDF), ("tool.dll", EXE),
])
def test_disallowed_types_are_rejected(tmp_path, name, data):
    client, sec, store = make_client(tmp_path)
    r = upload(client, sec, name, data)
    assert r.status_code == 400 and library(store) == [] and stored_files() == []


@pytest.mark.parametrize("name,data,why", [
    ("resume.pdf", EXE, "exe"),                                   # an executable called .pdf
    ("notes.txt", EXE, "exe"),
    ("notes.txt", b"<html><body>hi</body></html>", "html disguised as text"),
    ("notes.txt", b"#!/bin/sh\nrm -rf /\n", "script disguised as text"),
    ("notes.txt", b"\x00\x01\x02binary", "binary disguised as text"),
    ("cv.docx", make_zip(["a.txt"]), "a plain zip called .docx"),
    ("cv.docx", make_zip(["[Content_Types].xml", "word/document.xml", "word/vbaProject.bin"]), "macros"),
    ("photo.png", PDF, "pdf called png"),
    ("resume.pdf", PNG, "png called pdf"),
    ("pic.jpg", PNG, "png called jpg"),
    ("old.doc", PDF, "pdf called doc"),
    ("resume.pdf", b"", "empty"),
])
def test_spoofed_extension_is_rejected_by_content(tmp_path, name, data, why):
    client, sec, store = make_client(tmp_path)
    r = upload(client, sec, name, data)
    assert r.status_code == 400, why
    assert library(store) == [] and stored_files() == []


def test_oversized_file_is_rejected_both_by_request_size_and_by_the_route(tmp_path):
    client, sec, store = make_client(tmp_path)
    huge = PDF + b"0" * (MAX_ATTACH_FILE + 1_000_000)             # way over: refused before it is parsed
    r = upload(client, sec, "big.pdf", huge)
    assert r.status_code == 413 and "too large" in r.text.lower()
    just_over = PDF + b"0" * (MAX_ATTACH_FILE - len(PDF) + 1)       # 1 byte over: passes the request cap, refused by the route
    r = upload(client, sec, "big.pdf", just_over)
    assert r.status_code == 400 and "larger than 10 MB" in r.text
    exactly = PDF + b"0" * (MAX_ATTACH_FILE - len(PDF))
    assert upload(client, sec, "ok.pdf", exactly).status_code == 303   # the limit itself is allowed
    assert len(library(store)) == 1


@pytest.mark.parametrize("name", ["../../evil.pdf", "..\\..\\evil.pdf", "a/../../b.pdf", "..", "/etc/passwd"])
def test_path_traversal_names_are_rejected_and_nothing_escapes_the_folder(tmp_path, name):
    client, sec, store = make_client(tmp_path)
    r = upload(client, sec, name, PDF)
    assert r.status_code == 400 and library(store) == []
    assert not (tmp_path / "evil.pdf").exists() and not (tmp_path.parent / "evil.pdf").exists()
    assert stored_files() == []


def test_a_nul_in_a_file_name_is_refused():
    with pytest.raises(attachments.AttachmentError):
        attachments.clean_filename("x\x00.pdf")


def test_directory_parts_are_stripped_from_a_browser_supplied_path(tmp_path):
    client, sec, store = make_client(tmp_path)
    assert upload(client, sec, "C:\\fakepath\\My Resume.pdf", PDF).status_code == 303
    assert upload(client, sec, "folder/sub/photo.png", PNG).status_code == 303
    assert {r["filename"] for r in library(store)} == {"My Resume.pdf", "photo.png"}
    assert all("/" not in n and "\\" not in n for n in stored_files())            # stored by hash, flat


def test_filenames_and_labels_are_escaped_and_cleaned(tmp_path):
    client, sec, store = make_client(tmp_path)
    assert upload(client, sec, "<img src=x onerror=alert(1)>.pdf", PDF, label="<script>alert(2)</script>").status_code == 303
    page = client.get("/attachments").text
    assert "<script>alert(2)" not in page and "&lt;script&gt;alert(2)&lt;/script&gt;" in page
    assert "<img src=x" not in page
    row = library(store)[0]
    assert "<" not in row["filename"] and ">" not in row["filename"]
    for bad in ("a\r\nBcc: evil@x.com.pdf",):
        assert "\n" not in attachments.clean_filename(bad) and "\r" not in attachments.clean_filename(bad)


def test_file_content_is_never_rendered_in_any_page(tmp_path):
    client, sec, store = make_client(tmp_path)
    secret = b"%PDF-1.4\nTOP-SECRET-CONTENT-MARKER\n"
    upload(client, sec, "resume.pdf", secret)
    for path in ("/attachments", "/compose", "/replies", "/sent", "/drafts"):
        assert "TOP-SECRET-CONTENT-MARKER" not in client.get(path).text, path


# ---- 3. security of the upload route ---------------------------------------------------------------------------
def test_upload_needs_session_csrf_and_same_origin(tmp_path):
    client, sec, store = make_client(tmp_path)
    anon, asec, _ = make_client(tmp_path / "anon", login=False)
    assert upload(anon, asec, "resume.pdf", PDF).status_code == 403                       # no session cookie
    assert upload(client, sec, "resume.pdf", PDF, csrf_token=False).status_code == 403    # no CSRF token
    r = client.post("/attachments/upload?csrf=wrong", files={"file": ("r.pdf", PDF)})
    assert r.status_code == 403
    r = upload(client, sec, "resume.pdf", PDF, headers={"origin": "http://evil.com"})
    assert r.status_code == 403
    r = upload(client, sec, "resume.pdf", PDF, headers={"sec-fetch-site": "cross-site"})
    assert r.status_code == 403
    assert library(store) == []


def test_multipart_is_refused_on_every_other_route(tmp_path):
    client, sec, store = make_client(tmp_path)
    from agentco.ui.security import MULTIPART_PATHS
    assert MULTIPART_PATHS == {"/attachments/upload"}
    for path in ("/compose", "/thread/aabbccdd/draft/save", "/thread/aabbccdd/attachments/add", "/check-mail", "/send/disable"):
        r = client.post(path + f"?csrf={sec.csrf_token()}", files={"file": ("a.pdf", PDF)}, data=csrf(sec))
        assert r.status_code == 415, path
    assert library(store) == []


# ---- 4. the content hash covers attachments --------------------------------------------------------------------
def test_hash_includes_attachment_names_and_hashes_but_not_their_order():
    base = ("t", "a@x.com", "", "", "s", "b")
    plain = compute_hash(*base)
    a1 = ("resume.pdf", "application/pdf", 1, "aa" * 32)
    a2 = ("cv.pdf", "application/pdf", 1, "bb" * 32)
    assert compute_hash(*base, attachments=()) == plain                      # unchanged for drafts with no files
    assert compute_hash(*base, attachments=[a1]) != plain
    assert compute_hash(*base, attachments=[a1, a2]) == compute_hash(*base, attachments=[a2, a1])
    assert compute_hash(*base, attachments=[a1]) != compute_hash(*base, attachments=[("resume.pdf", "x", 1, "cc" * 32)])
    assert compute_hash(*base, attachments=[a1]) != compute_hash(*base, attachments=[("other.pdf", "x", 1, "aa" * 32)])


def test_attachment_problems_flags_types_and_sizes():
    from agentco.drafts import Att
    assert attachment_problems([Att("a.pdf", "", 5, "x")]) == []
    assert any("not allowed" in p for p in attachment_problems([Att("a.exe", "", 5, "x")]))
    assert any("larger" in p for p in attachment_problems([Att("a.pdf", "", MAX_ATTACH_FILE + 1, "x")]))
    assert any("total" in p for p in attachment_problems([Att(f"{i}.pdf", "", 9 * 1024 * 1024, "x") for i in range(3)]))


# ---- 5. real GmailClient + MIME: files survive every kind of update ---------------------------------------------
def real_client():
    svc = MimeService()
    return GmailClient(service=svc, retries=0), svc


def reply_draft(g, svc, files):
    msg = build_mime(to="bob@x.com", subject="Re: Hello", body="First body", in_reply_to="<orig@mail>",
                     references="<root@mail> <orig@mail>", attachments=files)
    return g._save(None, msg, "thread-77")["id"]


def test_body_update_keeps_attachments_threading_and_bcc():
    g, svc = real_client()
    files = [AttachmentData("resume.pdf", "application/pdf", PDF), AttachmentData("notes.txt", "text/plain", TXT)]
    did = reply_draft(g, svc, files)
    before = g.get_draft(did)
    assert [a["filename"] for a in before["attachments"]] == ["resume.pdf", "notes.txt"]
    assert before["attachments"][0]["sha256"] == hashlib.sha256(PDF).hexdigest()
    after = g.update_draft(did, to="bob@x.com", cc="", subject="Re: Hello", body="A brand new body", bcc="hidden@x.com")
    assert after["body"] == "A brand new body"
    assert after["attachments"] == before["attachments"]                        # same names, sizes, hashes
    assert after["thread_id"] == "thread-77" and after["in_reply_to"] == "<orig@mail>"
    assert after["references"] == "<root@mail> <orig@mail>" and after["bcc"] == "hidden@x.com"
    again = g.update_draft(did, to="bob@x.com", cc="", subject="Re: Hello", body="Third body")      # bcc=None keeps Bcc
    assert again["bcc"] == "hidden@x.com" and again["attachments"] == before["attachments"]
    assert DraftSnapshot.from_gmail(again).content_hash != DraftSnapshot.from_gmail(before).content_hash


def test_explicit_attachment_list_replaces_and_empty_list_removes():
    g, svc = real_client()
    did = reply_draft(g, svc, [AttachmentData("resume.pdf", "application/pdf", PDF)])
    new = g.update_draft(did, to="bob@x.com", cc="", subject="s", body="b",
                         attachments=[AttachmentData("cv.docx", "x/y", DOCX)])
    assert [a["filename"] for a in new["attachments"]] == ["cv.docx"]
    assert g.update_draft(did, to="bob@x.com", cc="", subject="s", body="b", attachments=[])["attachments"] == []


def test_a_text_attachment_is_not_mistaken_for_the_body():
    g, svc = real_client()
    did = reply_draft(g, svc, [AttachmentData("notes.txt", "text/plain", b"I AM THE ATTACHMENT")])
    assert g.get_draft(did)["body"] == "First body"


def test_large_drafts_are_uploaded_as_media_and_still_round_trip(monkeypatch):
    import agentco.agents.email.gmail_client as gc
    monkeypatch.setattr(gc, "INLINE_RAW_LIMIT", 100)
    g, svc = real_client()
    did = g.create_standalone_draft("a@b.co", "Subject", "Body", attachments=[AttachmentData("resume.pdf", "application/pdf", PDF)])
    assert svc.media_used == 1
    d = g.get_draft(did)
    assert d["attachments"][0]["sha256"] == hashlib.sha256(PDF).hexdigest() and d["thread_id"]
    g.update_draft(did, to="a@b.co", cc="", subject="Subject", body="Body 2")
    assert svc.media_used == 2 and g.get_draft(did)["attachments"][0]["filename"] == "resume.pdf"


def test_unchanged_attachments_are_not_downloaded_again_for_the_same_message():
    g, svc = real_client()
    did = reply_draft(g, svc, [AttachmentData("resume.pdf", "application/pdf", PDF)])
    g.get_draft(did)
    n = len([c for c in svc.calls if c[0] == "attachments.get"])
    g.get_draft(did)
    assert len([c for c in svc.calls if c[0] == "attachments.get"]) == n         # same immutable message: cached
    g.update_draft(did, to="bob@x.com", cc="", subject="s", body="new")
    assert len([c for c in svc.calls if c[0] == "attachments.get"]) > n            # a new message id is re-read


# ---- 6. the agents cannot touch attachments ----------------------------------------------------------------------
def test_the_regenerate_agents_update_tool_preserves_attachments_and_cannot_change_them(tmp_path):
    import asyncio
    g, svc = real_client()
    did = reply_draft(g, svc, [AttachmentData("resume.pdf", "application/pdf", PDF)])
    store = Memory(tmp_path / "a.db")
    store.set_fact("email", "email:thread:thread-77:draft", {"draft_id": did})
    tools = email_tools.build_regenerate_tools(store, g)
    update = next(t for t in tools if t.name == "gmail_update_draft_body")
    assert set(update.input_schema.get("properties", update.input_schema)) <= {"thread_id", "body"}   # no attachment argument
    out = asyncio.run(update.handler({"thread_id": "thread-77", "body": "Rewritten by the agent."}))
    assert not out.get("is_error")
    d = g.get_draft(did)
    assert d["body"] == "Rewritten by the agent." and [a["filename"] for a in d["attachments"]] == ["resume.pdf"]
    # an attachments argument smuggled into the tool call is simply ignored
    asyncio.run(update.handler({"thread_id": "thread-77", "body": "Again.", "attachments": []}))
    assert [a["filename"] for a in g.get_draft(did)["attachments"]] == ["resume.pdf"]


def test_agent_modules_cannot_reach_the_library_or_name_attachments_in_calls():
    for p in (PKG / "agents").rglob("*.py"):
        tree = ast.parse(p.read_text("utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                names = [a.name for a in node.names] + [getattr(node, "module", "") or ""]
                assert not any("attachments" in n for n in names), p.name
            if isinstance(node, ast.Call) and p.name != "gmail_client.py":      # the client's own MIME plumbing is the one place
                assert "attachments" not in {k.arg for k in node.keywords}, (p.name, node.lineno)


def test_attaching_and_library_functions_are_not_in_any_agent_tool_name():
    for p in (PKG / "agents").rglob("*.py"):
        assert "attach" not in re.sub(r"(?s)(\"\"\".*?\"\"\"|#.*?$)", "", p.read_text("utf-8"), flags=re.M).lower().replace(
            "attachmentid", "").replace("attachment_", "").replace("_attachment", "") or p.name in {"gmail_client.py"}, p.name


# ---- 7. UI: attach, remove, review, approve, sent ----------------------------------------------------------------
def reply_env(tmp_path, with_files=None, **app_kw):
    g = FakeGmail({TID: make_thread(TID, "Hello", "Please send your CV", "Bob <bob@x.com>")})
    client, sec, store = make_client(tmp_path, gmail=g, **app_kw)
    seed(store, TID, "Hello", action_type="reply")
    seed_draft(store, g, TID, to="bob@x.com", body="Hi Bob, my CV.", attachments=with_files)
    return client, sec, store, g


def add_to_library(client, sec, store, name="resume.pdf", data=PDF, label="Resume"):
    assert upload(client, sec, name, data, label=label).status_code == 303
    return next(r for r in library(store) if r["filename"] == name)


def post(client, sec, path, **data):
    return client.post(path, data={**csrf(sec), **data})


def test_attach_from_library_then_remove_in_the_reply_editor(tmp_path):
    client, sec, store, g = reply_env(tmp_path)
    lib = add_to_library(client, sec, store)
    page = client.get("/replies").text
    assert "Attach from library" in page and "Resume (resume.pdf)" in page
    r = post(client, sec, f"/thread/{TID}/attachments/add", lib_id=lib["id"], next="/replies")
    assert r.status_code == 303 and "n=attached" in r.headers["location"]
    d = g.drafts["d1"]
    assert [a["filename"] for a in d["attachments"]] == ["resume.pdf"] and d["attachments"][0]["data"] == PDF
    assert d["body"] == "Hi Bob, my CV." and d["to"] == "bob@x.com"                 # nothing else changed
    card = client.get("/replies").text
    assert "resume.pdf" in card and hashlib.sha256(PDF).hexdigest()[:12] in card
    assert "n=attach_already" in post(client, sec, f"/thread/{TID}/attachments/add", lib_id=lib["id"]).headers["location"]
    r = post(client, sec, f"/thread/{TID}/attachments/remove", sha256=lib["sha256"])
    assert "n=attach_removed" in r.headers["location"] and g.drafts["d1"]["attachments"] == []
    assert any(v["body"] for v in [{"body": 1}])                                    # (noop: keeps the flow readable)


def test_save_edits_and_restore_keep_attachments_in_the_reply_editor(tmp_path):
    client, sec, store, g = reply_env(tmp_path, with_files=[att_dict("resume.pdf", PDF)])
    page = client.get(f"/thread/{TID}").text
    base = re.search(r'name="base_hash" value="([0-9a-f]{64})"', client.get("/replies").text)
    r = post(client, sec, f"/thread/{TID}/draft/save", to="bob@x.com", cc="", subject="Re: Hello",
             body="Edited body", base_hash=base.group(1) if base else "")
    assert r.status_code in (200, 303)
    assert g.drafts["d1"]["body"] == "Edited body" and [a["filename"] for a in g.drafts["d1"]["attachments"]] == ["resume.pdf"]
    from agentco import versions
    first = versions.history(store, TID)[-1]
    r = post(client, sec, f"/thread/{TID}/versions/{first['id']}/restore")
    assert g.drafts["d1"]["body"] != "Edited body"
    assert [a["filename"] for a in g.drafts["d1"]["attachments"]] == ["resume.pdf"]


def test_an_attachment_change_is_blocked_while_a_send_is_pending(tmp_path):
    client, sec, store, g = reply_env(tmp_path)
    lib = add_to_library(client, sec, store)
    h = DraftSnapshot.from_gmail(g.get_draft("d1")).content_hash
    approvals.create_pending(store, thread_id=TID, draft_id="d1", content_hash=h, meta={}, delay_seconds=300)
    r = post(client, sec, f"/thread/{TID}/attachments/add", lib_id=lib["id"])
    assert "n=save_locked" in r.headers["location"] and not g.drafts["d1"].get("attachments")


def test_per_email_total_is_enforced_when_attaching(tmp_path):
    client, sec, store, g = reply_env(tmp_path)
    ids = []
    for i in range(3):
        data = PDF + bytes([65 + i]) * (8 * 1024 * 1024)                          # 8 MB each: 24 MB > 20 MB
        ids.append(add_to_library(client, sec, store, f"f{i}.pdf", data, f"F{i}")["id"])
    assert "n=attached" in post(client, sec, f"/thread/{TID}/attachments/add", lib_id=ids[0]).headers["location"]
    assert "n=attached" in post(client, sec, f"/thread/{TID}/attachments/add", lib_id=ids[1]).headers["location"]
    assert "n=attach_failed" in post(client, sec, f"/thread/{TID}/attachments/add", lib_id=ids[2]).headers["location"]
    assert len(g.drafts["d1"]["attachments"]) == 2


def test_a_library_file_changed_on_disk_is_refused(tmp_path):
    client, sec, store, g = reply_env(tmp_path)
    lib = add_to_library(client, sec, store)
    (config.ATTACH_DIR / lib["stored_name"]).write_bytes(PDF + b"TAMPERED")
    assert "n=attach_failed" in post(client, sec, f"/thread/{TID}/attachments/add", lib_id=lib["id"]).headers["location"]
    assert not g.drafts["d1"].get("attachments")


def test_upload_and_attach_in_one_step_from_the_editor(tmp_path):
    client, sec, store, g = reply_env(tmp_path)
    r = upload(client, sec, "resume.pdf", PDF, label="Resume", tid=TID, nxt="/replies")
    assert r.status_code == 303 and "n=attached" in r.headers["location"]
    assert [a["filename"] for a in g.drafts["d1"]["attachments"]] == ["resume.pdf"] and len(library(store)) == 1


def review_page(client, tid=TID):
    return client.get(f"/thread/{tid}/review")


def test_review_lists_each_attachment_and_approval_snapshots_names_sizes_hashes(tmp_path):
    client, sec, store, g = reply_env(tmp_path, with_files=[att_dict("resume.pdf", PDF), att_dict("cv.docx", DOCX, "application/x")])
    page = review_page(client).text
    assert "Attachments" in page and "resume.pdf" in page and "cv.docx" in page
    assert hashlib.sha256(PDF).hexdigest()[:16] in page and f"{len(PDF)} B" in page and "application/pdf" in page
    assert "Not from library" in page                                                # neither file is in the library
    shown = re.search(r'name="shown_hash" value="([0-9a-f]{64})"', page).group(1)
    assert shown == DraftSnapshot.from_gmail(g.get_draft("d1")).content_hash
    r = post(client, sec, f"/thread/{TID}/approve", shown_hash=shown)
    assert r.status_code in (200, 303)
    a = approvals.latest_for_thread(store, TID)
    meta = json.loads(a["payload_json"])
    assert {(x["filename"], x["sha256"], x["size"]) for x in meta["attachments"]} == {
        ("resume.pdf", hashlib.sha256(PDF).hexdigest(), len(PDF)), ("cv.docx", hashlib.sha256(DOCX).hexdigest(), len(DOCX))}
    assert a["content_hash"] == shown


def test_review_marks_library_files_as_such_and_a_draft_without_files_says_so(tmp_path):
    client, sec, store, g = reply_env(tmp_path)
    assert "No attachments." in review_page(client).text
    lib = add_to_library(client, sec, store)
    post(client, sec, f"/thread/{TID}/attachments/add", lib_id=lib["id"])
    page = review_page(client).text
    assert "resume.pdf" in page and "Not from library" not in page


def test_a_disallowed_file_added_in_gmail_cannot_be_approved(tmp_path):
    client, sec, store, g = reply_env(tmp_path, with_files=[att_dict("payload.exe", EXE, "application/octet-stream")])
    page = review_page(client).text
    assert "this file type is not allowed" in page
    shown = re.search(r'name="shown_hash" value="([0-9a-f]{64})"', page).group(1)
    r = post(client, sec, f"/thread/{TID}/approve", shown_hash=shown)
    assert "n=attach_failed" in r.headers["location"] and approvals.latest_for_thread(store, TID) is None


def test_sent_tab_records_attachment_names_and_hashes(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTCO_ENABLE_SEND", "1")
    client, sec, store, g = reply_env(tmp_path, with_files=[att_dict("resume.pdf", PDF)], send_delay=0)
    shown = re.search(r'name="shown_hash" value="([0-9a-f]{64})"', review_page(client).text).group(1)
    post(client, sec, f"/thread/{TID}/approve", shown_hash=shown)
    aid = approvals.latest_for_thread(store, TID)["id"]
    for _ in range(60):
        if approvals.get(store, aid)["status"] == "sent":
            break
        time.sleep(0.1)
    assert approvals.get(store, aid)["status"] == "sent"
    sent = client.get("/sent").text
    assert "resume.pdf" in sent and hashlib.sha256(PDF).hexdigest() in sent and f"{len(PDF)} B" in sent
    assert g.drafts == {}                                                              # Gmail consumed the draft; the Sent tab still has it


# ---- 8. send-time verification --------------------------------------------------------------------------------------
def sender_env(tmp_path, monkeypatch, files):
    monkeypatch.setenv("AGENTCO_ENABLE_SEND", "1")
    g = FakeGmail({TID: make_thread(TID, "Quote?", "Please send the quote", "Bob <bob@x.com>")})
    db = tmp_path / "s.db"
    store = Memory(db)
    seed(store, TID, "Quote?", action_type="reply")
    draft = seed_draft(store, g, TID, to="bob@x.com", body="See attached.", attachments=files)
    snap = DraftSnapshot.from_gmail(g.get_draft("d1"))
    aid = approvals.create_pending(store, thread_id=TID, draft_id="d1", content_hash=snap.content_hash,
                                   meta={"to": "bob@x.com", "cc": "", "bcc": "", "subject": draft["subject"],
                                         "attachments": snap.attachment_dicts}, delay_seconds=0)
    return g, store, Sender(db, g, SendSwitch(), Limits()), aid


def blocked_reason(store, aid):
    a = approvals.get(store, aid)
    return a["status"], a["error"] or ""


def test_unchanged_attachments_send(tmp_path, monkeypatch):
    g, store, sender, aid = sender_env(tmp_path, monkeypatch, [att_dict("resume.pdf", PDF)])
    assert sender.execute(aid) == "sent" and len(g.send_calls) == 1


def test_a_file_swapped_for_different_bytes_after_approval_blocks_the_send(tmp_path, monkeypatch):
    g, store, sender, aid = sender_env(tmp_path, monkeypatch, [att_dict("resume.pdf", PDF)])
    g.drafts["d1"]["attachments"] = [att_dict("resume.pdf", PDF + b"changed")]       # same name, different content
    assert sender.execute(aid) == "blocked" and g.send_calls == []
    status, err = blocked_reason(store, aid)
    assert status == "blocked" and "attachments changed" in err and "resume.pdf" in err


def test_an_extra_or_missing_attachment_after_approval_blocks_the_send(tmp_path, monkeypatch):
    g, store, sender, aid = sender_env(tmp_path, monkeypatch, [att_dict("resume.pdf", PDF)])
    g.drafts["d1"]["attachments"].append(att_dict("extra.pdf", PDF + b"x"))
    assert sender.execute(aid) == "blocked" and g.send_calls == [] and "extra.pdf" in blocked_reason(store, aid)[1]
    g2, store2, sender2, aid2 = sender_env(tmp_path / "two", monkeypatch, [att_dict("resume.pdf", PDF)])
    g2.drafts["d1"]["attachments"] = []
    assert sender2.execute(aid2) == "blocked" and g2.send_calls == [] and "resume.pdf" in blocked_reason(store2, aid2)[1]


def test_attachments_added_to_a_draft_approved_without_any_block_the_send(tmp_path, monkeypatch):
    g, store, sender, aid = sender_env(tmp_path, monkeypatch, None)
    g.drafts["d1"]["attachments"] = [att_dict("sneaky.pdf", PDF)]
    assert sender.execute(aid) == "blocked" and g.send_calls == []


def test_a_disallowed_file_is_blocked_at_send_time_even_if_it_was_approved(tmp_path, monkeypatch):
    g, store, sender, aid = sender_env(tmp_path, monkeypatch, [att_dict("payload.exe", EXE)])
    assert sender.execute(aid) == "blocked" and g.send_calls == []
    assert "not allowed" in blocked_reason(store, aid)[1]


def test_a_tampered_hash_with_the_same_attachments_still_blocks(tmp_path, monkeypatch):
    g, store, sender, aid = sender_env(tmp_path, monkeypatch, [att_dict("resume.pdf", PDF)])
    store.conn.execute("UPDATE approvals SET content_hash=? WHERE id=?", ("0" * 64, aid))
    store.conn.commit()
    assert sender.execute(aid) == "blocked" and "hash mismatch" in blocked_reason(store, aid)[1] and g.send_calls == []


# ---- 9. Compose ---------------------------------------------------------------------------------------------------------
def test_compose_attaches_only_the_files_the_owner_ticked(tmp_path):
    client, sec, store, g, calls = compose_env(tmp_path)
    resume = add_to_library(client, sec, store, "resume.pdf", PDF, "Resume")
    add_to_library(client, sec, store, "notes.txt", TXT, "Notes")
    page = client.get("/compose").text
    assert 'name="attach"' in page and "Resume" in page and "Notes" in page
    r = client.post("/compose", data={**csrf(sec), "to": "dana@clientco.com", "topic": "Follow-up",
                                      "description": "Thank her.", "attach": [str(resume["id"])]})
    assert r.status_code == 303, r.text[:300]
    d = next(iter(g.drafts.values()))
    assert [a["filename"] for a in d["attachments"]] == ["resume.pdf"] and d["attachments"][0]["data"] == PDF
    assert calls["compose"] == [("Follow-up", "Thank her.")]                          # the agent was told nothing about files
    tid = r.headers["location"].rsplit("/", 1)[1]
    card = client.get(f"/compose/{tid}").text
    assert "resume.pdf" in card and "Attach from library" in card


def test_compose_without_ticks_has_no_attachments_and_bad_ids_are_rejected(tmp_path):
    client, sec, store, g, calls = compose_env(tmp_path)
    r = client.post("/compose", data={**csrf(sec), "to": "a@b.co", "topic": "t", "description": "d"})
    assert r.status_code == 303 and not next(iter(g.drafts.values())).get("attachments")
    r = client.post("/compose", data={**csrf(sec), "to": "a@b.co", "topic": "t", "description": "d", "attach": ["999"]})
    assert r.status_code == 200 and "not in your library any more" in r.text
    r = client.post("/compose", data={**csrf(sec), "to": "a@b.co", "topic": "t", "description": "d", "attach": ["x;DROP"]})
    assert r.status_code == 200 and "Choose attachments from the list" in r.text


def test_composed_draft_keeps_its_file_through_save_regenerate_and_restore_on_the_real_client(tmp_path):
    """Compose runs on a REAL GmailClient over the MIME service: every update rebuilds the multipart message."""
    import asyncio
    calls = []

    async def composer(topic, description):
        return dict(GOOD)

    async def rewriter(topic, description, current, instruction):
        await asyncio.sleep(0.05)
        return {"subject": "Rewritten subject", "body": "Rewritten body."}

    svc = MimeService()
    gm = GmailClient(service=svc, retries=0)
    client, sec, store = make_client(tmp_path, gmail=gm, composer=composer, compose_rewriter=rewriter)
    lib = add_to_library(client, sec, store)
    r = client.post("/compose", data={**csrf(sec), "to": "dana@clientco.com", "topic": "T", "description": "D",
                                      "attach": [str(lib["id"])]})
    assert r.status_code == 303, r.text[:300]
    tid = r.headers["location"].rsplit("/", 1)[1]
    did = json.loads(store.get_fact(f"email:thread:{tid}:draft")["value"])["draft_id"]

    def files():
        return [(a["filename"], a["sha256"]) for a in gm.get_draft(did)["attachments"]]
    want = [("resume.pdf", hashlib.sha256(PDF).hexdigest())]
    assert files() == want
    ctx = client.app.state.ctx
    page = client.get(f"/compose/{tid}").text
    base = re.search(r'name="base_hash" value="([0-9a-f]{64})"', page).group(1)
    r = client.post(f"/thread/{tid}/draft/save", data={**csrf(sec), "to": "dana@clientco.com", "cc": "", "subject": "New subject",
                                                       "body": "Edited by me", "base_hash": base, "next": f"/compose/{tid}"})
    assert gm.get_draft(did)["body"] == "Edited by me" and files() == want              # Save edits
    r = client.post(f"/thread/{tid}/regenerate", data={**csrf(sec), "instruction": "shorter", "next": f"/compose/{tid}"})
    for _ in range(60):
        if gm.get_draft(did)["body"] == "Rewritten body.":
            break
        import time
        time.sleep(0.1)
    assert gm.get_draft(did)["body"] == "Rewritten body." and files() == want            # Regenerate
    from agentco import versions
    v1 = versions.history(store, tid)[-1]
    ctx.draft_sync.clear()
    r = client.post(f"/thread/{tid}/versions/{v1['id']}/restore", data=csrf(sec))
    assert gm.get_draft(did)["body"] == GOOD["body"] and files() == want                 # Restore
    assert gm.get_draft(did)["thread_id"] == tid


# ---- 10. docs and housekeeping ----------------------------------------------------------------------------------------------
def test_gitignore_excludes_the_attachments_folder():
    lines = (PKG.parent / ".gitignore").read_text("utf-8").splitlines()
    assert "attachments/" in lines


def test_send_calls_still_exist_only_in_sender():
    offenders = []
    for p in PKG.rglob("*.py"):
        if p.name == "sender.py":
            continue
        for node in ast.walk(ast.parse(p.read_text("utf-8"))):
            if isinstance(node, ast.Attribute) and node.attr in {"send", "send_message"}:
                offenders.append(f"{p.name}:{node.lineno}")
    assert offenders == []
