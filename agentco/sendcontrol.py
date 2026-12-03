"""Runtime control of whether approved emails are really sent. Backend only.

Agents (agentco.agents.*, agentco.memory.*, agentco.eval) must never import this module; the import-scan test in
tests/test_sender_isolation.py enforces it, exactly as for agentco.sender.

Rules:
  * The state lives in MEMORY ONLY (never in the database or a file), so every launch starts with sending OFF.
  * UI switch: "Turn sending ON" for 15 minutes, 30 minutes (default), 1 hour, or until the app closes. When the time
    runs out sending switches itself OFF and the listeners cancel every pending send.
  * Environment: AGENTCO_ENABLE_SEND=1 keeps sending ON as before; an explicit AGENTCO_ENABLE_SEND=0 LOCKS it OFF
    (the UI cannot turn it on). "Disable sending now" turns off the UI state and also ignores AGENTCO_ENABLE_SEND=1
    until the process restarts.
  * `enabled()` is evaluated live, every time, by the sender at send time, never only at approval time.
"""
from __future__ import annotations

import logging
import os
import threading
import time
import weakref

log = logging.getLogger("agentco.sendcontrol")

ENV = "AGENTCO_ENABLE_SEND"
# key -> (label, seconds); None seconds = until the app is closed
DURATIONS = {"15": ("15 minutes", 15 * 60), "30": ("30 minutes", 30 * 60), "60": ("1 hour", 60 * 60),
             "app": ("until I close the app", None)}
DEFAULT_DURATION = "30"


# Every SendSwitch created in this process (weakly held), so the test suite can stop an expiry timer a test left behind.
LIVE_SWITCHES: "weakref.WeakSet[SendSwitch]" = weakref.WeakSet()


class SendLocked(Exception):
    """AGENTCO_ENABLE_SEND=0 is set: sending is locked OFF by configuration."""


class SendSwitch:
    """Is sending on right now? See the module docstring for the rules."""

    def __init__(self, clock=time.monotonic, auto_timer: bool = True) -> None:
        self._clock = clock
        self._auto_timer = auto_timer
        self._lock = threading.RLock()
        self._ui_on = False
        self._ui_until: float | None = None        # clock() value at which the UI switch expires; None = until close
        self._ui_label = ""
        self._env_overridden = False               # "Disable sending now": AGENTCO_ENABLE_SEND=1 is ignored until restart
        self._listeners: list = []
        self._timer: threading.Timer | None = None
        LIVE_SWITCHES.add(self)

    # ---- environment -----------------------------------------------------------------------------------------
    @staticmethod
    def env_mode() -> str:
        v = os.getenv(ENV)
        return "on" if v == "1" else "locked" if v == "0" else "unset"

    def locked(self) -> bool:
        return self.env_mode() == "locked"

    # ---- listeners (the UI layer audits and cancels pending sends through these) ----------------------------------
    def add_listener(self, fn) -> None:
        self._listeners.append(fn)

    def _emit(self, event: str, info: dict) -> None:
        for fn in list(self._listeners):
            try:
                fn(event, info)
            except Exception:      # an audit/cancel failure must never leave sending switched on
                log.exception("send-control listener failed for %s", event)

    # ---- state -------------------------------------------------------------------------------------------------
    def check_expiry(self) -> bool:
        """Switch the UI state off if its time has run out. True if it expired just now."""
        fired = None
        with self._lock:
            if self._ui_on and self._ui_until is not None and self._clock() >= self._ui_until:
                fired = {"duration": self._ui_label}
                self._ui_on, self._ui_until, self._ui_label = False, None, ""
                self._cancel_timer()
        if fired is not None:
            self._emit("expired", fired)
        return fired is not None

    def ui_active(self) -> bool:
        self.check_expiry()
        with self._lock:
            return self._ui_on

    def enabled(self) -> bool:
        """Allowed to send right now? (UI-enabled and not expired) OR AGENTCO_ENABLE_SEND=1, unless locked OFF
        by AGENTCO_ENABLE_SEND=0 or switched off by 'Disable sending now'."""
        self.check_expiry()
        with self._lock:
            if self.locked():
                return False
            if self._ui_on:
                return True
            return self.env_mode() == "on" and not self._env_overridden

    def remaining(self) -> int | None:
        """Whole seconds left on the UI switch; None when it is not time-limited or not on."""
        self.check_expiry()
        with self._lock:
            if not self._ui_on or self._ui_until is None:
                return None
            return max(0, int(self._ui_until - self._clock() + 0.999))

    def status(self) -> dict:
        on = self.enabled()
        with self._lock:
            ui = self._ui_on
            return {"enabled": on, "locked": self.locked(), "source": ("ui" if ui else "env") if on else None,
                    "remaining": self.remaining() if ui else None, "until_close": bool(ui and self._ui_until is None),
                    "env_overridden": self._env_overridden, "env_mode": self.env_mode(), "label": self._ui_label}

    # ---- changes -------------------------------------------------------------------------------------------------
    def enable(self, duration: str = DEFAULT_DURATION) -> dict:
        if self.locked():
            raise SendLocked("sending is locked OFF by configuration (AGENTCO_ENABLE_SEND=0)")
        if duration not in DURATIONS:
            raise ValueError("unknown duration")
        label, secs = DURATIONS[duration]
        with self._lock:
            self._ui_on = True
            self._ui_until = None if secs is None else self._clock() + secs
            self._ui_label = label
            self._cancel_timer()
            if secs is not None and self._auto_timer:
                self._timer = threading.Timer(secs + 0.05, self.check_expiry)
                self._timer.daemon = True            # dies with the process: it can never outlive the app
                self._timer.start()
        info = {"duration": label, "seconds": secs}
        self._emit("enabled", info)
        return info

    def disable(self, reason: str = "sending disabled by user") -> None:
        """'Disable sending now': everything off, including AGENTCO_ENABLE_SEND=1, until the process restarts
        (the UI switch can be turned on again, explicitly)."""
        with self._lock:
            was_on = self._ui_on
            self._ui_on, self._ui_until, self._ui_label = False, None, ""
            self._env_overridden = True
            self._cancel_timer()
        self._emit("disabled", {"reason": reason, "was_on_in_ui": was_on})

    def _cancel_timer(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
