"""
Automatic rewrite and self-repair loop for survey generation.
Built according to rewriter.md specifications.

Principle: Never rewrite the whole document.
Only rewrite provably broken sentences using explicit evidence.
"""

import json
from pathlib import Path
from .hallucination_detector import run_hallucination_checks


MAX_REPAIR_ITERATIONS = 3


def get_evidence(violation, extracted_db):
    """
    Get supporting evidence for a violation repair.
    Evidence must come from cited papers or be empty.
    """
    evidence = []
    
    # Get cited paper IDs
    citations = violation.get("citations", [])
    
    for pid in citations:
        if pid not in extracted_db:
            continue
        
        paper = extracted_db[pid]
        
        # Collect relevant facts
        evidence.extend(paper.get("claimed_contributions", []))
        evidence.extend(paper.get("limitations_explicit", []))
        evidence.extend(paper.get("assumptions", []))
        
        # Add method information
        if paper.get("prediction_component", {}).get("method"):
            evidence.append(f"Prediction method: {paper['prediction_component']['method']}")
        
        if paper.get("optimization_component", {}).get("method"):
            evidence.append(f"Optimization method: {paper['optimization_component']['method']}")
    
    return {
        "paper_id": citations,
        "facts": evidence[:10]  # Limit to top 10 facts
    }


def run_repair_agent(sentence, issue, evidence):
    """
    Run the repair agent to rewrite a single sentence.
    
    Args:
        sentence: The sentence to repair
        issue: The detected issue type
        evidence: Allowed evidence for rewriting
        
    Returns:
        Repaired sentence
    """
    from src.llm_client import LLMClient
    
    # Prepare input for repair agent
    repair_input = {
        "original_sentence": sentence,
        "issue_type": issue,
        "allowed_evidence": evidence
    }
    
    # Load system prompt
    from pathlib import Path
    
    try:
        prompt_path = Path("prompts/repair.system.txt")
        with open(prompt_path, "r", encoding='utf-8') as f:
            system_prompt = f.read()
    except FileNotFoundError:
        log.error(kv("repair.prompt_missing"))
        return sentence
    
    # Prepare user prompt
    user_prompt = json.dumps(repair_input, indent=2)
    
    # Call LLM via unified client
    client = LLMClient(timeout=60)  # Shorter timeout for repairs
    repaired = client.call(system_prompt, user_prompt)
    
    # Check for LLM failure
    if repaired.startswith("__LLM_FAILURE__:"):
        log.error(kv("repair.agent_failed", detail=str(repaired)[:500]))
        return sentence  # Return original if repair fails
    
    return repaired.strip() if repaired else sentence


def repair_document(soa_text, violations, extracted_db):
    """
    Iteratively repair document until all violations are fixed or max iterations reached.
    
    Args:
        soa_text: Original SoA text
        violations: List of detected violations
        extracted_db: Database of extracted papers
        
    Returns:
        (repaired_text, success)
    """
    repaired_text = soa_text
    
    log.info(kv("repair.loop_start", max_iterations=MAX_REPAIR_ITERATIONS))
    
    for iteration in range(MAX_REPAIR_ITERATIONS):
        log.info(
            kv(
                "repair.iteration",
                iteration=iteration + 1,
                max_iterations=MAX_REPAIR_ITERATIONS,
            )
        )
        
        if not violations:
            log.info(kv("repair.clean", violations=0))
            return repaired_text, True
        
        log.info(kv("repair.start", violations=len(violations)))
        
        # Process each violation
        repairs_made = 0
        for v in violations:
            # Skip violations without specific claims
            if "claim" not in v:
                continue
            
            claim = v["claim"]
            issue = v.get("issue", "unspecified")
            
            log.debug(kv("repair.claim", claim=claim[:60]))
            
            # Get evidence for repair
            evidence = get_evidence(v, extracted_db)
            
            # Run repair agent
            repaired_sentence = run_repair_agent(claim, issue, evidence)
            
            # Replace in text
            if repaired_sentence != claim:
                repaired_text = repaired_text.replace(claim, repaired_sentence)
                repairs_made += 1
                log.debug(kv("repair.claim_repaired"))
            else:
                log.debug(kv("repair.claim_unchanged"))
        
        log.info(kv("repair.repairs_made", count=repairs_made))
        
        # Re-validate
        log.info(kv("repair.revalidating"))
        
        # Re-run hallucination checks
        report = run_hallucination_checks(repaired_text, extracted_db)
        
        # Update violations for next iteration
        violations = [v for v in report["details"] if "claim" in v]
        
        if len(violations) == 0:
            log.info(kv("repair.resolved", violations=0))
            return repaired_text, True
    
    # Max iterations reached
    log.warning(
        kv(
            "repair.max_iterations",
            max_iterations=MAX_REPAIR_ITERATIONS,
            remaining_violations=len(violations),
        )
    )
    
    # Generate failure report
    failure_report = {
        "status": "failed",
        "iterations": MAX_REPAIR_ITERATIONS,
        "unrepairable_claims": [
            {
                "sentence": v.get("claim", ""),
                "reason": v.get("issue", "unknown")
            }
            for v in violations
            if "claim" in v
        ]
    }
    
    with open("artifacts/soa/repair_failure.json", 'w', encoding='utf-8') as f:
        json.dump(failure_report, f, indent=2)
    
    log.info(kv("repair.failure_report_saved", path="artifacts/soa/repair_failure.json"))
    
    return repaired_text, False


def repair_pipeline(soa_file, extracted_db, critic_db=None):
    """
    Complete repair pipeline: load, check, repair, save.
    
    Args:
        soa_file: Path to SoA LaTeX file
        extracted_db: Dictionary of extracted papers
        critic_db: Dictionary of critic assessments (optional)
        
    Returns:
        success status
    """
    # Load SoA text
    with open(soa_file, 'r', encoding='utf-8') as f:
        soa_text = f.read()
    
    log.info(kv("repair.loaded", path=str(soa_file)))
    
    # Run initial hallucination checks
    log.info(kv("repair.detecting"))
    violations_report = run_hallucination_checks(soa_text, extracted_db, critic_db)
    
    # Check if repair is needed
    if violations_report["total_violations"] == 0:
        log.info(kv("repair.clean", violations=0))
        
        # Save final version in multiple formats if requested
        import os
        from src.exporter import SOAExporter, export_all_formats
        
        output_format = os.getenv('OUTPUT_FORMAT', 'latex')
        exporter = SOAExporter()
        output_dir = "artifacts/soa"
        base_name = "survey_final"
        
        if output_format == "all":
            export_all_formats(soa_text, output_dir, base_name)
        elif output_format == "latex":
            exporter.to_latex(soa_text, f"{output_dir}/{base_name}.tex")
        elif output_format == "markdown":
            exporter.to_markdown(soa_text, f"{output_dir}/{base_name}.md")
        elif output_format == "docx":
            try:
                exporter.to_docx(soa_text, f"{output_dir}/{base_name}.docx")
            except ImportError:
                log.warning(kv("export.docx_unavailable", fallback="latex"))
                exporter.to_latex(soa_text, f"{output_dir}/{base_name}.tex")
        
        log.info(kv("export.saved", path=f"{output_dir}/{base_name}.*"))
        return True
    
    # Extract violations with claims
    violations = [v for v in violations_report["details"] if "claim" in v or v.get("detector") == "fact_coverage"]
    
    log.warning(kv("repair.violations_detected", count=len(violations)))
    
    # Run repair loop
    final_text, success = repair_document(soa_text, violations, extracted_db)
    
    # Save final version
    import os
    from src.exporter import SOAExporter, export_all_formats
    
    output_format = os.getenv('OUTPUT_FORMAT', 'latex')
    exporter = SOAExporter()
    output_dir = "artifacts/soa"
    base_name = "survey_final" if success else "survey_repaired_partial"
    
    if success:
        if output_format == "all":
            export_all_formats(final_text, output_dir, base_name)
        elif output_format == "latex":
            exporter.to_latex(final_text, f"{output_dir}/{base_name}.tex")
        elif output_format == "markdown":
            exporter.to_markdown(final_text, f"{output_dir}/{base_name}.md")
        elif output_format == "docx":
            try:
                exporter.to_docx(final_text, f"{output_dir}/{base_name}.docx")
            except ImportError:
                log.warning(kv("export.docx_unavailable", fallback="latex"))
                exporter.to_latex(final_text, f"{output_dir}/{base_name}.tex")
        
        log.info(kv("repair.success", path=f"{output_dir}/{base_name}.*"))
        return True
    else:
        # For partial repairs, always save as LaTeX
        exporter.to_latex(final_text, f"{output_dir}/{base_name}.tex")
        
        log.warning(
            kv(
                "repair.partial",
                path=f"{output_dir}/{base_name}.tex",
                details="artifacts/soa/repair_failure.json",
            )
        )
        return False


if __name__ == "__main__":
    import sys
    
    if len(sys.argv) < 3:
        log.info("Usage: python repair_loop.py <soa_file> <extracted_folder>")
        sys.exit(1)
    
    # Load extracted papers
    extracted_path = Path(sys.argv[2])
    extracted_db = {}
    # Load extracted facts - JSON only
    for f in list(extracted_path.glob("*.json")):
        with open(f, 'r', encoding='utf-8') as file:
            data = json.load(file)
        extracted_db[data["paper_id"]] = data
    
    # Run repair pipeline
    success = repair_pipeline(sys.argv[1], extracted_db)
    
    sys.exit(0 if success else 1)
