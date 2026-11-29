import json

from guardian.audit import AuditLog, read_events, verify_chain


def test_events_are_chained_and_verifiable(tmp_path):
    log = AuditLog(tmp_path / "events.jsonl", "run-1")
    for i in range(5):
        log.emit("step", n=i)
    ok, count, _ = verify_chain(tmp_path / "events.jsonl")
    assert ok and count == 5
    assert [e["data"]["n"] for e in read_events(tmp_path / "events.jsonl", after_seq=2)] == [2, 3, 4]


def test_editing_an_event_breaks_the_chain(tmp_path):
    path = tmp_path / "events.jsonl"
    log = AuditLog(path, "run-1")
    log.emit("tool.call", tool="read_file")
    log.emit("tool.call", tool="replace_in_file")
    lines = path.read_text().splitlines()
    event = json.loads(lines[0])
    event["data"]["tool"] = "something_else"
    lines[0] = json.dumps(event)
    path.write_text("\n".join(lines) + "\n")
    ok, _, message = verify_chain(path)
    assert not ok and "line 1" in message


def test_deleting_an_event_breaks_the_chain(tmp_path):
    path = tmp_path / "events.jsonl"
    log = AuditLog(path, "run-1")
    for i in range(3):
        log.emit("e", i=i)
    lines = path.read_text().splitlines()
    path.write_text("\n".join([lines[0], lines[2]]) + "\n")
    ok, count, message = verify_chain(path)
    assert not ok and count == 1 and "chain broken" in message


def test_secrets_and_token_shapes_are_redacted(tmp_path):
    path = tmp_path / "events.jsonl"
    log = AuditLog(path, "run-1", secrets=["my-configured-secret-value"])
    log.emit("x", text="key=my-configured-secret-value", nested={"t": ["ghp_" + "a" * 36]}, other="AIza" + "b" * 35)
    raw = path.read_text()
    assert "my-configured-secret-value" not in raw
    assert "ghp_" not in raw and "AIza" not in raw
    assert raw.count("***") == 3


def test_listener_failure_does_not_break_logging(tmp_path):
    log = AuditLog(tmp_path / "events.jsonl", "run-1")
    log.subscribe(lambda e: 1 / 0)
    log.emit("e")
    assert verify_chain(tmp_path / "events.jsonl")[0]
