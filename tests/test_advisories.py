import json

import httpx
import pytest

from guardian.advisories import (
    AdvisoryError, FileAdvisories, OSVClient, Pin, affecting, parse_requirements, plan_upgrades, rewrite_requirements,
)


def record(name="lib", events=None, versions=None, id="ADV-1"):
    affected = {"package": {"ecosystem": "PyPI", "name": name}}
    if events is not None:
        affected["ranges"] = [{"type": "ECOSYSTEM", "events": events}]
    if versions is not None:
        affected["versions"] = versions
    return {"id": id, "aliases": ["CVE-0000-0001"], "summary": "bad", "affected": [affected]}


def test_parse_requirements_takes_only_exact_pins():
    text = "# deps\nRequests==2.19.0  # http\nflask>=2\n-r other.txt\nfoo[bar]==1.0\nbaz==1.0,!=1.1\n\nqux == 3.0 ; python_version>'3'\n"
    pins, skipped = parse_requirements(text)
    assert [(p.name, p.version, p.line_no) for p in pins] == [("Requests", "2.19.0", 2), ("foo", "1.0", 5), ("qux", "3.0", 8)]
    assert skipped == ["flask>=2", "-r other.txt", "baz==1.0,!=1.1"]


@pytest.mark.parametrize("version,expected_fix", [("1.0", "1.5"), ("1.4.9", "1.5"), ("2.1", "2.3")])
def test_affecting_finds_the_fix_for_the_matching_range(version, expected_fix):
    events = [{"introduced": "0"}, {"fixed": "1.5"}, {"introduced": "2.0"}, {"fixed": "2.3"}]
    adv = affecting(record(events=events), "lib", version)
    assert adv is not None and adv.fixed == expected_fix and adv.aliases == ("CVE-0000-0001",)


@pytest.mark.parametrize("version", ["1.5", "1.9", "2.3", "not-a-version"])
def test_versions_outside_ranges_are_not_affected(version):
    events = [{"introduced": "0"}, {"fixed": "1.5"}, {"introduced": "2.0"}, {"fixed": "2.3"}]
    assert affecting(record(events=events), "lib", version) is None


def test_open_ended_and_last_affected_ranges_have_no_fix():
    assert affecting(record(events=[{"introduced": "1.0"}]), "lib", "3.0").fixed is None
    assert affecting(record(events=[{"introduced": "0"}, {"last_affected": "1.2"}]), "lib", "1.2").fixed is None
    assert affecting(record(events=[{"introduced": "0"}, {"last_affected": "1.2"}]), "lib", "1.3") is None


def test_names_are_normalized_and_other_packages_ignored():
    rec = record(name="Zope.Interface", events=[{"introduced": "0"}, {"fixed": "5"}])
    assert affecting(rec, "zope-interface", "4") is not None
    assert affecting(rec, "zope-interfacex", "4") is None
    npm = {"id": "X", "affected": [{"package": {"ecosystem": "npm", "name": "lib"}, "versions": ["1.0"]}]}
    assert affecting(npm, "lib", "1.0") is None


def test_explicit_version_list():
    assert affecting(record(versions=["1.0", "1.1"]), "lib", "1.1") is not None


class Feed:
    def __init__(self, records):
        self._records = records

    def records(self, name, version, ecosystem="PyPI"):
        return self._records


def test_plan_picks_the_lowest_version_fixing_every_advisory():
    feed = Feed([
        record(events=[{"introduced": "0"}, {"fixed": "1.2"}], id="A"),
        record(events=[{"introduced": "0"}, {"fixed": "1.4"}], id="B"),
        record(name="other", events=[{"introduced": "0"}, {"fixed": "9"}], id="C"),
    ])
    plans = plan_upgrades([Pin("lib", "1.0", 1), Pin("safe", "1.0", 2)], feed)
    assert len(plans) == 1 and plans[0].target == "1.4" and [a.id for a in plans[0].advisories] == ["A", "B"]


def test_plan_without_fix_is_unfixable():
    feed = Feed([record(events=[{"introduced": "0"}, {"fixed": "1.2"}], id="A"),
                 record(events=[{"introduced": "0"}], id="B")])
    plans = plan_upgrades([Pin("lib", "1.0", 1)], feed)
    assert plans[0].target is None and not plans[0].fixable


def test_rewrite_changes_only_the_pinned_line():
    text = "a==1.0  # keep\nlib==1.0\nlib2==1.0\n"
    feed = Feed([record(events=[{"introduced": "0"}, {"fixed": "1.4"}])])
    plans = plan_upgrades(parse_requirements(text)[0], feed)
    assert rewrite_requirements(text, plans) == "a==1.0  # keep\nlib==1.4\nlib2==1.0\n"


def test_file_source(tmp_path):
    path = tmp_path / "feed.json"
    path.write_text(json.dumps({"vulns": [record()]}))
    assert FileAdvisories(path).records("lib", "1") == [record()]
    path.write_text("not json")
    with pytest.raises(AdvisoryError):
        FileAdvisories(path)


def test_osv_client_paginates_and_reports_errors():
    seen = []

    def handler(request):
        body = json.loads(request.content)
        seen.append(body)
        assert body["package"] == {"name": "lib", "ecosystem": "PyPI"} and body["version"] == "1.0"
        if "page_token" not in body:
            return httpx.Response(200, json={"vulns": [record(id="A")], "next_page_token": "t"})
        return httpx.Response(200, json={"vulns": [record(id="B")]})

    client = OSVClient(transport=httpx.MockTransport(handler))
    assert [r["id"] for r in client.records("lib", "1.0")] == ["A", "B"]
    assert seen[1]["page_token"] == "t"
    failing = OSVClient(transport=httpx.MockTransport(lambda r: httpx.Response(503)))
    with pytest.raises(AdvisoryError, match="HTTP 503"):
        failing.records("lib", "1.0")
