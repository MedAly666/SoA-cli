"""Build and compile the SurGen LangGraph."""

from typing import Literal
from langgraph.graph import StateGraph, END
from langgraph.checkpoint.memory import MemorySaver

from ..logging_config import get_logger
from ..logging_config import kv
from .state import SOAState
from .nodes import (
    theme_builder_node,
    reader_map_node,
    extractor_map_node,
    critic_map_node,
    vectorize_node,
    build_graph_node,
    cluster_node,
    interpret_clusters_node,
    synthesis_node,
    table_generator_node,
    writer_node,
    reflector_node,
    rubric_evaluator_node,
    reviewer_node,
    verifier_node,
    repair_node,
    final_output_node,
    figures_generator_node,
)

log = get_logger(__name__)


def route_after_verification(state: SOAState) -> Literal["repair", "final_output"]:
    """
    Conditional routing after verification.
    
    Decision logic:
    - If verification passed → final_output
    - If iteration >= max → final_output (give up)
    - Otherwise → repair
    """
    passed = state.get("verification_passed", False)
    iteration = state.get("repair_iteration", 0)
    max_iterations = state.get("max_repair_iterations", 3)
    report = state.get("hallucination_report") or {}
    
    if passed:
      log.info(kv("router.verification_passed", next_node="final_output"))
      return "final_output"

    # If verifier could not ground claims due provider/runtime failures and found
    # no concrete violations, repairing is unlikely to help and can cause long loops.
    if (
        isinstance(report, dict)
        and int(report.get("total_violations", 0)) == 0
        and report.get("status") in {"partial", "failed"}
    ):
      err = str(report.get("error") or "")
      if "Grounding LLM unavailable" in err or "LLM" in err:
        log.warning(
            kv(
                "router.verification_low_confidence",
                next_node="final_output",
                status=report.get("status"),
                reason="LLM grounding unavailable",
            )
        )
        return "final_output"

    # If no draft exists, repair cannot proceed meaningfully.
    if not (state.get("soa_draft") or "").strip():
      log.warning(kv("router.no_draft", next_node="final_output"))
      return "final_output"
    
    if iteration >= max_iterations:
      log.warning(
          kv(
              "router.max_iterations",
              next_node="final_output",
              iteration=iteration,
              max_iterations=max_iterations,
          )
      )
      return "final_output"
    
    log.info(
        kv(
            "router.repair",
            next_node="repair",
            iteration=iteration + 1,
            max_iterations=max_iterations,
        )
    )
    return "repair"


def route_after_reflector(state: SOAState) -> Literal["writer", "rubric_evaluator"]:
    """
    Conditional routing after hierarchical reflector.

    Decision logic:
    - If reflector passes all 3 levels -> rubric_evaluator
    - If reflector fails and rewrite attempts < 2 -> writer
    - If rewrite attempts >= 2 -> rubric_evaluator (force forward)
    """
    passed_level = int(state.get("reflector_passed_level", 0))
    attempts = int(state.get("reflector_rewrite_attempts", 0))

    if passed_level >= 3:
        log.info(kv("router.reflector_passed", next_node="rubric_evaluator"))
        return "rubric_evaluator"

    if attempts >= 2:
        log.warning(
            kv(
                "router.reflector_rewrite_limit",
                next_node="rubric_evaluator",
                attempts=attempts,
            )
        )
        return "rubric_evaluator"

    log.info(
        kv(
            "router.writer_rewrite",
            next_node="writer",
            attempt=attempts + 1,
            max_attempts=2,
        )
    )
    return "writer"


def build_graph() -> StateGraph:
    """
    Build the complete SurGen pipeline graph.
    
    Graph structure:
        START
          ↓
        theme_builder
          ↓
        reader_map (parallel)
          ↓
        extractor_map (parallel)
          ↓
        critic_map (parallel)
          ↓
        vectorize
          ↓
        build_graph
          ↓
        cluster
          ↓
        interpret_clusters
          ↓
        synthesis
          ↓
        table_generator (NEW)
          ↓
        writer
          ↓
        reflector
          ↓ [conditional]
        writer (rewrite loop, max 2) OR rubric_evaluator
          ↓
        reviewer (NEW)
          ↓
        verifier
          ↓
        repair
          ↓
        verifier [conditional]
          ↓
        END
    """
    
    # Create graph
    workflow = StateGraph(SOAState)
    
    # Add all nodes
    workflow.add_node("theme_builder", theme_builder_node)
    workflow.add_node("reader_map", reader_map_node)
    workflow.add_node("extractor_map", extractor_map_node)
    workflow.add_node("critic_map", critic_map_node)
    workflow.add_node("vectorize", vectorize_node)
    workflow.add_node("build_graph", build_graph_node)
    workflow.add_node("cluster", cluster_node)
    workflow.add_node("interpret_clusters", interpret_clusters_node)
    workflow.add_node("synthesis", synthesis_node)
    workflow.add_node("table_generator", table_generator_node)  # NEW
    workflow.add_node("writer", writer_node)
    workflow.add_node("reflector", reflector_node)
    workflow.add_node("rubric_evaluator", rubric_evaluator_node)
    workflow.add_node("reviewer", reviewer_node)  # NEW
    workflow.add_node("verifier", verifier_node)
    workflow.add_node("repair", repair_node)
    workflow.add_node("final_output", final_output_node)
    workflow.add_node("figures_generator", figures_generator_node)
    
    # Linear edges (deterministic flow)
    workflow.set_entry_point("theme_builder")
    workflow.add_edge("theme_builder", "reader_map")
    workflow.add_edge("reader_map", "extractor_map")
    workflow.add_edge("extractor_map", "critic_map")
    workflow.add_edge("critic_map", "vectorize")
    workflow.add_edge("vectorize", "build_graph")
    workflow.add_edge("build_graph", "cluster")
    workflow.add_edge("cluster", "interpret_clusters")
    workflow.add_edge("interpret_clusters", "synthesis")
    workflow.add_edge("synthesis", "table_generator")  # NEW: synthesis → table_generator
    workflow.add_edge("table_generator", "writer")     # NEW: table_generator → writer
    workflow.add_edge("writer", "reflector")

    workflow.add_conditional_edges(
      "reflector",
      route_after_reflector,
      {
        "writer": "writer",
        "rubric_evaluator": "rubric_evaluator",
      }
    )

    workflow.add_edge("rubric_evaluator", "reviewer")  # NEW: rubric_evaluator → reviewer
    workflow.add_edge("reviewer", "verifier")          # NEW: reviewer → verifier
    
    # Conditional edge after verification
    workflow.add_conditional_edges(
        "verifier",
        route_after_verification,
        {
            "repair": "repair",
        "final_output": "final_output"
        }
    )
    
    # Repair loops back to verifier
    workflow.add_edge("repair", "verifier")
    workflow.add_edge("final_output", "figures_generator")
    workflow.add_edge("figures_generator", END)
    
    return workflow


def compile_graph(checkpointer=None):
    """
    Compile the graph with optional checkpointing.
    
    Args:
        checkpointer: Optional checkpointer (e.g., MemorySaver())
    
    Returns:
        Compiled LangGraph app
    """
    workflow = build_graph()
    
    if checkpointer is None:
        checkpointer = MemorySaver()
    
    app = workflow.compile(checkpointer=checkpointer)
    
    return app
