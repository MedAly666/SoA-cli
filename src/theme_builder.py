#!/usr/bin/env python3
"""
Thematic Contract Builder - Stage 0
Single source of truth that defines what matters before any agent runs.

This module creates an immutable thematic contract that guides all downstream agents
to focus only on globally relevant information.
"""

import json
import os
from pathlib import Path
import sys
from src.logging_config import get_logger
from src.logging_config import kv

log = get_logger('__name__')


THEME_CONTRACT_FILE = "thematic_contract.json"
LEGACY_THEME_CONTRACT_FILE = "THEMATIC_CONTRACT.json"
THEME_INPUT_REQUIRED_FIELDS = [
    "title",
    "research_goals",
    "specific_constraints",
    "what_to_exclude"
]


def _validate_theme_input(data: dict) -> None:
    """Validate generated theme_input structure."""
    if not isinstance(data, dict):
        raise ValueError("theme_input must be a JSON object")

    for field in THEME_INPUT_REQUIRED_FIELDS:
        if field not in data:
            raise ValueError(f"theme_input missing required field: {field}")

    if not isinstance(data["title"], str) or not data["title"].strip():
        raise ValueError("theme_input.title must be a non-empty string")

    for list_field in ["research_goals", "specific_constraints", "what_to_exclude"]:
        value = data[list_field]
        if not isinstance(value, list) or not value:
            raise ValueError(f"theme_input.{list_field} must be a non-empty list")
        if not all(isinstance(item, str) and item.strip() for item in value):
            raise ValueError(f"theme_input.{list_field} must contain non-empty strings")


def _looks_like_template_theme_input(data: dict) -> bool:
    """Return True when theme_input appears to be untouched template content."""
    if not isinstance(data, dict):
        return False
    title = str(data.get("title", "")).strip().lower()
    goals = [str(x).strip().lower() for x in data.get("research_goals", []) if isinstance(x, str)]
    constraints = [str(x).strip().lower() for x in data.get("specific_constraints", []) if isinstance(x, str)]
    excludes = [str(x).strip().lower() for x in data.get("what_to_exclude", []) if isinstance(x, str)]

    template_markers = [
        "goal 1 (e.g.,",
        "goal 2 (e.g.,",
        "goal 3 (e.g.,",
        "goal 4 (e.g.,",
        "must focus on operational decisions, not clinical outcomes",
        "hospital staffing",
        "triage policy design",
    ]

    haystack = "\n".join(goals + constraints + excludes)
    marker_hits = sum(1 for marker in template_markers if marker in haystack)
    return (
        title in {"", "your thesis/paper title here"}
        or marker_hits >= 3
    )


def _prompt_user_theme_description() -> str:
    """Prompt user for a short natural language theme description."""
    log.info(kv("theme.input_missing", path="theme_input.json"))
    log.info("Please enter a short description of your research theme.")
    log.info("Example: 'Analyze multimodal impact of ASR/OCR transcription errors on downstream NLP tasks.'")

    while True:
        description = input("\nTheme description: ").strip()
        if len(description) >= 10:
            return description
        log.warning(kv('theme.description_too_short', minimum_length=10))


def _generate_theme_input_from_description(description: str, output_file: str, model=None) -> dict:
    """Generate theme_input.json from natural language description using LLM."""
    try:
        from src.llm_client import LLMClient
    except ModuleNotFoundError:
        from llm_client import LLMClient
    from pathlib import Path

    # Load system prompt from file
    prompt_path = Path("prompts/theme_description_to_json.system.txt")
    with open(prompt_path, 'r', encoding='utf-8') as f:
        system_prompt = f.read()

    user_prompt = f"""Theme description:
{description}

Generate theme_input.json now."""

    client = LLMClient(model=model, timeout=int(os.getenv('LLM_TIMEOUT', '120')))
    output_text = client.call(system_prompt, user_prompt)

    if output_text.startswith("__LLM_FAILURE__:"):
        raise RuntimeError(f"Failed to generate theme input from description: {output_text}")

    json_start = output_text.find('{')
    json_end = output_text.rfind('}') + 1
    if json_start >= 0 and json_end > json_start:
        output_text = output_text[json_start:json_end]

    if not output_text.strip():
        raise RuntimeError(
            "LLM returned empty output while generating theme_input.json. "
            "Check LLM API configuration (LLM_API_STYLE / LLM_API_BASE / LLM_API_KEY / LLM_MODEL)."
        )

    try:
        generated = json.loads(output_text)
    except json.JSONDecodeError as e:
        raise RuntimeError(
            "LLM returned non-JSON output while generating theme_input.json. "
            f"Raw head: {output_text[:200]!r}"
        ) from e
    _validate_theme_input(generated)

    with open(output_file, 'w', encoding='utf-8') as f:
        json.dump(generated, f, indent=2)

    log.info(kv("theme.input_generated", path=output_file))
    return generated


def ensure_theme_input(user_input_file: str = "theme_input.json", model=None) -> dict:
    """Ensure theme_input.json exists; generate it interactively if missing."""
    input_path = Path(user_input_file)

    if input_path.exists():
        with open(input_path, 'r', encoding='utf-8') as f:
            user_input = json.load(f)

        # If a default template exists, auto-regenerate from a natural-language
        # description instead of silently using placeholder content.
        if _looks_like_template_theme_input(user_input):
            log.warning(
                kv(
                    "theme.input_is_placeholder",
                    path=user_input_file,
                )
            )
            if sys.stdin.isatty():
                description = _prompt_user_theme_description()
                return _generate_theme_input_from_description(description, user_input_file, model=model)
            raise RuntimeError(
                f"{user_input_file} contains template placeholders. "
                "Replace it with your real scope JSON (title/research_goals/constraints/exclusions) "
                "or run interactively to auto-generate from a description."
            )

        _validate_theme_input(user_input)
        return user_input

    if not sys.stdin.isatty():
        create_theme_input_template(user_input_file)
        raise RuntimeError(
            f"{user_input_file} not found and interactive input is unavailable. "
            f"Template created at {user_input_file}; please fill it and run again."
        )

    description = _prompt_user_theme_description()

    try:
        return _generate_theme_input_from_description(description, user_input_file, model=model)
    except Exception as e:
        log.warning(
            kv(
                "theme.input_generation_failed",
                path=user_input_file,
                error_type=type(e).__name__,
                error=str(e),
                fallback="editable_template",
            )
        )
        create_theme_input_template(user_input_file)
        raise RuntimeError(
            f"Auto-generation failed. Template created at {user_input_file}; "
            f"please edit it and rerun."
        )


def build_thematic_contract(user_input_file="theme_input.json", model=None):
    """
    Build the global thematic contract from user input.
    
    This runs ONCE at the start of the pipeline and creates an immutable
    contract that all agents must obey.
    
    Args:
        user_input_file: Path to user's research scope definition
        model: LLM model to use
        
    Returns:
        Dictionary containing the thematic contract
    """
    log.info(kv("theme.contract_stage", stage="build_thematic_contract"))
    
    # Ensure user input exists (interactive generation if missing)
    user_input = ensure_theme_input(user_input_file, model=model)
    
    log.info(kv("theme.scope_loaded", title=user_input.get("title", "Not specified")))
    
    # Load system prompt
    system_prompt_path = Path("prompts/theme_builder.system.txt")
    if not system_prompt_path.exists():
        raise RuntimeError(f"System prompt not found: {system_prompt_path}")
    
    with open(system_prompt_path, 'r', encoding='utf-8') as f:
        system_prompt = f.read()
    
    # Construct combined prompt for Qwen
    user_input_json = json.dumps(user_input, indent=2)
    combined_prompt = f"""{system_prompt}

# Input

```json
{user_input_json}
```

Generate a thematic contract based on the above input. Return ONLY valid JSON with no markdown formatting."""
    
    # Run theme builder agent
    output_file = THEME_CONTRACT_FILE
    
    try:
        try:
            from src.llm_client import LLMClient
        except ModuleNotFoundError:
            from llm_client import LLMClient
        
        log.info(kv("theme.contract_generating"))
        
        # Call LLM via unified client
        client = LLMClient(model=model, timeout=int(os.getenv('LLM_TIMEOUT', '120')))
        output_text = client.call(system_prompt, user_input_json + "\n\nGenerate a thematic contract based on the above input. Return ONLY valid JSON with no markdown formatting.")
        
        # Check for LLM failure
        if output_text.startswith("__LLM_FAILURE__:"):
            raise RuntimeError(f"Theme builder failed: {output_text}")
        
        # Try to find JSON object in the text
        json_start = output_text.find('{')
        json_end = output_text.rfind('}') + 1
        if json_start >= 0 and json_end > json_start:
            output_text = output_text[json_start:json_end]
        
        contract = json.loads(output_text)
        
        # Validate contract structure
        required_fields = [
            "global_theme",
            "core_questions",
            "in_scope",
            "out_of_scope",
            "preferred_methods",
            "evaluation_focus"
        ]
        
        for field in required_fields:
            if field not in contract:
                raise ValueError(f"Theme contract missing required field: {field}")
        
        # Save final contract (new canonical name)
        with open(output_file, 'w', encoding='utf-8') as f:
            json.dump(contract, f, indent=2)

        # Backward compatibility for older scripts/tools that still expect
        # THEMATIC_CONTRACT.json.
        with open(LEGACY_THEME_CONTRACT_FILE, 'w', encoding='utf-8') as f:
            json.dump(contract, f, indent=2)
        
        log.info(kv("theme.contract_created", path=output_file))
        log.info(kv("theme.contract_summary", theme=contract["global_theme"]))
        log.info(kv("theme.scope_counts", in_scope=len(contract["in_scope"]),
                   out_of_scope=len(contract["out_of_scope"]),
                   core_questions=len(contract["core_questions"])))
        
        return contract
        
    except json.JSONDecodeError as e:
        log.warning(
            kv(
                "theme.contract_invalid_json",
                error_type=type(e).__name__,
                error=str(e),
                raw_output=output_text[:500],
            )
        )
        raise
    except Exception as e:
        log.error(
            kv(
                "theme.contract_failed",
                error_type=type(e).__name__,
                error=str(e),
            )
        )
        raise


def load_thematic_contract(contract_file=THEME_CONTRACT_FILE):
    """
    Load existing thematic contract.
    
    Returns:
        Dictionary containing the thematic contract
    """
    path = Path(contract_file)
    legacy_path = Path(LEGACY_THEME_CONTRACT_FILE)
    if not path.exists() and legacy_path.exists():
        path = legacy_path
    if not path.exists():
        raise RuntimeError(f"Thematic contract not found: {contract_file}")
    
    with open(path, 'r', encoding='utf-8') as f:
        return json.load(f)


def create_theme_input_template(output_file="theme_input.json"):
    """
    Create a template for user to fill in their research scope.
    """
    template = {
        "title": "Your Thesis/Paper Title Here",
        "research_goals": [
            "goal 1 (e.g., dynamic ambulance relocation)",
            "goal 2 (e.g., predict-then-optimize methods)",
            "goal 3 (e.g., real-time decision making)",
            "goal 4 (e.g., urban EMS systems)"
        ],
        "specific_constraints": [
            "Must focus on operational decisions, not clinical outcomes",
            "Real-time or near-real-time methods only",
            "Urban context primarily"
        ],
        "what_to_exclude": [
            "Hospital staffing",
            "Triage policy design",
            "Non-emergency logistics",
            "Clinical outcome prediction"
        ]
    }
    
    with open(output_file, 'w', encoding='utf-8') as f:
        json.dump(template, f, indent=2)
    
    log.info(kv("theme.template_created", path=output_file))


def detect_theme_violation(text, contract):
    """
    Detect if text violates the thematic contract.
    
    This is a hard guardrail - violations are automatically flagged.
    
    Args:
        text: Text to check
        contract: Thematic contract dictionary
        
    Returns:
        List of violations (empty if clean)
    """
    violations = []
    text_lower = text.lower()
    
    # Check for out-of-scope terms
    for oos in contract.get("out_of_scope", []):
        if len(oos) > 3 and oos.lower() in text_lower:
            violations.append({
                "type": "out_of_scope",
                "term": oos,
                "severity": "high"
            })
    
    return violations


def thematic_filter_paper(paper, contract):
    """
    Determine if a paper is thematically relevant.
    
    This is used before embedding to ensure vector DB contains only relevant papers.
    Uses flexible keyword matching instead of exact phrase matching.
    
    Args:
        paper: Extracted paper dictionary
        contract: Thematic contract dictionary
        
    Returns:
        Boolean - True if paper is relevant
    """
    # Get in_scope and out_of_scope terms from contract
    in_scope = contract.get("in_scope", [])
    out_of_scope = contract.get("out_of_scope", [])
    
    # Recursively extract all text from nested structures
    def extract_all_text(obj, max_depth=5, current_depth=0):
        """Recursively extract text from any JSON structure"""
        if current_depth > max_depth:
            return []
        
        texts = []
        if isinstance(obj, dict):
            for v in obj.values():
                texts.extend(extract_all_text(v, max_depth, current_depth + 1))
        elif isinstance(obj, list):
            for item in obj:
                texts.extend(extract_all_text(item, max_depth, current_depth + 1))
        elif isinstance(obj, str):
            if len(obj) > 5:  # Skip very short strings
                texts.append(obj)
        elif obj is not None:
            texts.append(str(obj))
        return texts
    
    # Collect all text from the paper
    paper_text_parts = extract_all_text(paper)
    
    # Combine all text
    paper_text = " ".join(paper_text_parts).lower()
    
    # Extract key terms from in_scope items (e.g., "ambulance", "relocation", "ems", "demand", etc.)
    in_scope_keywords = set()
    for scope_item in in_scope:
        # Split into words and keep substantive ones (3+ chars, not common words)
        words = scope_item.lower().split()
        keywords = [w.strip('(),.:;') for w in words if len(w) > 3 and w not in {'using', 'with', 'from', 'that', 'this', 'have'}]
        in_scope_keywords.update(keywords)
    
    # Check for keyword matches (need at least 2 keywords to match)
    keyword_matches = sum(1 for kw in in_scope_keywords if kw in paper_text)
    keyword_threshold = min(3, max(1, len(in_scope_keywords) // 4))  # Adaptive threshold
    
    in_scope_match = keyword_matches >= keyword_threshold
    
    # Check for out-of-scope terms (strict matching)
    out_of_scope_match = any(
        oos.lower() in paper_text 
        for oos in out_of_scope 
        if len(oos) > 3
    )
    
    # Paper is relevant if it matches enough keywords AND does not match out-of-scope
    is_relevant = in_scope_match and not out_of_scope_match
    
    return is_relevant


def inject_theme_into_input(data, contract):
    """
    Inject thematic contract into agent input data.
    
    This ensures every agent receives the global theme.
    
    Args:
        data: Agent input dictionary
        contract: Thematic contract dictionary
        
    Returns:
        Modified data with contract injected
    """
    data["thematic_contract"] = contract
    return data


def print_theme_summary(contract):
    """
    Print a human-readable summary of the thematic contract.
    """
    log.info(kv("theme.summary_start"))
    
    log.info(kv("theme.global_theme", value=contract["global_theme"]))
    
    log.info(kv("theme.core_questions", count=len(contract["core_questions"])))
    for i, q in enumerate(contract["core_questions"], 1):
        log.info(kv("theme.core_question", index=i, question=q))
    
    log.info(kv("theme.in_scope", count=len(contract["in_scope"])))
    for item in contract["in_scope"]:
        log.info(kv("theme.in_scope_item", item=item))
    
    log.info(kv("theme.out_of_scope", count=len(contract["out_of_scope"])))
    for item in contract["out_of_scope"]:
        log.info(kv("theme.out_of_scope_item", item=item))
    
    log.info(kv("theme.preferred_methods", count=len(contract["preferred_methods"])))
    for method in contract["preferred_methods"]:
        log.info(kv("theme.preferred_method", method=method))
    
    log.info(kv("theme.evaluation_focus", count=len(contract["evaluation_focus"])))
    for metric in contract["evaluation_focus"]:
        log.info(kv("theme.evaluation_metric", metric=metric))
    


if __name__ == "__main__":
    import sys
    
    if len(sys.argv) > 1:
        if sys.argv[1] == "template":
            create_theme_input_template()
        elif sys.argv[1] == "build":
            contract = build_thematic_contract()
            print_theme_summary(contract)
        elif sys.argv[1] == "show":
            contract = load_thematic_contract()
            print_theme_summary(contract)
        else:
            log.info("Usage:")
            log.info("python theme_builder.py template  - Create input template")
            log.info("python theme_builder.py build     - Build thematic contract")
            log.info("python theme_builder.py show      - Show existing contract")
    else:
        log.info("Creating theme input template...")
        create_theme_input_template()
        log.info("\nEdit theme_input.json, then run:")
        log.info("python theme_builder.py build")
