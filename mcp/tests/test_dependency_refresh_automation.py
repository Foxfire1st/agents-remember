"""Guards for the declared dependency policy and its refresh automation.

The policy page is only true while its carriers and automation say the same thing. These
tests read the declarations, the Renovate configuration, the fallback workflow and the
certification profile, and fail when one of them drifts from the documented rule.
"""

from __future__ import annotations

import hashlib
import json
import re
import tomllib
from pathlib import Path
from typing import Any

from agents_remember.certification.digests import content_digest

ROOT = Path(__file__).resolve().parents[2]
RENOVATE = ROOT / ".github/renovate.json5"
WORKFLOW = ROOT / ".github/workflows/dependency-refresh.yml"
WORKFLOWS = ROOT / ".github/workflows"
POLICY = ROOT / "docs/dependency-policy.md"
MAIN = ROOT / ".dagger/src/agents_remember_quality/main.py"
PROFILE = ROOT / "mcp/certification-profile-v1.json"
MCP_PYPROJECT = ROOT / "mcp/pyproject.toml"
MCP_LOCK = ROOT / "mcp/uv.lock"
DASHBOARD_PACKAGE = ROOT / "dashboard/package.json"
DASHBOARD_LOCK = ROOT / "dashboard/package-lock.json"
PLUGIN_PACKAGE = ROOT / "mcp/src/agents_remember/package_data/paseo_plugin/package.json"
HOST_CONTRACT = ROOT / "mcp/src/agents_remember/package_data/paseo_host/contract.json"

HOST_RULE = 'description: "The Paseo host contract takes no ordinary version update"'


def _playwright_pattern() -> str:
    """The custom manager's regex, read from the JSON5 string that carries it."""

    line = next(
        one.strip().rstrip(",")
        for one in RENOVATE.read_text(encoding="utf-8").splitlines()
        if "mcr" in one and "playwright" in one and one.strip().startswith('"')
    )
    return json.loads(line)


def _python_regex(pattern: str) -> str:
    """Renovate's ``(?<name>...)`` spelling in Python's ``(?P<name>...)`` form."""

    return re.sub(r"\(\?<([A-Za-z0-9_]+)>", r"(?P<\1>", pattern)


def _values(document: Any, key: str) -> list[Any]:
    """Every value under ``key`` in a nested JSON document."""

    if isinstance(document, dict):
        return [value for name, value in document.items() if name == key] + [
            found for value in document.values() for found in _values(value, key)
        ]
    if isinstance(document, list):
        return [found for value in document for found in _values(value, key)]
    return []


def test_the_playwright_regex_matches_the_module_and_the_profile() -> None:
    pattern = _python_regex(_playwright_pattern())

    for path in (MAIN, PROFILE):
        text = path.read_text(encoding="utf-8")
        match = re.search(pattern, text)
        assert match is not None, f"{path} is not matched by the Renovate docker manager"
        assert match.group("currentValue").endswith("-noble")
        assert re.fullmatch(r"[0-9a-f]{64}", match.group("currentDigest"))


def test_the_profile_digest_and_runtime_identity_carriers_match_the_image_reference() -> None:
    document = json.loads(PROFILE.read_text(encoding="utf-8"))
    references = _values(document, "imageReference")
    assert len(references) == 1
    reference = re.fullmatch(
        r"mcr\.microsoft\.com/playwright:([^@]+)@sha256:([0-9a-f]{64})", references[0]
    )
    assert reference is not None
    tag, digest = reference.groups()

    assert set(_values(document, "imageDigest")) == {digest}
    node_identities = {
        value
        for value in _values(document, "runtimeIdentity")
        if value.startswith("node-playwright-")
    }
    assert node_identities == {f"node-playwright-{tag}"}


def _module_playwright_image() -> str:
    """The concatenated ``PLAYWRIGHT_IMAGE`` constant from the Dagger quality module."""

    text = MAIN.read_text(encoding="utf-8")
    declaration = re.search(r"PLAYWRIGHT_IMAGE = \(\s*(.*?)\s*\)", text, re.DOTALL)
    assert declaration is not None
    parts = re.findall(r'"([^"]*)"', declaration.group(1))
    assert parts
    return "".join(parts)


def test_the_module_and_profile_playwright_carriers_agree() -> None:
    image = _module_playwright_image()
    module = re.fullmatch(r"mcr\.microsoft\.com/playwright:([^@]+)@sha256:([0-9a-f]{64})", image)
    assert module is not None
    module_tag, module_digest = module.groups()

    document = json.loads(PROFILE.read_text(encoding="utf-8"))
    references = _values(document, "imageReference")
    assert references == [image]
    reference = re.fullmatch(
        r"mcr\.microsoft\.com/playwright:([^@]+)@sha256:([0-9a-f]{64})", references[0]
    )
    assert reference is not None
    tag, digest = reference.groups()
    assert (module_tag, module_digest) == (tag, digest)
    assert set(_values(document, "imageDigest")) == {module_digest}
    node_identities = {
        value
        for value in _values(document, "runtimeIdentity")
        if value.startswith("node-playwright-")
    }
    assert node_identities == {f"node-playwright-{module_tag}"}


def test_the_profile_playwright_image_tracks_the_dashboard_lockfile() -> None:
    """The image's Playwright build must match the version the dashboard lock installs."""

    document = json.loads(PROFILE.read_text(encoding="utf-8"))
    references = _values(document, "imageReference")
    assert len(references) == 1
    reference = re.fullmatch(
        r"mcr\.microsoft\.com/playwright:v([^@]+)@sha256:([0-9a-f]{64})", references[0]
    )
    assert reference is not None
    tag, digest = reference.groups()

    lock = json.loads(DASHBOARD_LOCK.read_text(encoding="utf-8"))
    locked = lock["packages"]["node_modules/@playwright/test"]["version"]
    assert tag == f"{locked}-noble", (
        f"profile Playwright image tag {tag!r} does not match the dashboard lock's "
        f"@playwright/test {locked!r}"
    )
    assert set(_values(document, "imageDigest")) == {digest}
    node_identities = {
        value
        for value in _values(document, "runtimeIdentity")
        if value.startswith("node-playwright-")
    }
    assert node_identities == {f"node-playwright-v{tag}"}


def _two_lock_content_digest() -> str:
    return content_digest(
        {
            path.relative_to(ROOT).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in (DASHBOARD_LOCK, MCP_LOCK)
        }
    )


def test_the_profile_rail_lock_digests_track_both_runtime_lockfiles() -> None:
    document = json.loads(PROFILE.read_text(encoding="utf-8"))
    lock_digests = _values(document, "lockDigest")

    assert len(lock_digests) == 28
    assert set(lock_digests) == {_two_lock_content_digest()}


def test_every_workflow_uses_the_current_action_and_node_targets() -> None:
    paths = sorted(WORKFLOWS.glob("*.yml"))
    assert paths
    for path in paths:
        text = path.read_text(encoding="utf-8")
        checkouts = set(re.findall(r"uses:\s*actions/checkout@([^\s#]+)", text))
        setup_nodes = set(re.findall(r"uses:\s*actions/setup-node@([^\s#]+)", text))
        node_versions = set(re.findall(r"node-version:\s*[\"']?([^\"'\s#]+)", text))

        assert checkouts <= {"v7"}, f"{path} still uses {sorted(checkouts)}"
        assert setup_nodes <= {"v7"}, f"{path} still uses {sorted(setup_nodes)}"
        assert node_versions <= {"26"}, f"{path} still uses {sorted(node_versions)}"


def test_every_label_the_fallback_uses_is_created_by_the_fallback() -> None:
    workflow = WORKFLOW.read_text(encoding="utf-8")
    created = set(re.findall(r"gh label create\s+([A-Za-z0-9:_-]+)", workflow))
    used = set(re.findall(r"--(?:label|add-label)\s+([A-Za-z0-9:_-]+)", workflow))

    assert used <= created
    assert "dependency-refresh/weekly" in workflow


def test_the_host_contract_rule_allows_lockfile_maintenance_only() -> None:
    renovate = RENOVATE.read_text(encoding="utf-8")
    block = renovate.split(HOST_RULE, 1)[1].split("},", 1)[0]

    assert 'matchUpdateTypes: ["major", "minor", "patch", "pin", "digest"]' in block
    assert "lockFileMaintenance" not in block
    assert "lockFileMaintenance: {" in renovate
    assert "enabled: true" in renovate


def test_the_osv_action_is_pinned_by_a_commit_digest() -> None:
    workflow = WORKFLOW.read_text(encoding="utf-8")
    assert re.search(
        r"uses: google/osv-scanner-action/\.github/workflows/osv-scanner-reusable\.yml"
        r"@[0-9a-f]{40}\s+# v2\.7\.1",
        workflow,
    )


def test_declared_constraints_are_ranges_outside_the_documented_exact_pins() -> None:
    mcp = tomllib.loads(MCP_PYPROJECT.read_text(encoding="utf-8"))
    python_declared = list(mcp["project"]["dependencies"]) + list(
        mcp["project"]["optional-dependencies"]["dev"]
    )
    assert [one for one in python_declared if "==" in one] == ["dagger-io==0.21.12"]

    dashboard = json.loads(DASHBOARD_PACKAGE.read_text(encoding="utf-8"))
    dashboard_declared = {**dashboard["dependencies"], **dashboard["devDependencies"]}
    assert [
        name for name, value in dashboard_declared.items() if re.fullmatch(r"[0-9][^/]*", value)
    ] == []

    plugin = json.loads(PLUGIN_PACKAGE.read_text(encoding="utf-8"))
    exact = [
        f"{name}:{value}"
        for name, value in {
            **plugin.get("dependencies", {}),
            **plugin.get("devDependencies", {}),
        }.items()
        if re.fullmatch(r"[0-9][^/]*", value)
    ]
    # The plugin's one exact declaration is its SDK, and it names the host contract's version.
    host_version = json.loads(HOST_CONTRACT.read_text(encoding="utf-8"))["version"]
    assert exact == [f"@getpaseo/plugin:{host_version}"]


def test_the_policy_names_every_exact_carrier_it_keeps() -> None:
    policy = POLICY.read_text(encoding="utf-8")
    for token in (
        "CODEX_VERSION",
        "@getpaseo/plugin",
        "dagger-io",
        "o200k_base",
        "PLAYWRIGHT_VERSION",
        "imageDigest",
    ):
        assert token in policy
