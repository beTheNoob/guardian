import json

import pytest

from guardian.advisories import Pin, Upgrade, affecting, plan_upgrades
from guardian.config import DEFAULT_PROTECTED_PATHS, RepoConfig
from guardian.ecosystems import Npm, Python, detect, npm_tarball_name
from guardian.policy import matches_any

PACKAGE_JSON = json.dumps({
    "name": "app",
    "dependencies": {"left-pad": "1.3.0", "@scope/lib": "2.0.0-beta.1", "express": "^4.18.0"},
    "devDependencies": {"mocha": "10.2.0", "local": "file:../local"},
}, indent=2) + "\n"


def test_npm_parse_takes_exact_versions_only():
    pins, skipped = Npm().parse(PACKAGE_JSON)
    assert [(p.name, p.version) for p in pins] == [("left-pad", "1.3.0"), ("@scope/lib", "2.0.0-beta.1"), ("mocha", "10.2.0")]
    assert skipped == ["express@^4.18.0", "local@file:../local"]


def test_npm_rewrite_keeps_order_and_indent():
    up = Upgrade(Pin("mocha", "10.2.0", 0), "10.2.1", ecosystem="npm")
    out = Npm().rewrite(PACKAGE_JSON, [up])
    data = json.loads(out)
    assert data["devDependencies"]["mocha"] == "10.2.1" and data["dependencies"]["left-pad"] == "1.3.0"
    assert list(data) == ["name", "dependencies", "devDependencies"] and out.startswith('{\n  "name"')


def test_npm_install_commands(tmp_path):
    (tmp_path / "package.json").write_text(PACKAGE_JSON)
    npm, repo = Npm(), RepoConfig()
    offline = npm.install_command(tmp_path, repo, "/pk", update_lock=False)
    assert "--offline" in offline and "--ignore-scripts" in offline
    assert "/pk/left-pad-1.3.0.tgz" in offline and "/pk/scope-lib-2.0.0-beta.1.tgz" in offline
    assert npm.install_command(tmp_path, repo, None, update_lock=False).startswith("npm install --ignore-scripts")
    (tmp_path / "package-lock.json").write_text("{}")
    assert npm.install_command(tmp_path, repo, None, update_lock=False).startswith("npm ci --ignore-scripts")
    assert npm.install_command(tmp_path, repo, None, update_lock=True).startswith("npm install --ignore-scripts")


def test_python_install_is_wheels_only(tmp_path):
    cmd = Python().install_command(tmp_path, RepoConfig(), "/wheels", update_lock=False)
    assert "--only-binary=:all:" in cmd and "--no-index --find-links /wheels" in cmd


def test_detect(tmp_path):
    assert detect(tmp_path, RepoConfig()) == []
    (tmp_path / "package.json").write_text("{}")
    (tmp_path / "requirements.txt").write_text("")
    assert [e.label for e in detect(tmp_path, RepoConfig())] == ["Python", "JavaScript"]


def test_npm_names_are_case_sensitive_and_semver_ranges_work():
    rec = {"id": "N", "affected": [{"package": {"ecosystem": "npm", "name": "Lib"},
                                    "ranges": [{"type": "SEMVER", "events": [{"introduced": "0"}, {"fixed": "1.2.0"}]}]}]}
    assert affecting(rec, "Lib", "1.1.0", "npm").fixed == "1.2.0"
    assert affecting(rec, "lib", "1.1.0", "npm") is None
    assert affecting(rec, "Lib", "1.1.0", "PyPI") is None


def test_plan_passes_ecosystem_to_source():
    seen = []

    class Source:
        def records(self, name, version, ecosystem="PyPI"):
            seen.append(ecosystem)
            return []

    plan_upgrades([Pin("x", "1.0.0", 0)], Source(), "npm")
    assert seen == ["npm"]


def test_tarball_names():
    assert npm_tarball_name("@scope/pkg", "1.2.3") == "scope-pkg-1.2.3.tgz"
    assert npm_tarball_name("pkg", "1.2.3") == "pkg-1.2.3.tgz"


@pytest.mark.parametrize("path", [
    "src/cart.test.js", "src/cart.spec.ts", "web/__tests__/App.tsx", "test/cart.test.js", "test/helpers.js",
    "pkg/server_test.go", "pkg/testdata/in.json", "src/test/java/AppTest.java", "jest.config.js",
    "package.json", "web/package-lock.json", "yarn.lock", "go.mod", "go.sum", "pom.xml", "build.gradle.kts",
    "Cargo.lock",
])
def test_other_languages_tests_and_manifests_are_protected(path):
    assert matches_any(path, DEFAULT_PROTECTED_PATHS)


@pytest.mark.parametrize("path", ["src/cart.js", "src/main/java/App.java", "pkg/server.go", "src/lib.rs", "contest.py"])
def test_source_files_stay_editable(path):
    assert not matches_any(path, DEFAULT_PROTECTED_PATHS)
