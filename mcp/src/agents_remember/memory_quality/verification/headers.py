"""Deterministic emitted BendTT declaration header scan and injective name mapping.

Contains exactly one line-header regex for emitted ``.bendtt`` text (zero Bend2 or Lean AST
parsers, lexers, expression parsers, or signature matchers). Normalizes line endings strictly on
``\\n`` (never ``str.splitlines()``), rejects ``opaque`` stubs and duplicate headers, and reuses
``formal_declaration_digest`` as the single source of truth for signature digests.
"""

from __future__ import annotations

import re
from typing import Final

from agents_remember.errors import VerificationError
from agents_remember.models.knowledge_files.formal import (
    CheckedDeclaration,
    formal_declaration_digest,
)

# Single permitted emitted .bendtt line-header regex (matches bend2/safe.ts::book_show).
_EMITTED_HEADER_RE: Final = re.compile(r"^(opaque\s+)?([^\s:]+)\s*:\s*(.+?)\s*=\s*$")
_HEX_DIGITS: Final = frozenset("0123456789abcdef")


def bendtt_name(name: str) -> str:
    """Injective Bend2 declaration name -> BendTT emitted name mapping (``safe.ts::name_tt``)."""

    out: list[str] = []
    for idx, ch in enumerate(name):
        if ch == "_":
            out.append("__")
        elif (
            ("A" <= ch <= "Z")
            or ("a" <= ch <= "z")
            or (idx > 0 and (("0" <= ch <= "9") or ch == "."))
        ):
            out.append(ch)
        else:
            out.append(f"_{ord(ch):x}_")
    return "".join(out)


def decode_bendtt_name(emitted: str) -> str:
    """Invert :func:`bendtt_name` on an emitted BendTT identifier."""

    out: list[str] = []
    idx = 0
    length = len(emitted)
    while idx < length:
        if emitted[idx] != "_":
            out.append(emitted[idx])
            idx += 1
            continue
        if idx + 1 < length and emitted[idx + 1] == "_":
            out.append("_")
            idx += 2
            continue
        end = emitted.find("_", idx + 1)
        hex_part = emitted[idx + 1 : end] if end != -1 else ""
        if hex_part and all(ch in _HEX_DIGITS for ch in hex_part):
            codepoint = int(hex_part, 16)
            if 0 <= codepoint <= 0x10FFFF:
                out.append(chr(codepoint))
                idx = end + 1
                continue
        out.append("_")
        idx += 1
    return "".join(out)


def scan_emitted_headers(emitted_text: str) -> tuple[CheckedDeclaration, ...]:
    """Scan unindented non-``#`` headers from emitted ``.bendtt`` text, failing closed on defects."""

    normalized = emitted_text.replace("\r\n", "\n").replace("\r", "\n")
    seen_emitted: set[str] = set()
    seen_names: set[str] = set()
    declarations: list[CheckedDeclaration] = []

    for line_no, line in enumerate(normalized.split("\n"), start=1):
        if not line or line[0] in {" ", "\t", "#"}:
            continue
        match = _EMITTED_HEADER_RE.match(line)
        if match is None:
            raise VerificationError(
                "malformed_emitted_header",
                f"unrecognized emitted BendTT header at line {line_no}: {line[:120]!r}",
            )
        opaque_prefix, emitted_name, signature_type = match.groups()
        if opaque_prefix is not None:
            raise VerificationError(
                "opaque_declaration_rejected",
                f"emitted BendTT declaration {emitted_name!r} at line {line_no} is opaque; "
                "opaque stubs are refused",
            )
        if emitted_name in seen_emitted:
            raise VerificationError(
                "duplicate_emitted_declaration",
                f"duplicate emitted BendTT declaration {emitted_name!r} at line {line_no}",
            )
        decoded_name = decode_bendtt_name(emitted_name)
        if decoded_name in seen_names:
            raise VerificationError(
                "duplicate_emitted_declaration",
                f"duplicate decoded Bend2 declaration {decoded_name!r} "
                f"(emitted as {emitted_name!r}) at line {line_no}",
            )
        seen_emitted.add(emitted_name)
        seen_names.add(decoded_name)
        declarations.append(
            CheckedDeclaration(
                name=decoded_name,
                emittedName=emitted_name,
                declarationDigest=formal_declaration_digest(emitted_name, signature_type),
            )
        )

    if not declarations:
        raise VerificationError(
            "empty_emitted_declarations",
            "emitted BendTT output declared zero checkable declarations",
        )
    return tuple(declarations)


__all__ = ["bendtt_name", "decode_bendtt_name", "scan_emitted_headers"]
