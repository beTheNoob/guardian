"""Append-only, hash-chained audit log.

Every event is one JSON line. Each line carries the hash of the previous line, so editing or
deleting any event breaks the chain and `verify_chain` reports where.
"""

from __future__ import annotations

import hashlib
import json
import re
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

GENESIS = "0" * 64

# Token shapes redacted even when they are not in the configured secrets list
# (for example a token that leaks into test output).
_TOKEN_PATTERNS = [
    re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"github_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"AIza[0-9A-Za-z_\-]{30,}"),
    re.compile(r"sk-[A-Za-z0-9_\-]{20,}"),
    re.compile(r"xox[abpr]-[A-Za-z0-9\-]{10,}"),
    re.compile(r"https://hooks\.slack\.com/services/[A-Za-z0-9/]+"),
]


def _canonical(record: dict[str, Any]) -> str:
    return json.dumps(record, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def _hash(prev: str, body: str) -> str:
    return hashlib.sha256((prev + body).encode()).hexdigest()


class AuditLog:
    def __init__(self, path: Path, run_id: str, secrets: Iterable[str] = ()):
        self.path = path
        self.run_id = run_id
        self._secrets = sorted({s for s in secrets if s and len(s) >= 6}, key=len, reverse=True)
        self._lock = threading.Lock()
        self._seq = 0
        self._prev = GENESIS
        self._listeners: list[Callable[[dict[str, Any]], None]] = []
        path.parent.mkdir(parents=True, exist_ok=True)

    def subscribe(self, fn: Callable[[dict[str, Any]], None]) -> None:
        self._listeners.append(fn)

    def redact(self, value: Any) -> Any:
        if isinstance(value, str):
            for s in self._secrets:
                value = value.replace(s, "***")
            for pattern in _TOKEN_PATTERNS:
                value = pattern.sub("***", value)
            return value
        if isinstance(value, dict):
            return {k: self.redact(v) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [self.redact(v) for v in value]
        return value

    def emit(self, type: str, **data: Any) -> dict[str, Any]:
        with self._lock:
            self._seq += 1
            record = {
                "seq": self._seq,
                "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
                "run_id": self.run_id,
                "type": type,
                "data": self.redact(data),
                "prev": self._prev,
            }
            record["hash"] = _hash(self._prev, _canonical(record))
            with self.path.open("a", encoding="utf-8") as f:
                f.write(_canonical(record) + "\n")
            self._prev = record["hash"]
        for fn in self._listeners:
            try:
                fn(record)
            except Exception:  # a broken listener must never stop the run or the log
                pass
        return record


def read_events(path: Path, after_seq: int = 0) -> Iterator[dict[str, Any]]:
    if not path.exists():
        return
    with path.open(encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            event = json.loads(line)
            if event["seq"] > after_seq:
                yield event


def verify_chain(path: Path) -> tuple[bool, int, str]:
    """Returns (ok, events_checked, message)."""
    prev = GENESIS
    count = 0
    with path.open(encoding="utf-8") as f:
        for lineno, line in enumerate(f, start=1):
            if not line.strip():
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                return False, count, f"line {lineno}: not valid JSON"
            claimed = event.pop("hash", None)
            if event.get("prev") != prev:
                return False, count, f"line {lineno}: chain broken (prev hash mismatch)"
            if claimed != _hash(prev, _canonical(event)):
                return False, count, f"line {lineno}: content was modified (hash mismatch)"
            prev = claimed
            count += 1
    return True, count, "chain intact"
