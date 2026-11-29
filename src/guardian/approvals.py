"""Human approval gates, as files in the run directory.

Used by the incident responder (gated runbook actions such as a rollback) and, from stage 5, by
the build doctor's optional gates (approve the plan, approve the verified change before publish).
Files work across processes (CLI, dashboard, agent), like the kill switch.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .killswitch import KillSwitch


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _write_atomic(path: Path, data: dict[str, Any]) -> None:
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(json.dumps(data, indent=2))
    tmp.replace(path)


@dataclass(frozen=True)
class Decision:
    approved: bool
    by: str
    note: str = ""


class ApprovalGate:
    """Approval requests and decisions as files in the run directory.

    Files work across processes (CLI, dashboard, agent), like the kill switch. A decision is created
    with an exclusive link, so two people answering at once cannot both win.
    """

    def __init__(self, run_dir: Path):
        self.dir = run_dir / "approvals"
        self.count = 0

    def request(self, **details: Any) -> int:
        self.count += 1
        self.dir.mkdir(parents=True, exist_ok=True)
        payload = {"id": self.count, "requested_at": _now(), **details}
        _write_atomic(self.dir / f"{self.count}.request.json", payload)
        return self.count

    def wait(self, n: int, kill: KillSwitch, timeout_s: float) -> Decision | None:
        """Block until a decision arrives. None on timeout. Raises Killed on a stop request."""
        path = self.dir / f"{n}.decision.json"
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            kill.check()
            if path.exists():
                data = json.loads(path.read_text())
                return Decision(bool(data["approved"]), str(data.get("by", "")), str(data.get("note", "")))
            time.sleep(0.25)
        return None

    @staticmethod
    def pending(run_dir: Path) -> list[dict[str, Any]]:
        folder = run_dir / "approvals"
        if not folder.is_dir() or (run_dir / "result.json").exists():
            return []
        out = []
        for request in sorted(folder.glob("*.request.json")):
            n = request.name.split(".", 1)[0]
            if not (folder / f"{n}.decision.json").exists():
                out.append({"run_id": run_dir.name, **json.loads(request.read_text())})
        return out

    @staticmethod
    def decide(run_dir: Path, n: int, approved: bool, by: str, note: str = "") -> dict[str, Any]:
        folder = run_dir / "approvals"
        if not (folder / f"{n}.request.json").exists():
            raise LookupError(f"no approval request {n} in run {run_dir.name}")
        if (run_dir / "result.json").exists():
            raise LookupError(f"run {run_dir.name} has already finished")
        decision = {"approved": approved, "by": by, "note": note[:500], "decided_at": _now()}
        tmp = folder / f".{n}.decision.{os.getpid()}.{time.monotonic_ns()}"
        tmp.write_text(json.dumps(decision))
        try:
            os.link(tmp, folder / f"{n}.decision.json")
        except FileExistsError as exc:
            raise LookupError(f"approval request {n} was already answered") from exc
        finally:
            tmp.unlink()
        return decision
