"""Deterministic quality checks for the SurGen Markdown deliverable.

These helpers are pure functions: no LLM calls and no database access. They
exist because structural properties of the final survey (sequential table and
figure numbers, a populated reference list, non-redundant paragraphs, citation
coverage over *prose* only) are too mechanical to delegate to a prompt.

The writer, repair, export, and benchmark paths all import these so there is a
single definition of citation density and numbering.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Iterable

_CITATION = re.compile(r"\[@[^\]]+\]")
_FENCE = re.compile(r"^\s*(```|~~~)")
_CAPTION = re.compile(r"^\s*\*{0,2}(Table|Figure)\s+(\d+)\s*[:.]", re.IGNORECASE)
_LABEL = re.compile(r"\b(Table|Figure)\s+(\d+)\b", re.IGNORECASE)
_REFERENCE_HEADING = re.compile(r"(?m)^#{1,3}\s+References\s*$")
_HEADING = re.compile(r"^(#{1,3})\s+(.*)$")


@dataclass
class Paragraph:
    text: str
    section: str


@dataclass
class QaReport:
    """Summary of structural fixes applied to a draft."""

    tables_renumbered: int = 0
    figures_renumbered: int = 0
    tables_captioned: int = 0
    duplicates_removed: int = 0
    cross_section_duplicates: list[str] = field(default_factory=list)
    unresolved_labels: list[str] = field(default_factory=list)
    blocks_moved: int = 0
    structure_warnings: list[str] = field(default_factory=list)
    citation_density: float = 0.0
    prose_paragraphs: int = 0
    cited_paragraphs: int = 0

    def as_dict(self) -> dict:
        return {
            "tables_renumbered": self.tables_renumbered,
            "figures_renumbered": self.figures_renumbered,
            "tables_captioned": self.tables_captioned,
            "duplicates_removed": self.duplicates_removed,
            "cross_section_duplicates": self.cross_section_duplicates,
            "unresolved_labels": self.unresolved_labels,
            "blocks_moved": self.blocks_moved,
            "structure_warnings": self.structure_warnings,
            "citation_density": round(self.citation_density, 4),
            "prose_paragraphs": self.prose_paragraphs,
            "cited_paragraphs": self.cited_paragraphs,
        }


# --- Block helpers -----------------------------------------------------------


def split_blocks(markdown_text: str) -> list[str]:
    """Split Markdown into blank-line separated blocks, preserving order."""
    return [block for block in re.split(r"\n\s*\n", markdown_text) if block.strip()]


def _is_prose_block(block: str) -> bool:
    stripped = block.strip()
    if not stripped:
        return False
    if _FENCE.match(stripped):
        return False
    if stripped.startswith("|"):
        return False
    if stripped.startswith(">"):
        return False
    if _CAPTION.match(stripped):
        return False
    if stripped.startswith("#"):
        return False
    # Figure caption lines are single italic sentences.
    if stripped.startswith("*") and stripped.endswith("*") and stripped.count("\n") == 0:
        return False
    return True


def _is_table_block(block: str) -> bool:
    lines = [line for line in block.strip().splitlines() if line.strip()]
    return bool(lines) and all(_FENCE.match(line) is None and line.lstrip().startswith("|") for line in lines)


def _is_fence_block(block: str) -> bool:
    return bool(_FENCE.match(block.strip()))


# --- Citation density --------------------------------------------------------


def _section_of(markdown_text: str) -> list[str]:
    """Return the current H2/H3 heading for every prose block index."""
    sections: list[str] = []
    current = ""
    for block in split_blocks(markdown_text):
        for line in block.splitlines():
            match = _HEADING.match(line.strip())
            if match:
                current = match.group(2).strip()
        if _is_prose_block(block):
            sections.append(current)
    return sections


def prose_paragraphs(markdown_text: str) -> list[Paragraph]:
    """Prose blocks only: no tables, fences, captions, headings, or references."""
    paragraphs: list[Paragraph] = []
    current = ""
    in_references = False
    for block in split_blocks(markdown_text):
        heading_text = ""
        for line in block.splitlines():
            match = _HEADING.match(line.strip())
            if match:
                heading_text = match.group(2).strip()
                current = heading_text
        if heading_text and heading_text.lower() in {"references", "bibliography"}:
            in_references = True
            continue
        if in_references:
            continue
        if _is_prose_block(block):
            paragraphs.append(Paragraph(text=block.strip(), section=current))
    return paragraphs


def citation_density(markdown_text: str) -> tuple[float, int, int]:
    """Return ``(ratio, cited_paragraphs, prose_paragraphs)``.

    Tables, fenced diagrams, figure captions, and headings are excluded, so a
    wide table cannot inflate or deflate coverage.
    """
    paragraphs = prose_paragraphs(markdown_text)
    if not paragraphs:
        return 0.0, 0, 0
    cited = sum(1 for paragraph in paragraphs if _CITATION.search(paragraph.text))
    return cited / len(paragraphs), cited, len(paragraphs)


# --- Table / figure numbering -------------------------------------------------


def _scan_labels_outside_fences(markdown_text: str) -> list[tuple[str, int]]:
    """Return caption labels in document order, ignoring fenced code."""
    found: list[tuple[str, int]] = []
    in_fence = False
    for line in markdown_text.splitlines():
        if _FENCE.match(line):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        match = _CAPTION.match(line)
        if match:
            found.append((match.group(1).lower(), int(match.group(2))))
    return found


def renumber_tables_figures(markdown_text: str) -> tuple[str, QaReport]:
    """Renumber table/figure captions and references sequentially.

    A caption's order of first appearance defines the new number. Inline
    references such as ``Table 3`` are rewritten to match. Labels that are
    referenced but never captioned are reported and left untouched.
    """
    report = QaReport()
    captions = _scan_labels_outside_fences(markdown_text)
    if not captions:
        return markdown_text, report

    # Document order defines the new number, so a gap left by a dropped table
    # is simply closed (1,3,4 -> 1,2,3) and an inserted caption is placed
    # where it actually appears.
    mapping: dict[str, dict[int, int]] = {"table": {}, "figure": {}}
    for kind in ("table", "figure"):
        counter = 0
        for caption_kind, old in captions:
            if caption_kind != kind or old in mapping[kind]:
                continue
            counter += 1
            mapping[kind][old] = counter

    def replace(match: re.Match[str]) -> str:
        kind = match.group(1).lower()
        old = int(match.group(2))
        new = mapping[kind].get(old)
        if new is None:
            label = f"{match.group(1)} {old}"
            if label not in report.unresolved_labels:
                report.unresolved_labels.append(label)
            return match.group(0)
        if new != old:
            if kind == "table":
                report.tables_renumbered += 1
            else:
                report.figures_renumbered += 1
        return f"{match.group(1)} {new}"

    lines = markdown_text.splitlines(keepends=True)
    in_fence = False
    output: list[str] = []
    for line in lines:
        if _FENCE.match(line):
            in_fence = not in_fence
            output.append(line)
            continue
        output.append(line if in_fence else _LABEL.sub(replace, line))
    return "".join(output), report


def caption_uncaptioned_tables(markdown_text: str) -> tuple[str, QaReport]:
    """Give every table a caption and make the introducing sentence point at it.

    Writers occasionally emit a table with no ``Table N:`` line, which leaves a
    gap in the sequence and an unreferenced table. We add a short pointer caption
    and rewrite "the table below" to "Table N" so the table is cited in prose.
    """
    report = QaReport()
    blocks = split_blocks(markdown_text)
    existing_numbers = [
        int(match.group(2))
        for match in (_CAPTION.match(block.strip()) for block in blocks)
        if match and match.group(1).lower() == "table"
    ]
    next_number = max(existing_numbers, default=0) + 1

    insertions: dict[int, str] = {}
    replacements: dict[int, str] = {}

    for index, block in enumerate(blocks):
        if not _is_table_block(block):
            continue
        neighbour = blocks[index + 1] if index + 1 < len(blocks) else ""
        neighbour_caption = _CAPTION.match(neighbour.strip())
        if neighbour_caption and neighbour_caption.group(1).lower() == "table":
            continue

        prose_index = None
        for position in range(index - 1, max(index - 4, -1), -1):
            if _is_prose_block(blocks[position]):
                prose_index = position
                break

        caption = (
            "Comparison described in the preceding paragraph."
            if prose_index is not None
            else "Comparison table."
        )
        insertions[index] = f"Table {next_number}: {caption}"
        report.tables_captioned += 1

        if prose_index is not None:
            prose = blocks[prose_index]
            pointer = re.compile(
                r"\b(?:the|this)\s+(?:table|following table)\s+below\b|\bthe following table\b",
                re.IGNORECASE,
            )
            if pointer.search(prose):
                replacements[prose_index] = pointer.sub(f"Table {next_number}", prose, count=1)

        next_number += 1

    if not insertions:
        return markdown_text, report

    rebuilt: list[str] = []
    for index, block in enumerate(blocks):
        rebuilt.append(replacements.get(index, block))
        if index in insertions:
            rebuilt.append(insertions[index])
    report.structure_warnings.append(
        f"generated {report.tables_captioned} missing table caption(s)"
    )
    return "\n\n".join(rebuilt), report


# --- Duplicate paragraphs -----------------------------------------------------


def _shingles(text: str, size: int = 5) -> set[str]:
    words = re.findall(r"[a-z0-9]+", text.lower())
    if len(words) < size:
        return {" ".join(words)} if words else set()
    return {" ".join(words[i : i + size]) for i in range(len(words) - size + 1)}


def _similarity(left: str, right: str) -> float:
    a, b = _shingles(left), _shingles(right)
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def find_duplicate_paragraphs(
    markdown_text: str, threshold: float = 0.55, min_words: int = 25
) -> tuple[list[int], list[tuple[int, int]]]:
    """Locate near-duplicate prose paragraphs.

    Returns ``(within_section_indices, cross_section_pairs)``. Only paragraphs
    inside the same section are considered removable; cross-section repeats are
    reported because they are often intentional summaries.
    """
    paragraphs = prose_paragraphs(markdown_text)
    within: list[int] = []
    cross: list[tuple[int, int]] = []
    kept: list[int] = []
    for index, paragraph in enumerate(paragraphs):
        if len(paragraph.text.split()) < min_words:
            kept.append(index)
            continue
        duplicate_of: tuple[int, bool] | None = None
        for earlier in kept:
            other = paragraphs[earlier]
            if _similarity(paragraph.text, other.text) < threshold:
                continue
            same_section = paragraph.section == other.section
            duplicate_of = (earlier, same_section)
            if same_section:
                break
        if duplicate_of is None:
            kept.append(index)
        elif duplicate_of[1]:
            within.append(index)
        else:
            cross.append((index, duplicate_of[0]))
    return within, cross


def dedupe_paragraphs(
    markdown_text: str, threshold: float = 0.55, min_words: int = 25
) -> tuple[str, QaReport]:
    """Remove later near-duplicate paragraphs within the same section."""
    within, cross = find_duplicate_paragraphs(markdown_text, threshold, min_words)
    report = QaReport()
    report.cross_section_duplicates = [f"paragraph {i} repeats {j}" for i, j in cross]
    if not within:
        return markdown_text, report

    remove = set(within)
    blocks = split_blocks(markdown_text)
    kept: list[str] = []
    prose_index = 0
    for block in blocks:
        if _is_prose_block(block):
            if prose_index in remove:
                report.duplicates_removed += 1
                prose_index += 1
                continue
            prose_index += 1
        kept.append(block)
    return "\n\n".join(kept), report


# --- References ---------------------------------------------------------------


def _initials(name: str) -> str:
    return " ".join(part[0] + "." for part in name.split() if part)


def format_reference_entry(canonical_id: str, meta: dict, index: int | None = None) -> str:
    """Render one reference line from paper metadata."""
    authors = meta.get("authors") or []
    if isinstance(authors, str):
        authors = [authors]
    if not authors:
        author_text = "Unknown"
    elif len(authors) == 1:
        author_text = str(authors[0])
    elif len(authors) <= 3:
        author_text = ", ".join(str(a) for a in authors)
    else:
        author_text = f"{authors[0]} et al."

    title = str(meta.get("title") or "Untitled").strip().rstrip(".")
    year = meta.get("year")
    year_text = str(year) if year else "n.d."
    venue = str(meta.get("venue") or meta.get("journal") or "").strip()
    doi = str(meta.get("doi") or "").strip()

    tail = f"*{title}*."
    if venue:
        tail += f" {venue},"
    tail += f" {year_text}."
    if doi:
        tail += f" https://doi.org/{doi}"
    prefix = f"[{canonical_id}]"
    return f"{prefix} {author_text}. {tail}"


def render_references_section(papers_meta: dict[str, dict]) -> str:
    """Build a populated ``## References`` section.

    ``papers_meta`` maps canonical labels (``P001``) to metadata dicts with any
    of ``title``, ``authors``, ``year``, ``venue``, ``doi``.
    """
    if not papers_meta:
        return ""
    lines = ["## References", ""]
    for index, canonical_id in enumerate(sorted(papers_meta), start=1):
        lines.append(format_reference_entry(canonical_id, papers_meta[canonical_id], index))
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def attach_references(markdown_text: str, papers_meta: dict[str, dict]) -> str:
    """Replace (or append) the References section with resolved entries."""
    if not papers_meta:
        return markdown_text
    section = render_references_section(papers_meta)
    match = _REFERENCE_HEADING.search(markdown_text)
    if match:
        return markdown_text[: match.start()] + section
    return markdown_text.rstrip() + "\n\n" + section


# --- Structure ----------------------------------------------------------------

_CLOSING_HEADING = re.compile(
    r"^#{1,3}\s+(?:Conclusion|Conclusions|Concluding Remarks|References)\s*$",
    re.IGNORECASE,
)


def _is_figure_block(block: str) -> bool:
    stripped = block.strip()
    if _is_fence_block(block):
        return True
    if stripped.startswith("*") and stripped.endswith("*"):
        return True
    if _CAPTION.match(stripped):
        return _CAPTION.match(stripped).group(1).lower() == "figure"
    return False


def _is_figure_caption(block: str) -> bool:
    match = _CAPTION.match(block.strip())
    return bool(match) and match.group(1).lower() == "figure"


def _figure_units(blocks: list[str]) -> list[tuple[int, list[int], int | None]]:
    """Return ``(start, indices, figure_number)`` for each figure block group."""
    units: list[tuple[int, list[int], int | None]] = []
    index = 0
    while index < len(blocks):
        if _is_fence_block(blocks[index]) and index + 1 < len(blocks) and _is_figure_caption(blocks[index + 1]):
            number = int(_CAPTION.match(blocks[index + 1].strip()).group(2))
            units.append((index, [index, index + 1], number))
            index += 2
            continue
        if _is_figure_caption(blocks[index]):
            number = int(_CAPTION.match(blocks[index].strip()).group(2))
            units.append((index, [index], number))
        index += 1
    return units


def place_figures_near_references(markdown_text: str) -> tuple[str, QaReport]:
    """Move a figure next to the paragraph that first cites it.

    Figures appended at the end of the draft (after the conclusion) are the
    common failure mode. When a prose paragraph mentions ``Figure N``, the
    figure belongs immediately after that paragraph.
    """
    report = QaReport()
    blocks = split_blocks(markdown_text)
    units = _figure_units(blocks)
    if not units:
        return markdown_text, report

    removed: set[int] = set()
    insert_after: dict[int, list[str]] = {}

    for start, indices, number in units:
        if number is None:
            continue
        reference = re.compile(rf"\bFigure\s+{number}\b", re.IGNORECASE)
        anchor = None
        for position in range(start - 1, -1, -1):
            if _is_prose_block(blocks[position]) and reference.search(blocks[position]):
                anchor = position
                break
        if anchor is None:
            continue
        # Already adjacent: nothing to do.
        if anchor + 1 in indices:
            continue
        insert_after.setdefault(anchor, []).extend(blocks[i] for i in indices)
        removed.update(indices)

    if not removed:
        return markdown_text, report

    rebuilt: list[str] = []
    for position, block in enumerate(blocks):
        if position in removed:
            continue
        rebuilt.append(block)
        if position in insert_after:
            rebuilt.extend(insert_after[position])
    report.blocks_moved = len(removed)
    report.structure_warnings.append(
        f"{len(removed)} block(s) moved next to the paragraph citing the figure"
    )
    return "\n\n".join(rebuilt), report


def relocate_trailing_figures(markdown_text: str) -> tuple[str, QaReport]:
    """Move figures stranded after the Conclusion back before it.

    Writers sometimes append diagrams at the very end of the document, so the
    PDF shows figures 2–3 after the conclusion. Figures that a paragraph cites
    are moved next to that paragraph; any remaining trailing figure/table blocks
    are moved before the closing heading. Prose is never reordered.
    """
    report = QaReport()
    text, referenced = place_figures_near_references(markdown_text)
    report.blocks_moved += referenced.blocks_moved
    report.structure_warnings.extend(referenced.structure_warnings)

    blocks = split_blocks(text)
    closing_index = None
    for index, block in enumerate(blocks):
        first_line = block.strip().splitlines()[0] if block.strip() else ""
        if _CLOSING_HEADING.match(first_line.strip()):
            closing_index = index
            break
    if closing_index is None:
        return text, report

    trailing = blocks[closing_index + 1 :]
    reference_position = None
    for position, block in enumerate(trailing):
        if _REFERENCE_HEADING.match(block.strip()):
            reference_position = position
            break
    if reference_position is None:
        return text, report

    # Only rescue blocks that would otherwise be dropped when the resolved
    # References section replaces everything from the heading onwards.
    movable = [
        block
        for block in trailing[reference_position + 1 :]
        if _is_figure_block(block) or _is_table_block(block) or _CAPTION.match(block.strip())
    ]
    if not movable:
        return text, report

    report.blocks_moved += len(movable)
    report.structure_warnings.append(
        f"moved {len(movable)} figure/table block(s) stranded after the references"
    )
    reordered = (
        blocks[:closing_index]
        + movable
        + [blocks[closing_index]]
        + trailing[:reference_position]
        + trailing[reference_position:]
    )
    return "\n\n".join(reordered), report


def check_structure(markdown_text: str) -> list[str]:
    """Report structural problems that should not be auto-fixed."""
    warnings: list[str] = []
    blocks = split_blocks(markdown_text)
    table_blocks = [b for b in blocks if _is_table_block(b)]
    table_captions = [
        b for b in blocks if _CAPTION.match(b.strip()) and _CAPTION.match(b.strip()).group(1).lower() == "table"
    ]
    if table_blocks and len(table_blocks) != len(table_captions):
        warnings.append(
            f"{len(table_blocks)} table(s) but {len(table_captions)} table caption(s)"
        )

    headings = [b.strip() for b in blocks if b.strip().startswith("#")]
    if not any(_CLOSING_HEADING.match(h) for h in headings):
        warnings.append("no conclusion or references heading")

    body = markdown_text
    caption_numbers = [
        (match.group(1).lower(), int(match.group(2)))
        for match in (_CAPTION.match(b.strip()) for b in blocks)
        if match
    ]
    for kind, number in caption_numbers:
        label = f"{kind.title()} {number}"
        occurrences = len(re.findall(rf"\b{kind}\s+{number}\b", body, re.IGNORECASE))
        if occurrences <= 1:
            warnings.append(f"{label} is captioned but never cited in the text")

    # A section with no prose (only tables/figures) reads as a stub. The level-1
    # title is the document title, not a section, so it is excluded.
    current = ""
    prose_in_section = 0
    empty_sections: list[str] = []
    for block in blocks:
        stripped = block.strip()
        if stripped.startswith("#"):
            if current and prose_in_section == 0:
                empty_sections.append(current)
            level = len(stripped) - len(stripped.lstrip("#"))
            current = stripped.lstrip("#").strip() if level >= 2 else ""
            prose_in_section = 0
        elif _is_prose_block(block):
            prose_in_section += 1
    if current and prose_in_section == 0:
        empty_sections.append(current)
    empty_sections = [s for s in empty_sections if s and s.lower() not in {"references", "abstract", "contents"}]
    if empty_sections:
        warnings.append("sections without prose: " + ", ".join(empty_sections[:5]))
    return warnings


# --- Orchestrator -------------------------------------------------------------


def apply_output_qa(
    markdown_text: str,
    papers_meta: dict[str, dict] | None = None,
    dedupe: bool = True,
) -> tuple[str, QaReport]:
    """Apply the deterministic fixes and return the report.

    Order matters: renumber first (dedupe leaves structure intact), then remove
    in-section duplicates, then resolve references last so the References
    section is never counted as a duplicate paragraph.
    """
    text, caption_report = caption_uncaptioned_tables(markdown_text)
    text, report = renumber_tables_figures(text)
    report.tables_captioned = caption_report.tables_captioned
    report.structure_warnings.extend(caption_report.structure_warnings)
    text, move_report = relocate_trailing_figures(text)
    report.blocks_moved = move_report.blocks_moved
    report.structure_warnings.extend(move_report.structure_warnings)
    if dedupe:
        text, dedupe_report = dedupe_paragraphs(text)
        report.duplicates_removed = dedupe_report.duplicates_removed
        report.cross_section_duplicates = dedupe_report.cross_section_duplicates
    report.structure_warnings.extend(check_structure(text))
    if papers_meta:
        text = attach_references(text, papers_meta)
    ratio, cited, total = citation_density(text)
    report.citation_density = ratio
    report.cited_paragraphs = cited
    report.prose_paragraphs = total
    return text, report


def collect_reference_metadata(extracted_facts: Iterable[dict]) -> dict[str, dict]:
    """Build canonical-label metadata from extracted records.

    Accepts the same dict shape used by ``_prepare_citation_map`` (``paper_id``
    is the source id, ``canonical_paper_id`` is the label). Falls back to the
    source id when no canonical label is present.
    """
    meta: dict[str, dict] = {}
    for record in extracted_facts or []:
        if not isinstance(record, dict):
            continue
        label = record.get("canonical_paper_id") or record.get("paper_id")
        if not label:
            continue
        meta[str(label)] = {
            "title": record.get("title"),
            "authors": record.get("authors") or [],
            "year": record.get("year"),
            "venue": record.get("venue") or record.get("journal"),
            "doi": record.get("doi"),
        }
    return meta
