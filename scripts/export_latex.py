#!/usr/bin/env python3
r"""Convert the SurGen Markdown deliverable into LaTeX using Pandoc.

Features:
- Reads ``output/survey.md`` (canonical ``[@P001]`` citation keys).
- Builds a BibTeX file from the theme's papers in PostgreSQL, so titles,
  authors and years do not degrade to placeholders.
- Supports Pandoc markdown extensions for tables/math/figures.
- Normalizes LaTeX-style ``\cite{...}`` to Pandoc ``[@...]``.
- Optionally compiles the result to PDF with ``latexmk``.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Iterable

import pypandoc

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.diagram_utils import convert_ascii_trees_to_mermaid, mermaid_tree_to_latex  # noqa: E402

_LATEX_SPECIAL = {
    "\\": r"\\textbackslash{}",
    "&": r"\\&",
    "%": r"\\%",
    "$": r"\\$",
    "#": r"\\#",
    "_": r"\\_",
    "{": r"\\{",
    "}": r"\\}",
    "~": r"\\textasciitilde{}",
    "^": r"\\textasciicircum{}",
    "<": r"\\textless{}",
    ">": r"\\textgreater{}",
}
_LATEX_RE = re.compile("|".join(re.escape(k) for k in _LATEX_SPECIAL))


def _escape_latex_text(value: str) -> str:
    return _LATEX_RE.sub(lambda m: _LATEX_SPECIAL[m.group(0)], value)


def _extract_ids_from_cites(text: str) -> set[str]:
    ids: set[str] = set()

    def _is_crossref_label(label: str) -> bool:
        return label.startswith(("fig:", "tbl:", "tab:", "eq:", "sec:"))

    # Pandoc citations: [@id; @id2]
    for bracket in re.findall(r"\[([^\]]+)\]", text):
        for cid in re.findall(r"@([A-Za-z0-9_:\-.]+)", bracket):
            if not _is_crossref_label(cid):
                ids.add(cid)

    # Bare inline @id
    for cid in re.findall(r"(?<!\w)@([A-Za-z0-9_:\-.]+)", text):
        if not _is_crossref_label(cid):
            ids.add(cid)

    # LaTeX style \cite{a,b}
    for chunk in re.findall(r"\\cite\{([^}]+)\}", text):
        for cid in chunk.split(","):
            clean = cid.strip()
            if clean:
                ids.add(clean)

    return ids


def _load_citation_map(path: Path | None) -> dict[str, str]:
    """Load canonical->source citation map from JSON file."""
    if path is None or not path.exists():
        return {}
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    if not isinstance(obj, dict):
        return {}
    if isinstance(obj.get("canonical_to_source"), dict):
        obj = obj["canonical_to_source"]

    out: dict[str, str] = {}
    for k, v in obj.items():
        ks = str(k).strip()
        vs = _safe_bib_id(str(v).strip())
        if ks and vs:
            out[ks] = vs
    return out


def _extract_title_abstract_and_body_core(
    markdown_text: str,
    *,
    strip_from_body: bool,
) -> tuple[str | None, str | None, str]:
    """Extract title/abstract and optionally strip them from markdown body."""
    title: str | None = None
    abstract: str | None = None
    text = markdown_text

    # Prefer YAML front matter metadata when available.
    if text.startswith("---\n"):
        end_idx = text.find("\n---\n", 4)
        if end_idx != -1:
            yaml_block = text[4:end_idx]
            title_match = re.search(r'(?mi)^title:\s*"?(.+?)"?\s*$', yaml_block)
            if title_match:
                title = title_match.group(1).strip()

            abs_match = re.search(r"(?mis)^abstract:\s*\|\s*\n(?P<body>(?:\s{2}.+\n?)*)", yaml_block)
            if abs_match:
                raw_lines = [ln[2:] if ln.startswith("  ") else ln for ln in abs_match.group("body").splitlines()]
                abstract = "\n".join(raw_lines).strip() or None

            if strip_from_body:
                text = text[end_idx + 5 :].lstrip()

    # Fallback to heading-based extraction.
    lines = text.splitlines()
    first_nonempty = next((i for i, ln in enumerate(lines) if ln.strip()), None)
    if title is None and first_nonempty is not None:
        m = re.match(r"^#\s+(.+?)\s*$", lines[first_nonempty].strip())
        if m:
            title = m.group(1).strip()
            if strip_from_body:
                del lines[first_nonempty]
                while first_nonempty < len(lines) and not lines[first_nonempty].strip():
                    del lines[first_nonempty]

    abs_start = -1
    abs_level = 0
    for idx, line in enumerate(lines):
        hm = re.match(r"^(#{1,3})\s+abstract\s*$", line.strip(), flags=re.IGNORECASE)
        if hm:
            abs_start = idx
            abs_level = len(hm.group(1))
            break

    if abs_start >= 0:
        j = abs_start + 1
        while j < len(lines) and not lines[j].strip():
            j += 1

        para: list[str] = []
        k = j
        while k < len(lines):
            line = lines[k]
            hm = re.match(r"^(#{1,6})\s+", line.strip())
            if hm and len(hm.group(1)) <= abs_level:
                break
            if not line.strip() and para:
                break
            if line.strip():
                para.append(line.strip())
            k += 1

        if para:
            abstract = " ".join(para).strip()

        if strip_from_body:
            abs_end = len(lines)
            for t in range(abs_start + 1, len(lines)):
                hm = re.match(r"^(#{1,6})\s+", lines[t].strip())
                if hm and len(hm.group(1)) <= abs_level:
                    abs_end = t
                    break
            del lines[abs_start:abs_end]

    body = "\n".join(lines).strip() + "\n"
    return title, abstract, body


def _extract_title_and_abstract_metadata(markdown_text: str) -> tuple[str | None, str | None]:
    """Extract title/abstract metadata, preferring YAML front matter."""
    title, abstract, _ = _extract_title_abstract_and_body_core(markdown_text, strip_from_body=False)
    return title, abstract


def _extract_title_abstract_and_body(markdown_text: str) -> tuple[str | None, str | None, str]:
    """Extract title/abstract from body headings and return cleaned survey body."""
    return _extract_title_abstract_and_body_core(markdown_text, strip_from_body=True)


def _enforce_latex_title_abstract_and_hierarchy(
    latex: str,
    markdown_text: str,
    title: str | None,
    abstract: str | None,
) -> str:
    """Ensure title/abstract exist in TeX and heading hierarchy reflects markdown."""
    final_title = title or "Large Language Models for Automated Academic Survey Generation"

    # Ensure title command exists.
    if "\\title{" not in latex:
        title_cmd = f"\\title{{{_escape_latex_text(final_title)}}}\n"
        if "\\author{" in latex:
            latex = latex.replace("\\author{", title_cmd + "\\author{", 1)
        elif "\\begin{document}" in latex:
            latex = latex.replace("\\begin{document}", title_cmd + "\\begin{document}", 1)

    # Ensure \maketitle is present.
    if "\\maketitle" not in latex and "\\begin{document}" in latex:
        latex = latex.replace("\\begin{document}", "\\begin{document}\n\\maketitle", 1)

    # Normalize abstract block.
    if "\\begin{abstract}" not in latex:
        latex = latex.replace("\\end{abstract}", "")
        if abstract:
            abs_body = _escape_latex_text(abstract)
            abs_block = f"\\begin{{abstract}}\n{abs_body}\n\\end{{abstract}}\n"
            if "\\maketitle" in latex:
                latex = latex.replace("\\maketitle", "\\maketitle\n" + abs_block, 1)
            elif "\\begin{document}" in latex:
                latex = latex.replace("\\begin{document}", "\\begin{document}\n" + abs_block, 1)

    # Enforce hierarchy: markdown H3 headings should become \subsection in TeX.
    h3_titles: list[str] = []
    for ln in markdown_text.splitlines():
        m = re.match(r"^###\s+(.+?)\s*$", ln)
        if m:
            h3_titles.append(m.group(1).strip())

    for h3 in h3_titles:
        pattern = r"\\section\{" + re.escape(h3) + r"\}"
        latex = re.sub(pattern, lambda _: r"\subsection{" + h3 + "}", latex)

    return latex


# --- Table fitting -----------------------------------------------------------
#
# Pandoc emits longtables with equal-width ``p{}`` columns, which is fine for
# grid tables but produces very tall output for pipe tables. Older versions of
# this converter then collapsed the column spec to ``lll``, so any table wider
# than the text block ran off the page. The helpers below estimate a table's
# natural width, wrap cells when that keeps the table on one page, and rotate
# the table 90 degrees onto a landscape page when it is genuinely too wide.

_TEXT_WIDTH_PT = 468.0    # 6.5in text block (letterpaper, 1in margins)
_TEXT_HEIGHT_PT = 648.0   # 9in text block
_TABCOLSEP_PT = 6.0
_TABLE_FONT_STEPS = (
    # (font command, approximate average glyph width in pt, line height in pt)
    (r"\small", 5.0, 12.5),
    (r"\footnotesize", 4.6, 11.5),
    (r"\scriptsize", 4.1, 10.5),
    (r"\tiny", 3.7, 9.5),
)


def _cell_stats(value: str) -> tuple[int, int]:
    """Return ``(visible char count, longest word)`` for a LaTeX table cell."""
    text = re.sub(
        r"\\(?:cite[tp]?|citealp|citeauthor|citeyear|ref|eqref|label)\*?\{[^}]*\}",
        "",
        value,
    )
    # Drop remaining commands but keep their argument text where possible.
    text = re.sub(r"\\[A-Za-z]+\*?(?:\[[^\]]*\])?", "", text)
    text = text.replace("{", "").replace("}", "").replace("$", "")
    text = re.sub(r"\s+", " ", text).strip()
    words = [word for word in re.split(r"[\s/]+", text) if word]
    return len(text), max((len(word) for word in words), default=0)


def _split_table_row(row: str) -> list[str]:
    """Split a LaTeX row on unescaped ``&`` separators."""
    body = re.sub(r"\\\\\s*$", "", row.strip()).strip()
    return [cell.strip() for cell in re.split(r"(?<!\\)&", body)]


def _format_table_row(cells: list[str]) -> str:
    return " & ".join(cell.strip() for cell in cells) + r" \\"


def _plan_table(
    width_pt: float,
    rows: list[list[str]],
    char_pt: float,
) -> tuple[list[float], int, int, int] | None:
    """Plan proportional columns that fit ``width_pt``.

    Returns ``(column_widths, content_width, total_lines, max_lines)`` or
    ``None`` when the longest unbreakable word is wider than its minimum
    column.
    """
    ncols = len(rows[0])
    content = width_pt - 2.0 * _TABCOLSEP_PT * ncols
    if ncols == 0 or content <= 0:
        return None

    max_chars = [0] * ncols
    min_words = [0] * ncols
    for row in rows:
        for col, cell in enumerate(row):
            chars, longest = _cell_stats(cell)
            max_chars[col] = max(max_chars[col], chars)
            min_words[col] = max(min_words[col], longest)

    minima = [max(2, word) * char_pt for word in min_words]
    if sum(minima) > content:
        return None

    natural = [max(2, chars) * char_pt for chars in max_chars]
    extras = [max(0.0, natural[col] - minima[col]) for col in range(ncols)]
    if sum(extras) > 0:
        spare = content - sum(minima)
        widths = [
            minima[col] + spare * extras[col] / sum(extras)
            for col in range(ncols)
        ]
    else:
        widths = [content / ncols] * ncols

    max_lines = 0
    for row in rows:
        row_lines = 1
        for col, cell in enumerate(row):
            chars, _ = _cell_stats(cell)
            needed = math.ceil(chars * char_pt / max(1.0, widths[col]))
            row_lines = max(row_lines, needed)
        max_lines = max(max_lines, row_lines)

    return widths, content, max_lines


def _tabularx_spec(widths: list[float]) -> str:
    """Turn absolute column widths into proportional ``X`` column factors."""
    total = sum(widths)
    ncols = len(widths)
    default = total / ncols
    factors = [width / default for width in widths]
    scale = ncols / sum(factors)
    factors = [factor * scale for factor in factors]
    return "@{}" + "".join(
        f">{{\\raggedright\\arraybackslash\\hsize={factor:.4f}\\hsize}}X"
        for factor in factors
    ) + "@{}"


def _ensure_preamble_packages(latex: str, packages: Iterable[str]) -> str:
    missing = [
        package
        for package in packages
        if not re.search(
            r"\\usepackage(?:\[[^\]]*\])?\{[^}]*\b" + re.escape(package) + r"\b[^}]*\}",
            latex,
        )
    ]
    if missing and "\\begin{document}" in latex:
        latex = latex.replace(
            "\\begin{document}",
            "\\usepackage{" + ",".join(missing) + "}\n\\begin{document}",
            1,
        )
    return latex


def _simplify_longtables(latex: str) -> str:
    """Convert Pandoc longtables into page-fitting booktabs tables.

    A table that fits naturally stays in portrait with compact ``l`` columns.
    Wider tables get wrapping ``p``-style columns; if wrapping would still make
    the table too tall or too cramped, the table is placed on a 90-degree
    rotated (landscape) page. As a last resort the table is scaled down with
    ``\\resizebox``.
    """

    table_counter = 0

    def _slugify_label(value: str) -> str:
        slug = re.sub(r"[^A-Za-z0-9]+", "-", value).strip("-").lower()
        return slug[:48] if slug else "table"

    def _convert(block: str) -> str:
        nonlocal table_counter
        table_counter += 1

        caption_text = None
        label_text = None

        cap_match = re.search(r"\\caption\{(.*?)\}", block, flags=re.DOTALL)
        if cap_match:
            caption_text = cap_match.group(1).strip()

        label_match = re.search(r"\\label\{(.*?)\}", block)
        if label_match:
            label_text = label_match.group(1).strip()
        elif caption_text:
            label_text = f"tab:{_slugify_label(caption_text)}"
        else:
            label_text = f"tab:{table_counter}"

        converted = re.sub(
            r"\\begin\{minipage\}\[b\]\{\\linewidth\}\\raggedright\s*(.*?)\s*\\end\{minipage\}",
            lambda m: m.group(1).strip(),
            block,
            flags=re.DOTALL,
        )
        converted = re.sub(r"\\caption\{.*?\}", "", converted, flags=re.DOTALL)
        converted = re.sub(r"\\label\{.*?\}", "", converted)

        rows: list[list[str]] = []
        pending_parts: list[str] = []
        collecting_row = False

        for ln in converted.splitlines():
            s = ln.strip()
            if not s:
                continue
            if s.startswith(r"\begin{longtable}") or s.startswith(r"\end{longtable}"):
                continue
            if s in {r"\toprule\noalign{}", r"\midrule\noalign{}", r"\bottomrule\noalign{}", r"\endhead", r"\endlastfoot"}:
                continue
            if s.startswith(r"\begin{minipage}") or s.startswith(r"\end{minipage}"):
                continue

            if not collecting_row and "&" not in s:
                continue

            collecting_row = True
            pending_parts.append(s)
            if s.endswith(r"\\"):
                row = re.sub(r"\s+", " ", " ".join(pending_parts)).strip()
                pending_parts = []
                collecting_row = False
                if "&" in row:
                    rows.append(_split_table_row(row))

        if not rows:
            return block

        col_count = max(2, max(len(row) for row in rows))
        rows = [row + [""] * (col_count - len(row)) for row in rows]
        header, body_rows = rows[0], rows[1:]

        natural_pt = sum(max(2, _cell_stats(cell)[0]) * 5.0 for cell in header)
        natural_pt = max(
            natural_pt,
            max(
                (
                    sum(max(2, _cell_stats(cell)[0]) * 5.0 for cell in row)
                    for row in body_rows
                ),
                default=0.0,
            ),
        )
        natural_fit = natural_pt * 1.04 <= _TEXT_WIDTH_PT

        layout: dict[str, object] | None = None
        if natural_fit:
            layout = {"orientation": "portrait", "columns": "natural", "font": r"\small"}
        else:
            for font_cmd, char_pt, line_pt in _TABLE_FONT_STEPS:
                portrait = _plan_table(_TEXT_WIDTH_PT, rows, char_pt)
                if (
                    portrait is not None
                    and portrait[2] <= 3
                    and (len(rows) * portrait[2] * line_pt) <= 0.72 * _TEXT_HEIGHT_PT
                ):
                    layout = {
                        "orientation": "portrait",
                        "columns": "wrapped",
                        "font": font_cmd,
                        "widths": portrait[0],
                    }
                    break

                landscape = _plan_table(_TEXT_HEIGHT_PT, rows, char_pt)
                if (
                    landscape is not None
                    and (len(rows) * landscape[2] * line_pt) <= 0.95 * _TEXT_WIDTH_PT
                ):
                    layout = {
                        "orientation": "landscape",
                        "columns": "wrapped",
                        "font": font_cmd,
                        "widths": landscape[0],
                    }
                    break

        if layout is None:
            layout = {"orientation": "landscape", "columns": "shrink", "font": r"\small"}

        out: list[str] = []
        orientation = layout["orientation"]
        if orientation == "landscape":
            out.extend([r"\begin{landscape}", r"\centering", str(layout["font"])])
        else:
            out.extend([r"\begin{table}[htbp]", r"\centering", str(layout["font"])])

        if caption_text:
            if orientation == "landscape":
                out.append(f"\\captionof{{table}}{{{caption_text}}}")
            else:
                out.append(f"\\caption{{{caption_text}}}")
        if label_text:
            out.append(f"\\label{{{label_text}}}")

        if layout["columns"] == "natural":
            colspec = "@{}" + "l" * col_count + "@{}"
            out.extend([
                f"\\begin{{tabular}}{{{colspec}}}",
                r"\toprule",
                _format_table_row(header),
                r"\midrule",
            ])
            out.extend(_format_table_row(row) for row in body_rows)
            out.extend([r"\bottomrule", r"\end{tabular}"])
        elif layout["columns"] == "wrapped":
            colspec = _tabularx_spec(layout["widths"])  # type: ignore[arg-type]
            out.extend([
                r"\begin{tabularx}{\linewidth}{" + colspec + "}",
                r"\toprule",
                _format_table_row(header),
                r"\midrule",
            ])
            out.extend(_format_table_row(row) for row in body_rows)
            out.extend([r"\bottomrule", r"\end{tabularx}"])
        else:
            colspec = "@{}" + "l" * col_count + "@{}"
            out.extend([
                r"\resizebox{\linewidth}{!}{%",
                f"\\begin{{tabular}}{{{colspec}}}",
                r"\toprule",
                _format_table_row(header),
                r"\midrule",
            ])
            out.extend(_format_table_row(row) for row in body_rows)
            out.extend([r"\bottomrule", r"\end{tabular}}"])

        out.append(r"\end{landscape}" if orientation == "landscape" else r"\end{table}")
        return "\n".join(out)

    latex = re.sub(
        r"\\begin\{longtable\}\[\]\{.*?\\end\{longtable\}",
        lambda m: _convert(m.group(0)),
        latex,
        flags=re.DOTALL,
    )
    latex = _ensure_preamble_packages(
        latex,
        ("booktabs", "tabularx", "pdflscape", "caption", "graphicx", "forest", "adjustbox"),
    )
    return latex


def _strip_yaml_front_matter(markdown_text: str) -> str:
    """Remove a leading YAML front matter block if present."""
    text = markdown_text
    while text.startswith("---\n"):
        end_idx = text.find("\n---\n", 4)
        if end_idx == -1:
            break
        text = text[end_idx + 5 :].lstrip()
    return text


def _inject_yaml_metadata(markdown_text: str, title: str | None, abstract: str | None) -> str:
    """Prepend YAML metadata to drive professional LaTeX title/abstract rendering."""
    if not title and not abstract:
        return markdown_text

    meta: list[str] = ["---"]
    if title:
        safe_title = title.replace('"', "\\\"")
        meta.append(f'title: "{safe_title}"')
    if abstract:
        meta.append("abstract: |")
        for line in abstract.splitlines():
            meta.append(f"  {line.rstrip()}")
    meta.append("---")
    return "\n".join(meta) + "\n\n" + markdown_text.lstrip()


def _derive_fallback_abstract(body_text: str) -> str:
    """Derive a short abstract from the first content paragraph when needed."""
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", body_text) if p.strip()]
    for p in paragraphs:
        if p.startswith("#"):
            continue
        words = p.split()
        if len(words) >= 20:
            return " ".join(words[:80])
    return (
        "This survey synthesizes the state of the art, covering methods, evaluation, "
        "limitations, and future directions based on cited literature."
    )


def _normalize_heading_hierarchy(markdown_text: str) -> str:
    """Normalize heading hierarchy generically for any survey topic.

    Keeps relative structure while compressing arbitrary heading levels
    into consecutive levels and keeps body headings starting at H2.
    """
    levels: list[int] = []
    for ln in markdown_text.splitlines():
        m = re.match(r"^(#{1,6})\s+", ln)
        if m:
            levels.append(len(m.group(1)))

    if not levels:
        return markdown_text.strip() + "\n"

    unique_levels = sorted(set(levels))
    level_map = {old: idx + 2 for idx, old in enumerate(unique_levels)}

    out: list[str] = []
    for ln in markdown_text.splitlines():
        m = re.match(r"^(#{1,6})\s+(.+?)\s*$", ln)
        if not m:
            out.append(ln)
            continue
        raw_level = len(m.group(1))
        heading_text = m.group(2).strip()
        new_level = max(1, min(6, level_map.get(raw_level, raw_level)))
        out.append(f"{'#' * new_level} {heading_text}")

    return "\n".join(out).strip() + "\n"


def _remap_citation_ids(markdown_text: str, citation_map: dict[str, str]) -> str:
    """Remap canonical citation IDs to source/bib IDs in markdown citation syntax."""
    if not citation_map:
        return markdown_text

    def _map_id(cid: str) -> str:
        return citation_map.get(cid, cid)

    def _repl_bracket(match: re.Match[str]) -> str:
        content = match.group(1)
        remapped = re.sub(r"@([A-Za-z0-9_:\-.]+)", lambda m: "@" + _map_id(m.group(1)), content)
        return "[" + remapped + "]"

    text = re.sub(r"\[([^\]]+)\]", _repl_bracket, markdown_text)

    text = re.sub(
        r"\\cite\{([^}]+)\}",
        lambda m: "\\cite{" + ",".join(_map_id(x.strip()) for x in m.group(1).split(",") if x.strip()) + "}",
        text,
    )

    text = re.sub(r"(?<!\\w)@([A-Za-z0-9_:\-.]+)", lambda m: "@" + _map_id(m.group(1)), text)
    return text


def normalize_citations(markdown_text: str) -> str:
    """Normalize citation markers to Pandoc format for reliable citeproc."""

    def repl(match: re.Match[str]) -> str:
        raw = match.group(1)
        items = [x.strip() for x in raw.split(",") if x.strip()]
        if not items:
            return ""
        return "[" + "; ".join(f"@{x}" for x in items) + "]"

    # Convert LaTeX cites to Pandoc cites.
    text = re.sub(r"\\cite\{([^}]+)\}", repl, markdown_text)

    # Convert cross-reference shorthand to explicit LaTeX refs, avoiding citeproc confusion.
    text = re.sub(r"(?<!\w)@(fig:[A-Za-z0-9_\-.]+)", r"\\ref{\1}", text)
    text = re.sub(r"(?<!\w)@(tbl:[A-Za-z0-9_\-.]+)", r"\\ref{\1}", text)
    text = re.sub(r"(?<!\w)@(tab:[A-Za-z0-9_\-.]+)", r"\\ref{\1}", text)
    text = re.sub(r"(?<!\w)@(eq:[A-Za-z0-9_\-.]+)", r"\\ref{\1}", text)
    text = re.sub(r"(?<!\w)@(sec:[A-Za-z0-9_\-.]+)", r"\\ref{\1}", text)
    return text


def _autocite_bare_ids(markdown_text: str, known_ids: set[str]) -> str:
    """Wrap standalone paper IDs in Pandoc citation markers when missing."""
    text = markdown_text
    if not known_ids:
        return text

    # Replace longer IDs first to avoid partial overlaps.
    sorted_ids = sorted(known_ids, key=len, reverse=True)

    for pid in sorted_ids:
        escaped = re.escape(pid)

        # Skip IDs that are already inside a citation token like @paper_id.
        pattern = re.compile(rf"(?<![@A-Za-z0-9_:\-.])({escaped})(?![A-Za-z0-9_:\-.])")

        def repl(match: re.Match[str], _text: str = text) -> str:
            start = match.start(1)
            end = match.end(1)

            # Avoid wrapping URL/path fragments and markdown image/link targets.
            left = _text[max(0, start - 6):start]
            right = _text[end:end + 6]
            if "http" in left.lower() or "/" in left or "/" in right:
                return match.group(1)

            return f"[@{match.group(1)}]"

        text = pattern.sub(repl, text)

    return text




def _strip_manual_references_section(markdown_text: str) -> str:
    """Drop authored 'References' section so bibliography is produced from BibTeX once."""
    m = re.search(r"(?mi)^#{1,3}\s+references\s*$", markdown_text)
    if not m:
        return markdown_text
    return markdown_text[:m.start()].rstrip() + "\n"


def _render_mermaid_blocks(markdown_text: str, assets_dir: Path) -> str:
    """Render Mermaid fenced blocks to PNG when Mermaid CLI is available.

    Without ``mmdc`` the raw Mermaid source would be typeset as monospaced code
    in the PDF, which looks like an accident. Replace it with an explicit note
    instead of silently emitting either.
    """
    pattern = re.compile(r"```mermaid\n(.*?)\n```", flags=re.DOTALL)
    if not pattern.search(markdown_text):
        return markdown_text

    mermaid_cmd = shutil.which("mmdc")
    if mermaid_cmd is None:
        print(
            "[converter][warn] mmdc not found; Mermaid diagrams are omitted except "
            "SurGen taxonomy trees, which are rendered as LaTeX forest figures",
            file=sys.stderr,
        )

        def fallback(match: re.Match[str]) -> str:
            source = match.group(1).strip()
            if "%% surgen-ascii-tree" in source:
                latex_tree = mermaid_tree_to_latex(source)
                if latex_tree:
                    return latex_tree
            return "*(Diagram omitted: install Mermaid CLI `mmdc` to render it.)*"

        return pattern.sub(fallback, markdown_text)

    assets_dir.mkdir(parents=True, exist_ok=True)
    counter = 0

    def repl(match: re.Match[str]) -> str:
        nonlocal counter
        counter += 1
        mmd_source = match.group(1).strip()
        in_path = assets_dir / f"mermaid_{counter:03d}.mmd"
        out_path = assets_dir / f"mermaid_{counter:03d}.png"
        in_path.write_text(mmd_source + "\n", encoding="utf-8")

        cmd = [mermaid_cmd, "-i", str(in_path), "-o", str(out_path), "-b", "transparent"]
        try:
            subprocess.run(cmd, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        except Exception as exc:
            print(f"[converter][warn] Mermaid rendering failed: {exc}", file=sys.stderr)
            return "*(Diagram omitted: Mermaid rendering failed.)*"

        rel = out_path.relative_to(assets_dir.parent)
        return f"![Generated diagram]({rel.as_posix()})"

    return pattern.sub(repl, markdown_text)


def _repair_unresolved_citation_placeholders(markdown_text: str) -> str:
    """Remove unresolved placeholders like (???), [????], or bare ?????.

    Placeholders are removed instead of being auto-filled with nearby citations to
    avoid fabricated attribution.
    """

    placeholder_re = re.compile(r"\(\?{2,}\)|\[\?{2,}\]|(?<![A-Za-z0-9_])\?{4,}(?![A-Za-z0-9_])")

    parts = re.split(r"(\n\s*\n)", markdown_text)
    repaired_parts: list[str] = []
    for part in parts:
        if not part or part.isspace() or re.fullmatch(r"\n\s*\n", part):
            repaired_parts.append(part)
            continue

        repaired = placeholder_re.sub("", part)

        repaired = re.sub(r"\s{2,}", " ", repaired)
        repaired_parts.append(repaired)

    return "".join(repaired_parts)


def preprocess_markdown(markdown_text: str, known_ids: set[str], markdown_dir: Path) -> str:
    """Apply publication-focused normalization before Pandoc conversion."""
    text = _strip_yaml_front_matter(markdown_text)

    title, abstract, body = _extract_title_abstract_and_body(text)
    if not title:
        title = "Survey"
    if not abstract:
        abstract = _derive_fallback_abstract(body)

    text = _normalize_heading_hierarchy(body)
    text = convert_ascii_trees_to_mermaid(text)
    text = _render_mermaid_blocks(text, markdown_dir / "figures")
    text = normalize_citations(text)
    text = _autocite_bare_ids(text, known_ids)
    text = _repair_unresolved_citation_placeholders(text)
    text = _strip_manual_references_section(text)
    text = _inject_yaml_metadata(text, title=title, abstract=abstract)
    return text


def _safe_bib_id(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9_:\-.]", "_", value)


def _bibtex_escape(value: str) -> str:
    return _escape_latex_text(value)


def _authors_text(value: object) -> str:
    if isinstance(value, list):
        names: list[str] = []
        for item in value:
            if isinstance(item, dict):
                name = item.get("name") or item.get("full_name") or ""
                if str(name).strip():
                    names.append(str(name).strip())
            elif str(item).strip():
                names.append(str(item).strip())
        return " and ".join(names)
    if isinstance(value, str):
        return value.strip()
    return ""


def _load_dotenv() -> None:
    try:
        from dotenv import load_dotenv

        load_dotenv(ROOT / ".env")
    except Exception:
        pass


def _load_theme_metadata(theme_slug: str | None = None) -> dict[str, dict[str, str]]:
    """Return ``P001`` -> BibTeX metadata for the theme's papers.

    The live pipeline stores identity in ``papers`` and per-theme labels in
    ``theme_papers``; there is no ``artifacts/extracted`` directory any more.
    Without a database the bibliography falls back to placeholders.
    """
    _load_dotenv()
    dsn = os.getenv("SURGEN_DB_DSN", "").strip()
    if not dsn:
        print(
            "[converter][warn] SURGEN_DB_DSN is not set; bibliography uses placeholder entries",
            file=sys.stderr,
        )
        return {}
    try:
        import psycopg
    except Exception:
        print(
            "[converter][warn] psycopg is not installed; bibliography uses placeholder entries",
            file=sys.stderr,
        )
        return {}

    entries: dict[str, dict[str, str]] = {}
    try:
        with psycopg.connect(dsn) as conn:
            with conn.cursor() as cur:
                if theme_slug:
                    cur.execute("SELECT theme_id::text, slug FROM themes WHERE slug = %s", (theme_slug,))
                else:
                    cur.execute(
                        """
                        SELECT t.theme_id::text, t.slug
                        FROM runs r
                        JOIN themes t ON t.theme_id = r.theme_id
                        ORDER BY COALESCE(r.finished_at, r.started_at) DESC
                        LIMIT 1
                        """
                    )
                theme_row = cur.fetchone()
                if theme_row is None:
                    print(
                        "[converter][warn] no theme found; bibliography uses placeholder entries",
                        file=sys.stderr,
                    )
                    return {}
                theme_id, resolved_slug = theme_row

                cur.execute(
                    """
                    SELECT tp.canonical_paper_id, p.title, p.authors, p.year, p.venue, p.doi,
                           COALESCE(pf.pdf_path, '')
                    FROM theme_papers tp
                    JOIN papers p ON p.paper_pk = tp.paper_pk
                    LEFT JOIN LATERAL (
                        SELECT pdf_path FROM paper_files
                        WHERE paper_pk = p.paper_pk AND is_current
                        ORDER BY created_at DESC LIMIT 1
                    ) pf ON TRUE
                    WHERE tp.theme_id = %s::uuid AND tp.is_active
                    ORDER BY tp.canonical_paper_id
                    """,
                    (theme_id,),
                )
                rows = cur.fetchall()
                for row in rows:
                    label, title, authors, year, venue, doi, pdf_path = row
                    label = str(label)
                    title_text = str(title or label)
                    venue_text = str(venue or "").strip()
                    author_text = _authors_text(authors)
                    doi_text = str(doi or "").strip()

                    # Backfill missing fields from Crossref/arXiv/S2 so a paper
                    # whose DB row predates DOI capture still gets a usable
                    # entry instead of author={Unknown}, year={n.d.}.
                    if (not author_text or year is None or not venue_text) and title_text:
                        try:
                            from src.paper_metadata import enrich_metadata, extract_arxiv_id

                            extra = enrich_metadata(
                                title=title_text,
                                doi=doi_text or None,
                                arxiv_id=extract_arxiv_id(str(pdf_path or "")),
                            )
                        except Exception:
                            extra = {}
                        if extra:
                            if not author_text and extra.get("authors"):
                                author_text = _authors_text(extra.get("authors"))
                            if year is None and extra.get("year"):
                                year = extra.get("year")
                            if not venue_text and extra.get("venue"):
                                venue_text = str(extra["venue"])
                            if not doi_text and extra.get("doi"):
                                doi_text = str(extra["doi"])

                    entries[_safe_bib_id(label)] = {
                        "id": _safe_bib_id(label),
                        "title": title_text,
                        "author": author_text or "Unknown",
                        "year": str(year) if year is not None else "n.d.",
                        "howpublished": venue_text or "Unspecified",
                        "venue": venue_text,
                        "doi": doi_text,
                    }
        if entries:
            print(f"[converter] Loaded {len(entries)} bibliography entries from theme '{resolved_slug}'")
        return entries
    except Exception as exc:
        print(f"[converter][warn] could not load bibliography from PostgreSQL: {exc}", file=sys.stderr)
        return {}


def build_bibtex(ids: Iterable[str], meta: dict[str, dict[str, str]] | None = None) -> str:
    """Build a BibTeX string covering all citation IDs.

    Callers pass metadata loaded from PostgreSQL; IDs without metadata get a
    clearly-labelled placeholder instead of silently borrowing another paper.
    """
    ids_set = {_safe_bib_id(i) for i in ids if i.strip()}
    meta = meta or {}

    def _bib_entry_type(item: dict[str, str]) -> tuple[str, str]:
        venue = str(item.get("venue") or item.get("howpublished") or "")
        lower = venue.lower()
        if any(k in lower for k in ("conference", "workshop", "proceedings", "symposium")):
            return "inproceedings", "booktitle"
        if venue:
            return "article", "journal"
        return "misc", "howpublished"

    lines: list[str] = []
    for cid in sorted(ids_set):
        m = meta.get(cid)
        if m is None:
            m = {
                "id": cid,
                "title": f"[missing metadata for {cid}]",
                "author": "Unknown",
                "year": "n.d.",
                "howpublished": "Unspecified",
                "venue": "",
            }

        entry_type, venue_field = _bib_entry_type(m)
        venue_value = str(m.get("venue") or m.get("howpublished") or "Unspecified")
        doi = str(m.get("doi") or "").strip()

        lines.extend([
            f"@{entry_type}{{{m['id']},",
            f"  title = {{{_bibtex_escape(m['title'])}}},",
            f"  author = {{{_bibtex_escape(m['author'])}}},",
            f"  year = {{{_bibtex_escape(m['year'])}}},",
            f"  {venue_field} = {{{_bibtex_escape(venue_value)}}},",
            f"  doi = {{{_bibtex_escape(doi)}}}",
            "}",
            "",
        ])

    return "\n".join(lines).strip() + "\n"


def ensure_pandoc_if_requested(ensure: bool) -> None:
    if not ensure:
        return
    try:
        pypandoc.get_pandoc_version()
    except OSError:
        pypandoc.download_pandoc()


def convert_markdown_to_latex(
    markdown_path: Path,
    latex_path: Path,
    bibliography_path: Path | None = None,
    theme_slug: str | None = None,
    citation_map_path: Path | None = None,
    ensure_pandoc: bool = False,
    standalone: bool = True,
    citation_mode: str = "natbib",
) -> Path:
    ensure_pandoc_if_requested(ensure_pandoc)

    if not markdown_path.exists():
        raise FileNotFoundError(f"Markdown input not found: {markdown_path}")

    raw_md = markdown_path.read_text(encoding="utf-8", errors="ignore")
    bib_meta = _load_theme_metadata(theme_slug)
    md = preprocess_markdown(
        markdown_text=raw_md,
        known_ids=set(bib_meta),
        markdown_dir=markdown_path.parent,
    )
    citation_map = _load_citation_map(citation_map_path)
    md = _remap_citation_ids(md, citation_map)

    # Keep source markdown immutable; write preprocessing output beside the
    # generated LaTeX (not next to the input, which may be the repo root).
    if md != raw_md:
        preprocessed_path = latex_path.parent / f"{markdown_path.stem}_preprocessed.md"
        preprocessed_path.parent.mkdir(parents=True, exist_ok=True)
        preprocessed_path.write_text(md, encoding="utf-8")

    citation_ids = _extract_ids_from_cites(md)

    if bibliography_path is None and citation_ids:
        bib_text = build_bibtex(citation_ids, bib_meta)
        # Keep bibliography path local and stable so BibTeX can resolve it reliably.
        bibliography_path = latex_path.parent / "refs.bib"
        bibliography_path.parent.mkdir(parents=True, exist_ok=True)
        bibliography_path.write_text(bib_text, encoding="utf-8")

        missing_meta = sorted({cid for cid in citation_ids if _safe_bib_id(cid) not in bib_meta})
        if missing_meta:
            print(
                f"[converter][warn] no bibliography metadata for: {', '.join(missing_meta)}",
                file=sys.stderr,
            )

    args = ["--to=latex"]

    if standalone:
        args.append("--standalone")

    if bibliography_path is not None:
        bib_abs = bibliography_path.resolve().as_posix()
        args.append(f"--bibliography={bib_abs}")
        if citation_mode == "citeproc":
            args.append("--citeproc")
        elif citation_mode == "natbib":
            args.append("--natbib")
        elif citation_mode == "biblatex":
            args.append("--biblatex")

    # Keep generated LaTeX predictable and paper-like.
    args.extend([
        "--number-sections",
        "--toc",
        "--toc-depth=2",
        "--top-level-division=section",
        "--variable=geometry:margin=1in",
        "--variable=fontsize:11pt",
        "--variable=linestretch:1.15",
        "--metadata=author:SurGen",
    ])

    md_format = "markdown+pipe_tables+grid_tables+table_captions+fenced_divs+raw_tex+tex_math_dollars+implicit_figures"
    latex = pypandoc.convert_text(md, to="latex", format=md_format, extra_args=args)

    # Keep title/abstract explicit in TeX and align subsection levels with markdown.
    title_meta, abstract_meta = _extract_title_and_abstract_metadata(md)
    latex = _enforce_latex_title_abstract_and_hierarchy(latex, md, title_meta, abstract_meta)
    latex = _simplify_longtables(latex)

    latex_path.parent.mkdir(parents=True, exist_ok=True)
    latex_path.write_text(latex, encoding="utf-8")

    return latex_path


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Convert output/survey.md into LaTeX")
    parser.add_argument("--input", default="output/survey.md", help="Input markdown path (default: output/survey.md)")
    parser.add_argument("--output", default="output/survey.tex", help="Output latex path (default: output/survey.tex)")
    parser.add_argument("--bibliography", default=None, help="Optional .bib path")
    parser.add_argument(
        "--theme",
        default=None,
        help="Theme slug for bibliography metadata (default: theme of the most recent run)",
    )
    parser.add_argument(
        "--citation-map",
        default=None,
        help="Optional JSON map from canonical IDs to source bib IDs",
    )
    parser.add_argument(
        "--citation-mode",
        choices=["natbib", "biblatex", "citeproc", "none"],
        default="natbib",
        help="Citation rendering mode for LaTeX output (default: natbib)",
    )
    parser.add_argument("--compile-pdf", action="store_true", help="Compile generated TeX to PDF with latexmk")
    parser.add_argument(
        "--pdf-engine",
        choices=["pdflatex", "xelatex", "lualatex"],
        default="xelatex",
        help="LaTeX engine used with --compile-pdf (default: xelatex)",
    )
    parser.add_argument("--ensure-pandoc", action="store_true", help="Download pandoc if missing")
    parser.add_argument("--standalone", dest="standalone", action="store_true", help="Generate standalone latex document")
    parser.add_argument("--no-standalone", dest="standalone", action="store_false", help="Generate latex fragment only")
    parser.set_defaults(standalone=True)
    return parser.parse_args()


def main() -> None:
    args = parse_args()

    in_path = Path(args.input)
    out_path = Path(args.output)
    bib_path = Path(args.bibliography) if args.bibliography else None
    citation_map_path = Path(args.citation_map) if args.citation_map else None

    try:
        latex_path = convert_markdown_to_latex(
            markdown_path=in_path,
            latex_path=out_path,
            bibliography_path=bib_path,
            theme_slug=args.theme,
            citation_map_path=citation_map_path,
            ensure_pandoc=args.ensure_pandoc,
            standalone=args.standalone,
            citation_mode=args.citation_mode,
        )
        if args.compile_pdf:
            if shutil.which("latexmk") is None:
                raise RuntimeError("latexmk not found on PATH; install LaTeX toolchain or omit --compile-pdf")
            cmd = ["latexmk", "-interaction=nonstopmode"]
            if args.pdf_engine == "xelatex":
                cmd.append("-xelatex")
            elif args.pdf_engine == "lualatex":
                cmd.append("-lualatex")
            else:
                cmd.append("-pdf")
            # Run from the .tex directory so latexmk's aux files, log and PDF
            # all land next to it instead of polluting the repository root.
            cmd.append(latex_path.name)
            subprocess.run(cmd, check=True, cwd=str(latex_path.parent))
        print(f"[converter] Wrote LaTeX: {latex_path}")
    except Exception as exc:
        print(f"[converter] ERROR: {exc}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
