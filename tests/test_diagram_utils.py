"""Taxonomy trees must become real diagrams, not overflowing verbatim text.

The writer emits an indented box-drawing tree. The Markdown deliverable should
carry a Mermaid flowchart, and the LaTeX exporter needs a native fallback when
``mmdc`` is unavailable.
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.diagram_utils import (  # noqa: E402
    ascii_tree_to_mermaid,
    convert_ascii_trees_to_mermaid,
    mermaid_tree_to_latex,
    parse_ascii_tree,
)

TREE = """\
LLM-based survey generation
├── Family A: RAG with light refinement
│   ├── AutoSurvey — parallel drafting [@P002]
│   └── SurveyForge — temporal reranking [@P005]
└── Family B: Multi-agent orchestration
    └── SciSage — iterative critique [@P004]
"""

failures: list[str] = []


def check(label: str, ok: bool) -> None:
    if ok:
        print(f"OK   {label}")
    else:
        failures.append(label)


root = parse_ascii_tree(TREE)
check("tree root parsed", root is not None and root.label.startswith("LLM-based"))
check("first family parsed", bool(root and root.children and root.children[0].label.startswith("Family A")))
check(
    "nested leaf parsed",
    bool(
        root
        and root.children
        and root.children[0].children
        and root.children[0].children[0].label.startswith("AutoSurvey")
    ),
)

mermaid = ascii_tree_to_mermaid(TREE)
check("mermaid fence emitted", mermaid.startswith("```mermaid\ngraph TD"))
check("tree marker emitted", "%% surgen-ascii-tree" in mermaid)
check("quoted node labels emitted", 'n0["LLM-based survey generation"]' in mermaid)
check("edges emitted", "--> " in mermaid)
check("citations stripped from diagram labels", "[@P" not in mermaid)

markdown = f"Intro\n\n```text\n{TREE}```\n\nOutro\n\n```python\nprint('no tree')\n```\n"
converted = convert_ascii_trees_to_mermaid(markdown)
check("markdown tree converted", "```mermaid" in converted)
check("unrelated fence preserved", "```python\nprint('no tree')\n```" in converted)

latex = mermaid_tree_to_latex(mermaid)
check("latex fallback emits a figure", "\\begin{figure}" in latex)
check("latex fallback uses forest", "\\begin{forest}" in latex)
check("latex fallback keeps labels", "Family A: RAG with light" in latex)
check("latex fallback has no box drawing", "├" not in latex and "└" not in latex)
check("latex fallback has no citation keys", "[@P" not in latex)
check("latex fallback has a caption", "\\caption{" in latex)

if failures:
    print("\nFAILED:")
    for label in failures:
        print(f"  - {label}")
    sys.exit(1)

print("\ndiagram utils test: OK")
