"""Deterministic output QA: numbering, citations, dedupe, references."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.output_qa import (  # noqa: E402
    apply_output_qa,
    attach_references,
    caption_uncaptioned_tables,
    check_structure,
    citation_density,
    dedupe_paragraphs,
    renumber_tables_figures,
    render_references_section,
)

failures: list[str] = []


def check(label: str, ok: bool) -> None:
    if ok:
        print(f"OK   {label}")
    else:
        failures.append(label)


NUMBERING = """\
Table 3 collects the metrics.

| A | B |
|---|---|
| 1 | 2 |

Table 3: Metrics table.

Table 1 summarizes architecture.

| X | Y |
|---|---|
| 3 | 4 |

Table 1: Architecture table.

Figure 4 shows the pipeline.

```mermaid
graph TD
  A --> B
```

Figure 4: Gap map.
"""

renumbered, report = renumber_tables_figures(NUMBERING)
check("table captions renumbered in order", "Table 1: Metrics table." in renumbered and "Table 2: Architecture table." in renumbered)
check("figure captions renumbered in order", "Figure 1: Gap map." in renumbered)
check("inline table refs remapped", "Table 1 collects the metrics." in renumbered and "Table 2 summarizes architecture." in renumbered)
check("inline figure refs remapped", "Figure 1 shows the pipeline." in renumbered)
check("renumber report counts tables", report.tables_renumbered >= 2)
check("renumber report counts figures", report.figures_renumbered >= 1)

UNCAPTIONED = """\
The table below compares recovery strategies across the systems and shows where they diverge.

| System | Strategy |
|---|---|
| A | retry |
"""
captioned, caption_report = caption_uncaptioned_tables(UNCAPTIONED)
check("missing table caption generated", "Table 1: Comparison described in the preceding paragraph." in captioned)
check("introducing sentence now cites the table", captioned.startswith("Table 1 compares recovery strategies"))
check("caption report counts table", caption_report.tables_captioned == 1)
check("existing caption not duplicated", caption_uncaptioned_tables(captioned)[1].tables_captioned == 0)

UNRESOLVED = "See Table 7 for details.\n\nTable 1: Only caption.\n"
_, unresolved_report = renumber_tables_figures(UNRESOLVED)
check("uncaptioned reference reported", any("Table 7" in label for label in unresolved_report.unresolved_labels))

DENSITY = """\
## Section

First prose paragraph cites [@P001].

Second prose paragraph cites [@P002] and [@P001].

| System | Metric |
|---|---|
| A | [@P003] |

```text
no citation here
```

*Figure 1: A caption [@P004].*
"""

ratio, cited, total = citation_density(DENSITY)
check("density counts only prose paragraphs", (cited, total) == (2, 2))
check("density ratio ignores table/figure/code", abs(ratio - 1.0) < 1e-6)

BANNERED = "> **Delivery status: UNVERIFIED.** Do not trust this [@P001].\n\n" + DENSITY
banner_ratio, banner_cited, banner_total = citation_density(BANNERED)
check("delivery banner is not counted as prose", (banner_cited, banner_total) == (2, 2))

DUPLICATE = """\
## Results

The retrieval ablation shows that removing retrieval drops citation recall from 83.48 to 60.11 and precision from 77.15 to 51.65 in the measured configuration of the system under study.

The retrieval ablation shows that removing retrieval drops citation recall from 83.48 to 60.11 and precision from 77.15 to 51.65 in the measured configuration of the system under study.

A distinct paragraph with different words appears here and should survive the dedupe pass because it is not similar to anything else in this section.
"""

deduped, dedupe_report = dedupe_paragraphs(DUPLICATE)
check("in-section duplicate removed", dedupe_report.duplicates_removed == 1)
check("surviving paragraph kept", "A distinct paragraph" in deduped)
check("duplicate text kept once", deduped.count("removing retrieval drops") == 1)

META = {
    "P001": {"title": "ARISE", "authors": ["Ada Lovelace"], "year": 2025, "venue": "arXiv", "doi": "10.1/abc"},
    "P002": {"title": "AutoSurvey", "authors": ["A", "B", "C", "D"], "year": None, "venue": ""},
}
section = render_references_section(META)
check("references heading rendered", section.startswith("## References"))
check("reference has canonical label", "[P001]" in section)
check("reference has author and year", "Ada Lovelace" in section and "2025" in section)
check("reference has doi link", "https://doi.org/10.1/abc" in section)
check("missing year degrades to n.d.", "n.d." in section)
check("many authors collapse to et al.", "et al." in section)

BASE = "## Body\n\nText [@P001].\n\n## References\n\nold placeholder\n"
attached = attach_references(BASE, META)
check("references section replaced", "old placeholder" not in attached)
check("references appended once", attached.count("## References") == 1)

combined, combined_report = apply_output_qa(NUMBERING, META)
check("orchestrator renumbers", "Table 1: Metrics table." in combined and "Table 2: Architecture table." in combined)
check("orchestrator attaches references", "[P001]" in combined and "[P002]" in combined)
check("orchestrator reports density", combined_report.prose_paragraphs >= 0)

STRUCT = "# Survey title\n\n## Empty section\n\n| A | B |\n|---|---|\n| 1 | 2 |\n\n## Body\n\nText [@P001].\n"
structure_warnings = check_structure(STRUCT)
check(
    "H1 title is not reported as a prose-less section",
    not any("Survey title" in warning for warning in structure_warnings),
)
check(
    "table-only section is reported",
    any("Empty section" in warning for warning in structure_warnings),
)

if failures:
    print("\nFAILED:")
    for label in failures:
        print(f"  - {label}")
    sys.exit(1)

print("\noutput qa test: OK")
