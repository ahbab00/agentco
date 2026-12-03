"""Tests never touch the real data/ folder, and the running app logs real requests."""
import json
import logging
import logging.config
import sqlite3
from pathlib import Path

import pytest

from agentco import config
from agentco.logging_setup import _JsonlHandler, setup_logging
from tests.conftest import REAL_DATA, expect_real_data_refused
from tests.ui_helpers import make_client

ROOT = Path(__file__).parent.parent
REAL = ROOT / "data"


def test_every_test_gets_a_temporary_data_dir(_temp_data_dir, tmp_path):
    assert config.DATA_DIR == _temp_data_dir and str(tmp_path) in str(config.DATA_DIR)
    for p in (config.DB_PATH, config.LOG_PATH):
        assert str(p).startswith(str(_temp_data_dir)) and "_data" in str(p)
    assert "_attachments" in str(config.ATTACH_DIR)


@pytest.mark.parametrize("opener", [
    lambda: open(REAL / "agentco.log.jsonl", "a", encoding="utf-8"),
    lambda: open(REAL / "anything.txt", encoding="utf-8"),
    lambda: (REAL / "agentco.log.jsonl").read_text("utf-8"),
    lambda: sqlite3.connect(str(REAL / "agentco.db")),
    lambda: sqlite3.connect(f"file:{REAL / 'agentco.db'}?mode=ro", uri=True),
])
def test_the_guard_refuses_any_open_under_the_real_data_folder(opener):
    with expect_real_data_refused(), pytest.raises(PermissionError, match="real data folder"):
        opener()


def test_the_guard_leaves_other_paths_alone(tmp_path):
    (tmp_path / "ok.txt").write_text("x", encoding="utf-8")
    assert (ROOT / "README.md").read_text("utf-8")
    assert REAL_DATA.endswith("data")


def test_logging_during_tests_goes_to_the_temporary_log(tmp_path):
    log = logging.getLogger("agentco.test-probe")
    handler = _JsonlHandler()
    log.addHandler(handler)
    try:
        log.warning("probe line")
    finally:
        log.removeHandler(handler)
    assert "probe line" in config.LOG_PATH.read_text("utf-8")


# ---- the running app logs real requests ------------------------------------------------------------------------------
def test_requests_are_logged_without_the_query_string(tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="agentco.ui.requests")
    client, sec, store = make_client(tmp_path, login=False)
    token = sec.launch_token
    client.get(f"/login?token={token}")
    client.get("/jobs")
    client.post("/jobs/stale-close", data={"csrf": sec.csrf_token(), "confirm": "yes", "ids": ["1"]})
    client.get("/check-mail/status")                                         # polling: not logged
    lines = [r.getMessage() for r in caplog.records if r.name == "agentco.ui.requests"]
    assert "GET /login -> 303" in " ".join(lines) and token not in " ".join(lines)
    assert any(l.startswith("GET /jobs -> 200") for l in lines)
    assert any(l.startswith("POST /jobs/stale-close -> 303") for l in lines)
    assert not any("/check-mail/status" in l for l in lines)


def test_rejected_requests_are_logged_too(tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="agentco.ui.requests")
    client, sec, store = make_client(tmp_path)
    client.post("/jobs/stale-close", data={"confirm": "yes"})               # no CSRF
    assert any(r.getMessage().startswith("POST /jobs/stale-close -> 403") for r in caplog.records)


def test_bulk_close_writes_its_own_log_line(tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="agentco.jobs")
    client, sec, store = make_client(tmp_path)
    client.post("/jobs/stale-close", data={"csrf": sec.csrf_token(), "confirm": "yes", "ids": ["7"]})
    assert any("bulk close: 0 of 1 previewed" in r.getMessage() for r in caplog.records)


def test_uvicorns_logging_setup_keeps_our_file_handler(tmp_path):
    """`agentco ui` sets up logging, then uvicorn configures its own loggers: ours must survive and write to the file."""
    import uvicorn.config as uc
    root = logging.getLogger("agentco")
    saved = list(root.handlers), root.level
    root.handlers = []
    try:
        setup_logging()
        logging.config.dictConfig(uc.LOGGING_CONFIG)                       # what uvicorn.run does
        logging.getLogger("agentco.ui.requests").info("POST /jobs/stale-close -> 303 (5 ms)")
        lines = [json.loads(l) for l in config.LOG_PATH.read_text("utf-8").splitlines()]
        assert any(l["msg"] == "POST /jobs/stale-close -> 303 (5 ms)" for l in lines)
    finally:
        root.handlers, root.level = saved


def test_the_server_turns_uvicorns_access_log_off_so_the_login_token_is_never_logged():
    src = (ROOT / "agentco" / "ui" / "server.py").read_text("utf-8")
    assert "access_log=False" in src
