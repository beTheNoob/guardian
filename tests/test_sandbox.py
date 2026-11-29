import subprocess
import threading
import time

from guardian.killswitch import KillSwitch
from guardian.sandbox import DockerSandbox, LocalSandbox, truncate

from .conftest import requires_docker


def test_local_sandbox_runs_and_times_out(tmp_path):
    box = LocalSandbox(tmp_path, KillSwitch(tmp_path / "home", "r"))
    assert box.run("echo hello", 10).output.strip() == "hello"
    result = box.run("sleep 20", 1)
    assert result.timed_out and not result.ok and result.duration_s < 5


def test_local_sandbox_hides_credentials(tmp_path, monkeypatch):
    monkeypatch.setenv("GUARDIAN_LLM_API_KEY", "should-not-leak")
    monkeypatch.setenv("GITHUB_TOKEN", "should-not-leak")
    out = LocalSandbox(tmp_path, KillSwitch(tmp_path / "home", "r")).run("env", 10).output
    assert "should-not-leak" not in out


def test_local_kill_stops_command_mid_run(tmp_path):
    home = tmp_path / "home"
    box = LocalSandbox(tmp_path, KillSwitch(home, "r1"))
    threading.Timer(0.5, KillSwitch.trigger, args=(home, "r1")).start()
    started = time.monotonic()
    result = box.run("sleep 30", 60)
    assert result.killed and time.monotonic() - started < 3


def test_truncate_keeps_head_and_tail():
    text = "A" * 100 + "B" * 100
    out = truncate(text, 40)
    assert out.startswith("A" * 10) and out.endswith("B" * 30) and "omitted" in out


@requires_docker
def test_docker_sandbox_has_no_network_and_is_killable(tmp_path):
    home = tmp_path / "home"
    box = DockerSandbox(tmp_path, "guardian-sandbox:py312", KillSwitch(home, "r2"), "r2")
    net = box.run("python -c \"import socket; socket.create_connection(('1.1.1.1', 53), timeout=3)\"", 30)
    assert not net.ok and "unreachable" in net.output.lower()
    threading.Timer(1.5, KillSwitch.trigger, args=(home, "r2")).start()
    started = time.monotonic()
    result = box.run("sleep 60", 120)
    assert result.killed and time.monotonic() - started < 15
    leftover = subprocess.run(["docker", "ps", "-q", "--filter", "name=guardian-r2-"], capture_output=True, text=True)
    assert leftover.stdout.strip() == ""
