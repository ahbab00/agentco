"""`agentco ui`: serve on 127.0.0.1 only, hand the browser a one-time login link."""
from __future__ import annotations

import socket
import threading
import webbrowser

import uvicorn

from agentco.ui.app import create_app
from agentco.ui.security import Security

HOST = "127.0.0.1"  # fixed on purpose: there is no option to bind elsewhere


def _free_port() -> int:
    with socket.socket() as s:
        s.bind((HOST, 0))
        return s.getsockname()[1]


def run_ui(port: int = 0, open_browser: bool = True) -> None:
    port = port or _free_port()
    security = Security(port=port)          # Host/Origin checks are pinned to this port
    app = create_app(security=security)
    url = f"http://{HOST}:{port}/login?token={security.launch_token}"
    print(f"agentco UI on http://{HOST}:{port}  (local only; Ctrl+C to stop)")
    print(f"If the browser doesn't open, use this one-time link:\n  {url}")
    if open_browser:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    # uvicorn's own access log stays off: the app logs each request itself (logger agentco.ui.requests), without the
    # query string, so the one-time login token never reaches a log file.
    uvicorn.run(app, host=HOST, port=port, log_level="warning", access_log=False)
