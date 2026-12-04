"""Verify JSON repair for LLM output containing LaTeX.

The reviewer node failed with "Invalid \\escape" because the model emitted
LaTeX commands such as `\\min` and `\\frac` inside JSON strings. These must
survive the repair *unchanged* - decoding `\\frac` as a form feed silently
corrupts the content.
"""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.graph.nodes import _parse_llm_json, _parse_llm_object  # noqa: E402

CASES = [
    # (name, raw, expected dict)
    (
        "latex min",
        '{"assessment": "the \\min objective is \\frac-like", "ok": true}',
        {"assessment": "the \\min objective is \\frac-like", "ok": True},
    ),
    (
        "latex commands",
        '{"a": "\\text{important} \\mathbf{x} \\nabla \\begin{itemize} \\end{itemize}"}',
        {"a": "\\text{important} \\mathbf{x} \\nabla \\begin{itemize} \\end{itemize}"},
    ),
    (
        "latex plus real newline escape",
        '{"a": "line1\\nline2 \\frac{1}{2}"}',
        {"a": "line1\nline2 \\frac{1}{2}"},
    ),
    (
        "unicode escape kept",
        '{"a": "caf\\u00e9"}',
        {"a": "café"},
    ),
    (
        "escaped quote kept",
        '{"a": "say \\"hi\\""}',
        {"a": 'say "hi"'},
    ),
    (
        "fenced json",
        '```json\n{"a": 1}\n```',
        {"a": 1},
    ),
    (
        "trailing comma",
        '{"a": 1, "b": [1, 2,],}',
        {"a": 1, "b": [1, 2]},
    ),
    (
        "python literal",
        "{'a': 1, 'b': True}",
        {"a": 1, "b": True},
    ),
    (
        "valid json untouched",
        '{"a": 1, "b": [1, 2], "c": {"d": null}}',
        {"a": 1, "b": [1, 2], "c": {"d": None}},
    ),
    (
        "nested latex in array",
        '{"items": ["\\alpha", "\\beta"], "n": 2}',
        {"items": ["\\alpha", "\\beta"], "n": 2},
    ),
]

failures = []
for name, raw, expected in CASES:
    obj, err = _parse_llm_json(raw, context=name)
    if obj is None:
        failures.append(f"{name}: parse failed -> {err}")
        continue
    if obj != expected:
        failures.append(f"{name}: got {obj!r}, expected {expected!r}")
    else:
        print(f"OK   {name}")

# Genuinely broken JSON must still fail (no silent garbage).
obj, err = _parse_llm_json('{"a": ', context="broken")
if obj is not None:
    failures.append(f"broken json was parsed as {obj!r}")
else:
    print("OK   broken json rejected")

# A backslash that starts a word must stay a backslash, never a control char.
obj, _ = _parse_llm_json('{"a": "\\frac"}', context="frac")
if obj and any(ord(c) < 0x20 for c in obj["a"]):
    failures.append(f"control char leaked into value: {obj['a']!r}")
else:
    print("OK   no control characters leaked")

# Reader/extractor agents index the parsed result with string keys, so a
# list-wrapped object used to crash with "list indices must be integers".
if _parse_llm_object('{"paper_id": "x"}', context="obj") != {"paper_id": "x"}:
    failures.append("plain object not returned")
else:
    print("OK   plain object parsed")

if _parse_llm_object('[{"paper_id": "x"}]', context="obj") != {"paper_id": "x"}:
    failures.append("single-element list not unwrapped")
else:
    print("OK   list-wrapped object unwrapped")

for bad in ('[]', '[{"a": 1}, {"b": 2}]', '"text"'):
    try:
        _parse_llm_object(bad, context="obj")
    except ValueError:
        print(f"OK   rejected non-object {bad[:20]}")
    else:
        failures.append(f"non-object was accepted: {bad[:40]}")

# The __LLM_FAILURE__ contract must surface as a parse error, not a crash.
try:
    _parse_llm_object("__LLM_FAILURE__: quota", context="obj")
except ValueError as exc:
    if "__LLM_FAILURE__" not in str(exc):
        failures.append(f"failure contract lost: {exc}")
    else:
        print("OK   failure contract surfaced")
else:
    failures.append("failure contract was accepted as an object")

# call_llm()'s synthetic error object must not be treated as paper content
# (it used to be cached, so the paper was never retried).
try:
    _parse_llm_object(
        '{"error": "Invalid JSON from LLM after 3 attempts", "_llm_failure": true}',
        context="obj",
    )
except ValueError as exc:
    if "gave up" not in str(exc):
        failures.append(f"exhaustion marker lost: {exc}")
    else:
        print("OK   llm exhaustion marker surfaced")
else:
    failures.append("llm exhaustion marker was accepted as content")

if failures:
    print()
    for f in failures:
        print("FAIL", f)
    sys.exit(1)

print()
print("all JSON repair cases passed")
