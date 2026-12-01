"""Assertions for the typed refusal the task-doc MCP boundary answers (INV-QK7114).

Since DEP-L5 (f2cb9a952) the boundary answers a refusal instead of raising: the payload carries
``ok: false`` with the refusal code (also in ``status``) and its ``detail``. Tests of the payload
builders assert that payload; tests of a direct domain caller keep their raise.
"""

from __future__ import annotations

import os
import re
from typing import Any


def refused(answer: dict[str, Any], match: str, code: str | None = None) -> dict[str, Any]:
    """Assert one typed refusal: not ok, the refusal code (also the status), and the detail text.

    ``code`` is the adapter's exact refusal code; every repaired test passes it. It stays optional
    only so a caller can learn the code with ``REFUSAL_DEBUG=1`` before pinning it.
    """

    assert answer.get("ok") is False, answer
    actual = answer.get("code")
    if os.environ.get("REFUSAL_DEBUG"):
        print(f"REFUSAL code={actual!r} detail={str(answer.get('detail') or '')!r}")
    assert isinstance(actual, str) and actual.strip(), answer
    assert answer.get("status") == actual, answer
    if code is not None:
        assert actual == code, (actual, code, answer)
    detail = str(answer.get("detail") or "")
    assert re.search(match, detail), detail
    if os.environ.get("REFUSAL_DEBUG"):
        print(f"REFUSAL code={actual!r} detail={detail!r}")
    return answer


def refusal_message(answer: dict[str, Any]) -> str:
    """The refusal's human detail, for the tests that assert substrings of the old exception text."""

    assert answer.get("ok") is False, answer
    return str(answer.get("detail") or "")
