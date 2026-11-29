"""File-based kill switch.

A flag file works across processes: the CLI, the dashboard and the agent's worker thread all see
the same state, and it survives a crashed dashboard. The global flag also blocks new runs until a
human clears it with `guardian resume`.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path


class Killed(Exception):
    """Raised inside a run when a stop was requested."""


class KillSwitch:
    def __init__(self, home: Path, run_id: str):
        self.global_flag = home / "KILL"
        self.run_flag = home / "runs" / run_id / "KILL"

    def requested(self) -> bool:
        return self.global_flag.exists() or self.run_flag.exists()

    def check(self) -> None:
        if self.requested():
            raise Killed("stop requested")

    @staticmethod
    def trigger(home: Path, run_id: str | None = None, reason: str = "") -> Path:
        flag = home / "KILL" if run_id is None else home / "runs" / run_id / "KILL"
        flag.parent.mkdir(parents=True, exist_ok=True)
        flag.write_text(f"{datetime.now(timezone.utc).isoformat()} {reason}\n")
        return flag

    @staticmethod
    def global_active(home: Path) -> bool:
        return (home / "KILL").exists()

    @staticmethod
    def clear_global(home: Path) -> bool:
        flag = home / "KILL"
        if flag.exists():
            flag.unlink()
            return True
        return False
