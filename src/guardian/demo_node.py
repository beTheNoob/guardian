"""A JavaScript demo project ("cartjs") for both jobs, with an offline npm package folder and advisory feed.

cartjs depends on the made-up npm package tinytoken. 1.0.0 has a planted advisory; 2.0.0 fixes it
and renames sign/verify to encode/decode, so upgrading breaks the session module. Planted bugs in
the cart module exercise `guardian fix`.
"""

from __future__ import annotations

import io
import json
import tarfile
from pathlib import Path

from .demo import _git
from .ecosystems import npm_tarball_name

TINYTOKEN_JS_COMMON = """'use strict';
const crypto = require('crypto');

class InvalidToken extends Error {}

function b64(buf) {
  return Buffer.from(buf).toString('base64url');
}

function signature(body, key) {
  return b64(crypto.createHmac('sha256', key).update(body).digest());
}
"""

TINYTOKEN_JS_V1 = TINYTOKEN_JS_COMMON + """
function sign(payload, key) {
  const body = b64(JSON.stringify(payload));
  return `${body}.${signature(body, key)}`;
}

function verify(token, key) {
  const [body, sig] = token.split('.');
  if (sig !== signature(body, key)) {  // timing side channel
    throw new InvalidToken('bad signature');
  }
  return JSON.parse(Buffer.from(body, 'base64url').toString());
}

module.exports = { sign, verify, InvalidToken, version: '1.0.0' };
"""

TINYTOKEN_JS_V2 = TINYTOKEN_JS_COMMON + """
function encode(payload, key) {
  const body = b64(JSON.stringify(payload));
  return `${body}.${signature(body, key)}`;
}

function decode(token, key) {
  const [body, sig] = String(token).split('.');
  const expected = Buffer.from(signature(body || '', key));
  const given = Buffer.from(sig || '');
  if (given.length !== expected.length || !crypto.timingSafeEqual(given, expected)) {
    throw new InvalidToken('bad signature');
  }
  return JSON.parse(Buffer.from(body, 'base64url').toString());
}

module.exports = { encode, decode, InvalidToken, version: '2.0.0' };
"""

PACKAGE_JSON = {
    "name": "cartjs",
    "version": "1.0.0",
    "private": True,
    "description": "Cart and session helpers (Guardian demo project)",
    "scripts": {"test": "node --test"},
    "dependencies": {"tinytoken": "1.0.0"},
}

FILES: dict[str, str] = {
    ".gitignore": "node_modules/\n",
    "README.md": "# cartjs\n\nCart and session helpers. Run the tests with `npm test`.\n",
    ".guardian.toml": 'image = "node:20-slim"\ntest_command = "node --test"\n',
    "package.json": json.dumps(PACKAGE_JSON, indent=2) + "\n",
    "src/cart.js": """'use strict';

function subtotal(items) {
  return items.reduce((sum, item) => sum + item.price * item.qty, 0);
}

function applyCoupon(amount, percent) {
  if (percent < 0 || percent > 100) {
    throw new RangeError('percent must be between 0 and 100');
  }
  return Math.round(amount * (1 - percent / 100) * 100) / 100;
}

function itemCount(items) {
  return items.reduce((count, item) => count + item.qty, 0);
}

module.exports = { subtotal, applyCoupon, itemCount };
""",
    "src/session.js": """'use strict';
const tinytoken = require('tinytoken');

const SECRET = 'demo-secret-not-for-production';

function issueSession(userId) {
  return tinytoken.sign({ user: userId }, SECRET);
}

function readSession(token) {
  try {
    return tinytoken.verify(token, SECRET).user;
  } catch (err) {
    if (err instanceof tinytoken.InvalidToken) return null;
    throw err;
  }
}

module.exports = { issueSession, readSession };
""",
    "test/cart.test.js": """'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const { subtotal, applyCoupon, itemCount } = require('../src/cart');

const ITEMS = [{ price: 10, qty: 2 }, { price: 5.5, qty: 1 }];

test('subtotal', () => {
  assert.equal(subtotal(ITEMS), 25.5);
});

test('applyCoupon takes the percentage off', () => {
  assert.equal(applyCoupon(80, 25), 60);
  assert.equal(applyCoupon(19.99, 0), 19.99);
});

test('applyCoupon rejects bad percentages', () => {
  assert.throws(() => applyCoupon(10, 120), RangeError);
});

test('itemCount counts units, not lines', () => {
  assert.equal(itemCount(ITEMS), 3);
});
""",
    "test/session.test.js": """'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const { issueSession, readSession } = require('../src/session');

test('session roundtrip', () => {
  assert.equal(readSession(issueSession(42)), 42);
});

test('tampered session is rejected', () => {
  const [body, sig] = issueSession(42).split('.');
  assert.equal(readSession(`${body}.${sig.slice(0, -2)}xx`), null);
});
""",
}

NODE_BUGS = {
    1: ("src/cart.js", "amount * (1 - percent / 100)", "amount * percent / 100", "cart: simplify coupon maths"),
    2: ("src/cart.js", "count + item.qty", "count + 1", "cart: count cart lines"),
}

NODE_ADVISORY = {
    "schema_version": "1.6.0",
    "id": "GUARDIAN-DEMO-0003",
    "summary": "tinytoken (npm): signature check is not constant-time, allowing token forgery by timing",
    "details": "Demo advisory for Guardian's offline test feed. Not a real vulnerability record.",
    "affected": [{
        "package": {"ecosystem": "npm", "name": "tinytoken"},
        "ranges": [{"type": "SEMVER", "events": [{"introduced": "0"}, {"fixed": "2.0.0"}]}],
    }],
}

CI_WORKFLOW = """name: tests
on: [push, pull_request]
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-node@v4
        with:
          node-version: "20"
      - name: Install pinned packages from vendor/packages
        run: >-
          npm install --offline --no-save --no-package-lock --ignore-scripts
          $(node -p "Object.entries(require('./package.json').dependencies)
          .map(([n, v]) => 'vendor/packages/' + n + '-' + v + '.tgz').join(' ')")
      - run: node --test
"""


def build_npm_package(dest_dir: Path, name: str, version: str, index_js: str) -> Path:
    """Write an npm package tarball (the layout `npm pack` produces)."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    out = dest_dir / npm_tarball_name(name, version)
    files = {
        "package/package.json": json.dumps({"name": name, "version": version, "main": "index.js", "license": "MIT"}),
        "package/index.js": index_js,
    }
    with tarfile.open(out, "w:gz") as tar:
        for path, text in files.items():
            data = text.encode()
            info = tarfile.TarInfo(path)
            info.size = len(data)
            info.mtime = 1767225600
            info.mode = 0o644
            tar.addfile(info, io.BytesIO(data))
    return out


def build_node_demo(dest: Path, bug: int | None = None, with_ci: bool = False) -> tuple[Path, Path, Path]:
    """Create cartjs pinned to tinytoken 1.0.0 (optionally with a planted bug commit) and its offline feed.

    Returns (repo, package folder, advisories file). The feed lives in `<dest>-feed/`.
    """
    if bug is not None and bug not in NODE_BUGS:
        raise ValueError(f"unknown bug {bug}; choose one of {sorted(NODE_BUGS)}")
    if dest.exists() and any(dest.iterdir()):
        raise FileExistsError(f"{dest} is not empty")
    feed = dest.parent / f"{dest.name}-feed"
    packages = feed / "packages"
    build_npm_package(packages, "tinytoken", "1.0.0", TINYTOKEN_JS_V1)
    build_npm_package(packages, "tinytoken", "2.0.0", TINYTOKEN_JS_V2)
    advisories = feed / "advisories.json"
    advisories.write_text(json.dumps([NODE_ADVISORY], indent=2))

    dest.mkdir(parents=True, exist_ok=True)
    files = dict(FILES)
    if with_ci:
        files[".github/workflows/tests.yml"] = CI_WORKFLOW
        build_npm_package(dest / "vendor" / "packages", "tinytoken", "1.0.0", TINYTOKEN_JS_V1)
        build_npm_package(dest / "vendor" / "packages", "tinytoken", "2.0.0", TINYTOKEN_JS_V2)
    for rel, content in files.items():
        path = dest / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    _git(dest, "init", "--quiet", "-b", "main")
    _git(dest, "add", "--all")
    _git(dest, "commit", "--quiet", "-m", "cartjs with signed sessions")
    if bug is not None:
        rel, old, new, message = NODE_BUGS[bug]
        target = dest / rel
        text = target.read_text()
        if text.count(old) != 1:
            raise RuntimeError(f"bug {bug} does not apply cleanly")
        target.write_text(text.replace(old, new))
        _git(dest, "add", "--all")
        _git(dest, "commit", "--quiet", "-m", message)
    return dest, packages, advisories
