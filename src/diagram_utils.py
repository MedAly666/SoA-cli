"""Diagram helpers for the SurGen Markdown deliverable.

The writer historically emitted a taxonomy as an indented ASCII tree inside a
plain fenced code block. Pandoc typeset that as verbatim text, which overflowed
the page in the PDF and was not a real diagram in Markdown viewers.

This module turns those blocks into a Mermaid flowchart for the Markdown
deliverable and can render the same graph as a LaTeX ``forest`` tree when the
Mermaid CLI (``mmdc``) is not installed.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

_TREE_FENCE = re.compile(r"```[^\n]*\n(?P<body>.*?)\n```", re.DOTALL)
_CITATION = re.compile(r"\s*\[@[^\]]+\]")
_CONNECTOR = re.compile(r"^([│├└─\s]*)(.*)$")
_MERMAID_NODE = re.compile(r'^\s*([A-Za-z0-9_]+)\["(.*)"\]\s*$')
_MERMAID_EDGE = re.compile(r"^\s*([A-Za-z0-9_]+)\s*-->\s*([A-Za-z0-9_]+)\s*$")

_LATEX_SPECIAL = {
    "\\": r"\textbackslash{}",
    "&": r"\&",
    "%": r"\%",
    "$": r"\$",
    "#": r"\#",
    "_": r"\_",
    "{": r"\{",
    "}": r"\}",
    "~": r"\textasciitilde{}",
    "^": r"\textasciicircum{}",
    "<": r"\textless{}",
    ">": r"\textgreater{}",
}
_LATEX_RE = re.compile("|".join(re.escape(key) for key in _LATEX_SPECIAL))


@dataclass
class TreeNode:
    label: str
    children: list["TreeNode"] = field(default_factory=list)


def _clean_label(label: str) -> str:
    return re.sub(r"\s+", " ", _CITATION.sub("", label)).strip()


def _escape_latex(value: str) -> str:
    return _LATEX_RE.sub(lambda match: _LATEX_SPECIAL[match.group(0)], value)


def _wrap_label(label: str, width: int = 30) -> list[str]:
    """Wrap a diagram label at word boundaries for a compact LaTeX node."""
    lines: list[str] = []
    current = ""
    for word in label.split():
        if not current:
            current = word
        elif len(current) + 1 + len(word) <= width:
            current = f"{current} {word}"
        else:
            lines.append(current)
            current = word
    if current:
        lines.append(current)
    return lines or [""]


def looks_like_ascii_tree(text: str) -> bool:
    """True when a fenced body contains box-drawing tree connectors."""
    lines = [line for line in text.splitlines() if line.strip()]
    return len(lines) >= 2 and any(("├" in line or "└" in line) for line in lines)


def parse_ascii_tree(text: str) -> TreeNode | None:
    """Parse an indented box-drawing tree into a node hierarchy.

    Depth is derived from the four-character prefix each level uses (for
    example ``│   `` or ``    ``) rather than from the connector count, because
    only the final segment of a prefix contains ``├`` or ``└``.
    """
    root: TreeNode | None = None
    stack: list[TreeNode] = []

    for line in text.splitlines():
        if not line.strip():
            continue
        match = _CONNECTOR.match(line.rstrip())
        if not match:
            continue
        prefix, raw_label = match.group(1), match.group(2)
        label = _clean_label(raw_label)
        if not label:
            continue

        depth = len(prefix) // 4
        if depth == 0 and (not prefix or prefix.strip() == ""):
            depth = 0

        node = TreeNode(label=label)
        if depth == 0:
            if root is None:
                root = node
                stack = [node]
            else:
                root.children.append(node)
            continue

        if root is None:
            root = node
            stack = [node]
            continue

        while len(stack) <= depth:
            stack.append(stack[-1])
        parent = stack[depth - 1]
        parent.children.append(node)
        stack = stack[:depth] + [node]

    return root


def _walk(root: TreeNode) -> list[TreeNode]:
    order: list[TreeNode] = []
    queue = [root]
    while queue:
        node = queue.pop(0)
        order.append(node)
        queue.extend(node.children)
    return order


def ascii_tree_to_mermaid(text: str, direction: str = "TD") -> str:
    """Convert an indented ASCII tree to a fenced Mermaid flowchart."""
    root = parse_ascii_tree(text)
    if root is None:
        return ""
    nodes = _walk(root)
    ids = {id(node): f"n{index}" for index, node in enumerate(nodes)}

    lines = [f"graph {direction}", "    %% surgen-ascii-tree"]
    for node in nodes:
        label = node.label.replace('"', "'").replace("#", "").strip()
        lines.append(f'    {ids[id(node)]}["{label}"]')
    for node in nodes:
        for child in node.children:
            lines.append(f"    {ids[id(node)]} --> {ids[id(child)]}")
    return "```mermaid\n" + "\n".join(lines) + "\n```"


def convert_ascii_trees_to_mermaid(markdown_text: str) -> str:
    """Replace box-drawing tree fences with Mermaid blocks.

    Other fenced blocks are left untouched.
    """

    def repl(match: re.Match[str]) -> str:
        body = match.group("body")
        if not looks_like_ascii_tree(body):
            return match.group(0)
        replacement = ascii_tree_to_mermaid(body)
        return replacement or match.group(0)

    return _TREE_FENCE.sub(repl, markdown_text)


def _mermaid_graph(source: str) -> tuple[list[str], dict[str, str], dict[str, list[str]]]:
    labels: dict[str, str] = {}
    edges: dict[str, list[str]] = {}
    order: list[str] = []
    for line in source.splitlines():
        node_match = _MERMAID_NODE.match(line)
        if node_match:
            node_id, label = node_match.group(1), node_match.group(2)
            labels[node_id] = label
            order.append(node_id)
            continue
        edge_match = _MERMAID_EDGE.match(line)
        if edge_match:
            parent, child = edge_match.group(1), edge_match.group(2)
            edges.setdefault(parent, []).append(child)
    return order, labels, edges


def mermaid_tree_to_latex(source: str, caption: str = "Taxonomy of methods.") -> str:
    """Render a simple Mermaid ``graph`` as a LaTeX ``forest`` figure.

    Only the subset emitted by :func:`ascii_tree_to_mermaid` is supported:
    quoted labels on their own lines and ``parent --> child`` edges.
    Returns an empty string when the source cannot be interpreted.
    """
    order, labels, edges = _mermaid_graph(source)
    if not labels or not edges:
        return ""

    children_of = {parent: set(children) for parent, children in edges.items()}
    all_children = {child for children in edges.values() for child in children}
    roots = [node for node in order if node not in all_children]
    if not roots:
        return ""

    def render(node_id: str, depth: int) -> list[str]:
        label_lines = _wrap_label(labels.get(node_id, node_id))
        escaped = r"\\".join(_escape_latex(line) for line in label_lines)
        indent = "  " * depth
        # Wrap the node text in braces so commas inside a label are not parsed
        # as forest key/value options.
        lines = [f"{indent}[{{{escaped}}}"]
        for child in edges.get(node_id, []):
            lines.extend(render(child, depth + 1))
        lines.append(f"{indent}]")
        return lines

    tree_lines: list[str] = []
    for root_id in roots:
        tree_lines.extend(render(root_id, 0))

    body = "\n".join(tree_lines)
    return (
        "\\begin{figure}[htbp]\n"
        "\\centering\n"
        "\\begin{adjustbox}{max width=\\linewidth}\n"
        "\\begin{forest}\n"
        "for tree={\n"
        "  grow'=0,\n"
        "  draw,\n"
        "  rounded corners,\n"
        "  align=left,\n"
        "  font=\\footnotesize,\n"
        "  inner sep=4pt,\n"
        "  edge={-latex},\n"
        "  l sep=1.4em,\n"
        "  s sep=0.5em,\n"
        "  anchor=west,\n"
        "  calign=first\n"
        "}\n"
        f"{body}\n"
        "\\end{forest}\n"
        "\\end{adjustbox}\n"
        f"\\caption{{{_escape_latex(caption)}}}\n"
        "\\end{figure}"
    )
