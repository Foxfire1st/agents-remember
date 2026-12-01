#!/usr/bin/env python3
"""Derive the explainer browser's Playwright version from the dashboard lock.

The dashboard's ``@playwright/test`` declaration is a caret range; its lock resolves the one
build the dashboard runs, and that resolution is the single source of the Playwright version
the explainer fetches. This script writes that version, and the entry it came from, into the
package data file the canvas module reads, so the shipped module carries no version literal.

    python3 scripts/sync-playwright-version.py           # write the generated lock
    python3 scripts/sync-playwright-version.py --check   # report drift without writing
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
DASHBOARD_LOCK = REPO_ROOT / "dashboard/package-lock.json"
TARGET = REPO_ROOT / "mcp/src/agents_remember/package_data/canvas/explainer-browser.lock.json"
SCHEMA = "ar-explainer-browser-lock/v1"
PACKAGE = "playwright"


def generated_document() -> dict[str, str]:
    """The package data the canvas module reads, derived from the dashboard lock."""

    lock = json.loads(DASHBOARD_LOCK.read_text(encoding="utf-8"))
    entry = lock["packages"][f"node_modules/{PACKAGE}"]
    version = entry["version"]
    if lock["packages"]["node_modules/@playwright/test"]["version"] != version:
        raise SystemExit(
            "the dashboard lock resolves @playwright/test and playwright to different builds"
        )
    return {
        "schema": SCHEMA,
        "source": DASHBOARD_LOCK.relative_to(REPO_ROOT).as_posix(),
        "package": PACKAGE,
        "version": version,
        "resolved": entry["resolved"],
        "integrity": entry["integrity"],
    }


def render(document: dict[str, str]) -> str:
    return json.dumps(document, indent=2) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Report drift without writing.")
    args = parser.parse_args()

    expected = render(generated_document())
    if args.check:
        current = TARGET.read_text(encoding="utf-8") if TARGET.is_file() else ""
        if current == expected:
            print("explainer-browser lock is current.")
            return 0
        print(
            "explainer-browser lock is stale: run scripts/sync-playwright-version.py",
            file=sys.stderr,
        )
        return 1
    TARGET.parent.mkdir(parents=True, exist_ok=True)
    TARGET.write_text(expected, encoding="utf-8")
    print(f"wrote {TARGET.relative_to(REPO_ROOT).as_posix()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
