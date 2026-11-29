"""The live view: what the model is writing right now, and what the working tree looks like.

The audit trail (events.jsonl) records every finished step. This module covers the moment in
between: while a model is replying, its text is streamed into `live.json` in the run folder, so the
dashboard can show it as it is typed. The file is a scratch pad, not evidence. It is overwritten as
the reply grows, it is redacted with the same rules as the trace, and the finished reply still lands
in events.jsonl as before. A model or server that cannot stream still shows its whole reply at once.
"""

from __future__ import annotations

import contextvars
import json
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable

_CURRENT: contextvars.ContextVar["LiveFeed | None"] = contextvars.ContextVar("guardian_live_feed", default=None)
MAX_TEXT = 20_000


class LiveFeed:
    """One run's live.json. Thread safe; writes at most every `interval_s` while text streams in."""

    def __init__(self, run_dir: Path, redact: Callable[[str], str] = lambda s: s, interval_s: float = 0.15):
        self.path = Path(run_dir) / "live.json"
        self._redact = redact
        self._interval = interval_s
        self._lock = threading.Lock()
        self._last_write = 0.0
        self._calls = 0
        self.state: dict[str, Any] = {"state": "idle", "role": "", "model": "", "text": "", "tools": [],
                                      "call": 0, "streaming": False, "started": None, "updated": time.time()}
        self._write(force=True)

    def begin(self, role: str, model: str) -> None:
        with self._lock:
            self._calls += 1
            self.state.update(state="thinking", role=role, model=model, text="", tools=[], call=self._calls,
                              streaming=False, started=time.time())
            self._write_locked(force=True)

    def delta(self, text: str = "", tool: str | None = None) -> None:
        """More of the reply: text, or the name of a tool call the model has started to write."""
        with self._lock:
            if text:
                self.state["text"] = (self.state["text"] + text)[-MAX_TEXT:]
            if tool and tool not in self.state["tools"]:
                self.state["tools"].append(tool)
            self.state["streaming"] = True
            self._write_locked()

    def end(self, content: str | None, tools: list[str], error: str | None = None) -> None:
        with self._lock:
            if content and len(content) >= len(self.state["text"]):
                self.state["text"] = content[-MAX_TEXT:]
            self.state["tools"] = list(dict.fromkeys(self.state["tools"] + tools))
            self.state["state"] = "error" if error else "acting"
            if error:
                self.state["error"] = error[:300]
            self._write_locked(force=True)

    def close(self) -> None:
        with self._lock:
            self.state["state"] = "finished"
            self._write_locked(force=True)

    def _write(self, force: bool = False) -> None:
        with self._lock:
            self._write_locked(force)

    def _write_locked(self, force: bool = False) -> None:
        now = time.time()
        if not force and now - self._last_write < self._interval:
            return
        self._last_write = now
        self.state["updated"] = now
        out = dict(self.state, text=self._redact(self.state["text"]))
        tmp = self.path.with_suffix(".json.tmp")
        try:
            tmp.write_text(json.dumps(out))
            os.replace(tmp, self.path)
        except OSError:
            pass  # the live view is a convenience; never fail a run over it


def current() -> LiveFeed | None:
    return _CURRENT.get()


def attach(feed: LiveFeed | None) -> contextvars.Token:
    return _CURRENT.set(feed)


def detach(token: contextvars.Token) -> None:
    _CURRENT.reset(token)


def delta(text: str = "", tool: str | None = None) -> None:
    """Called by a streaming model client for each chunk. Does nothing outside a run."""
    feed = _CURRENT.get()
    if feed is not None:
        feed.delta(text, tool)


def read(run_dir: Path) -> dict[str, Any] | None:
    try:
        return json.loads((Path(run_dir) / "live.json").read_text())
    except (OSError, ValueError):
        return None


def redactor(secrets: Any) -> Callable[[str], str]:
    from .audit import _TOKEN_PATTERNS

    known = sorted({s for s in secrets if s and len(s) >= 6}, key=len, reverse=True)

    def redact(text: str) -> str:
        for s in known:
            text = text.replace(s, "***")
        for p in _TOKEN_PATTERNS:
            text = p.sub("***", text)
        return text

    return redact


def watched(run_dir: Path, secrets: Any, work: Callable[[], Any]) -> Any:
    """Run `work` with a live feed for this run folder attached."""
    feed = LiveFeed(run_dir, redactor(secrets))
    token = attach(feed)
    try:
        return work()
    finally:
        feed.close()
        detach(token)
