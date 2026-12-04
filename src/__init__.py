"""
SurGen Core Modules

Production-grade multi-agent system for survey generation.
"""

from typing import Any

__version__ = "1.0.0"

# Public helpers are exposed lazily (PEP 562) so importing this package never
# requires the optional vector stack (sentence-transformers / faiss). The live
# graph imports `src.graph.*`, which in turn imports these modules eagerly.

_LAZY_EXPORTS = {
    "build_thematic_contract": "src.theme_builder",
    "load_thematic_contract": "src.theme_builder",
    "inject_theme_into_input": "src.theme_builder",
    "print_theme_summary": "src.theme_builder",
    "thematic_filter_paper": "src.theme_builder",
    "detect_theme_violation": "src.theme_builder",
    "build_vector_db": "src.vectorize",
    "get_embedder": "src.vectorize",
    "load_vector_db": "src.vectorize",
    "run_similarity_clustering": "src.similarity_cluster",
    "run_hallucination_checks": "src.hallucination_detector",
    "repair_pipeline": "src.repair_loop",
}

__all__ = [
    "build_thematic_contract",
    "load_thematic_contract",
    "inject_theme_into_input",
    "print_theme_summary",
    "thematic_filter_paper",
    "detect_theme_violation",
    "build_vector_db",
    "get_embedder",
    "load_vector_db",
    "run_similarity_clustering",
    "run_hallucination_checks",
    "repair_pipeline",
]


def __getattr__(name: str) -> Any:
    module_path = _LAZY_EXPORTS.get(name)
    if module_path is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

    from importlib import import_module

    value = getattr(import_module(module_path), name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(_LAZY_EXPORTS))
