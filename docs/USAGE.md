# SurGen User Guide

Complete guide to using SurGen efficiently for generating publication-quality surveys.

## Table of Contents

1. [Getting Started](#getting-started)
2. [Workflow Overview](#workflow-overview)
3. [Defining Your Research Theme](#defining-your-research-theme)
4. [Preparing Papers](#preparing-papers)
5. [Running the Pipeline](#running-the-pipeline)
6. [Understanding Output](#understanding-output)
7. [Optimizing Quality](#optimizing-quality)
8. [Advanced Features](#advanced-features)
9. [Troubleshooting](#troubleshooting)

## Getting Started

### Prerequisites

1. **Python 3.10+**
2. **LLM API access** - One of:
   - Any OpenAI-compatible API (OpenAI, OpenRouter, NVIDIA NIM, Groq, DeepSeek, Together, Mistral, Ollama, LM Studio, vLLM, ...)
   - Anthropic Messages API
   - Google Gemini API

### Installation

```bash
# Clone and install
git clone <repo-url>
cd SurGen
pip install -r requirements.txt

# Configure
cp .env.example .env
# Edit .env: set LLM_API_STYLE, LLM_API_BASE, LLM_API_KEY, LLM_MODEL
```

### First Run

```bash
# Add papers
mkdir -p papers
cp /path/to/papers/*.pdf papers/

# Run
python surgen.py

# Output: output/survey.md
```

## Workflow Overview

### Standard Workflow

```
1. Define Theme → 2. Add Papers → 3. Run Pipeline → 4. Review Output
```

### Detailed Steps

1. **Theme Definition**
   - Interactive prompt OR manual `theme_input.json`
   - System generates `thematic_contract.json`

2. **Paper Collection**
   - Manual: Drop PDFs in `papers/`
   - Automatic: Use `--search-papers` (PRISMA methodology)

3. **Pipeline Execution**
   - 18-stage LangGraph pipeline
   - Parallel processing (reader, extractor, critic)
   - Automatic quality validation and repair

4. **Output Review**
   - `output/survey.md` - Final survey
   - Quality reports and stage payloads in PostgreSQL (`artifacts`, `metrics`)

## Defining Your Research Theme

### Why Theme Matters

The thematic contract:
- Defines scope boundaries (in/out)
- Lists core research questions
- Guides all agents to focus on relevant content
- Prevents scope drift

### Method 1: Interactive (Recommended)

```bash
python surgen.py
# Prompt: "Enter theme description:"
# Example: "Deep learning methods for medical image segmentation"
```

System generates:
- `theme_input.json` - Structured input
- `thematic_contract.json` - Final contract

### Method 2: Manual Control

```bash
# Create template
python -m src.theme_builder template

# Edit theme_input.json
{
  "title": "Your Research Title",
  "research_goals": [
    "Goal 1: Analyze X methods",
    "Goal 2: Compare Y approaches",
    "Goal 3: Identify gaps in Z"
  ],
  "specific_constraints": [
    "Focus on supervised learning only",
    "Papers from 2020-2024",
    "Medical imaging domain"
  ],
  "what_to_exclude": [
    "Unsupervised methods",
    "Non-medical applications",
    "Theoretical-only papers"
  ]
}

# Build contract
python -m src.theme_builder build

# Review
python -m src.theme_builder show
```

### Theme Best Practices

**Good Theme**:
```json
{
  "title": "Transformer Architectures for Time Series Forecasting",
  "research_goals": [
    "Compare attention mechanisms for temporal data",
    "Analyze scalability to long sequences",
    "Evaluate performance on multivariate forecasting"
  ],
  "specific_constraints": [
    "Transformer-based models only",
    "Time series domain",
    "Empirical evaluation required"
  ],
  "what_to_exclude": [
    "RNN/LSTM architectures",
    "Image/text domains",
    "Purely theoretical work"
  ]
}
```

**Bad Theme** (too vague):
```json
{
  "title": "Machine Learning",
  "research_goals": ["Study ML methods"],
  "specific_constraints": ["Recent papers"],
  "what_to_exclude": ["Old papers"]
}
```

## Preparing Papers

### Manual Collection

```bash
# Simply add PDFs
cp ~/Downloads/*.pdf papers/
python surgen.py
```

**Recommendations**:
- 10-50 papers: Focused survey
- 50-100 papers: Comprehensive survey
- 100+ papers: May need to increase `MAX_WORKERS` and `LLM_TIMEOUT`

### Automatic Paper Search (PRISMA)

```bash
# Step 1: Search
python surgen.py --search-papers
# Generates: paper_candidates.json

# Step 2: Review candidates
# Edit paper_candidates.json:
# - Set "status": "approved" for papers you want
# - Set "status": "rejected" for papers to exclude

# Step 3: Download
python surgen.py --download-papers
# Downloads approved papers to papers/

# Step 4: Run pipeline
python surgen.py
```

**Configure Search** (in `.env`):
```bash
PAPER_SOURCES=semantic_scholar,arxiv
PAPER_MAX_RESULTS=50
PAPER_MIN_YEAR=2015
PAPER_MIN_CITATIONS=10
PAPER_REQUIRE_WHITELIST=true
```

### Paper Quality Tips

**Include**:
- Peer-reviewed conference/journal papers
- Papers with clear methodology
- Papers with empirical evaluation
- Papers from reputable venues

**Exclude**:
- Preprints without peer review (unless very recent)
- Papers without methodology section
- Papers without results
- Duplicate papers (same work, different venues)

## Running the Pipeline

### Basic Run

```bash
python surgen.py
```

### Common Options

```bash
# Clear legacy local artifacts (does not clear DB caches)
python surgen.py --clean

# More repair iterations (better quality)
python surgen.py --max-repair 5

# Auto-detect cluster count
python surgen.py --clusters auto

# Custom cluster count
python surgen.py --clusters 8

# Resume from checkpoint
python surgen.py --resume

# Resume a specific run thread
python surgen.py --thread-id my-run-01 --resume

# Custom papers directory
python surgen.py --papers /path/to/papers

# Fail closed when verification does not pass (exit code 2)
python surgen.py --strict

# Warn when the corpus has fewer than N papers
python surgen.py --min-papers 12
```

### Delivery Status

Every run records `delivery.status` in `logs/run_summary.json`:
`verified`, `unverified` (verification incomplete) or
`unverified_repair_exhausted`.

| Mode | `output/survey.md` | Extra file |
| --- | --- | --- |
| Verified | The survey | `survey.unverified.md` removed |
| Unverified (default) | Survey with an `UNVERIFIED` banner | Prior version kept as `survey.previous.md` |
| Unverified + `--strict` | Left untouched | Survey written to `survey.unverified.md`; exit 2 |

### Configuration Tuning

### Checkpoint / Resume Behavior

- SurGen writes stage-by-stage checkpoints to `.checkpoints/<thread-id>.json`.
- Use `--thread-id` consistently to resume the same run state.
- `--resume` restores the saved state, but the graph still re-executes from `theme_builder`; unchanged papers are skipped via the PostgreSQL `paper_processing_cache`.
- Checkpointing is independent of LangGraph's in-memory saver and survives process restarts.

### Cross-Model Reviewer (Recommended)

To avoid self-review bias, point the reviewer at a different API or model:

```bash
export LLM_API_STYLE=openai
export LLM_API_BASE=https://openrouter.ai/api/v1
export LLM_MODEL=openai/gpt-4o-mini

export REVIEWER_LLM_API_STYLE=anthropic
export REVIEWER_LLM_API_BASE=https://api.anthropic.com/v1
export REVIEWER_LLM_API_KEY=sk-ant-...
export REVIEWER_LLM_MODEL=claude-sonnet-4-5
```

If `REVIEWER_LLM_*` is not set, the reviewer reuses the main model (self-review).

> **Migrating from CLI mode:** `LLM_PROVIDER` and `REVIEWER_LLM_PROVIDER` are no longer read. SurGen now calls HTTP APIs directly; configure `LLM_API_STYLE`, `LLM_API_BASE`, `LLM_API_KEY`, and `LLM_MODEL` instead.

Edit `.env` for your needs:

**For Speed**:
```bash
MAX_WORKERS=20          # More parallel processing
LLM_TIMEOUT=60          # Shorter timeout
MAX_PDF_CHARS=20000     # Less text per paper
```

**For Quality**:
```bash
MAX_WORKERS=5           # More careful processing
LLM_TIMEOUT=600         # Allow longer LLM calls
MAX_PDF_CHARS=50000     # More text per paper
USE_SEMANTIC_PDF=true   # Extract figures/tables
```

**For Large Surveys (100+ papers)**:
```bash
MAX_WORKERS=15
LLM_TIMEOUT=900
CLUSTER_COUNT=12
```

### Pipeline Stages

The pipeline runs 18 stages automatically:

1. **theme_builder**: Create thematic contract
2. **reader_map**: Parse PDFs (parallel)
3. **extractor_map**: Extract facts (parallel)
4. **critic_map**: Assess quality (parallel)
5. **vectorize**: Build sentence-transformers embeddings for clustering and RAG
6. **build_graph**: Build citation network
7. **cluster**: Group similar papers (k-means with silhouette auto-detection; heuristic fallback)
8. **interpret_clusters**: Name clusters with LLM
9. **synthesis**: Cross-paper insights
10. **table_generator**: Generate comparison tables grounded in extracted facts
11. **writer**: Generate survey (may loop back via reflector)
12. **reflector**: LLM quality check (may loop to writer, max 2 rewrites)
13. **rubric_evaluator**: LLM multi-dimensional scoring
14. **reviewer**: Cross-model peer review (set `REVIEWER_LLM_*` for genuine cross-model review)
15. **verifier**: Detect hallucinations (citation key validation + LLM claim grounding)
16. **repair**: Fix issues (may loop to verifier, up to `--max-repair` iterations)
17. **final_output**: Finalize and persist timing
18. **figures_generator**: Embed Mermaid diagrams into draft

**Typical Runtime**:
- 10 papers: 10-20 minutes
- 50 papers: 30-60 minutes
- 100 papers: 1-2 hours

## Understanding Output

### Primary Output

**output/survey.md**
- Final survey in Markdown format
- Pandoc-compatible (can convert to LaTeX, PDF, DOCX)
- Ready for submission after manual review

**Structure**:
```markdown
# Title

## Abstract

## Introduction

## Background

## Methodology Taxonomy

## Comparative Analysis

## Cross-Cutting Synthesis

## Research Gaps

## Future Directions

## Conclusion

## References
```

### Quality Reports

**PostgreSQL `artifacts` (`logical_name='rubric_evaluator.scores'`)**
```json
{
   "scores": {"coverage": 4.0, "grounding": 4.2, "organization": 4.1, "clarity": 4.0},
   "failing": [],
   "method": "llm"
}
```

**Interpretation**:
- 5.0: Exceptional (top 5%)
- 4.0-4.9: Strong (top 20%)
- 3.0-3.9: Adequate (top 50%)
- 2.0-2.9: Weak (needs work)
- 1.0-1.9: Poor (major revision)

**PostgreSQL `artifacts` (`logical_name='verifier.hallucination_report'`)**
```json
{
  "total_claims_checked": 150,
  "total_violations": 2,
  "hallucination_rate": 0.013,
  "repair_triggered": true,
  "status": "completed"
}
```

**Interpretation**:
- 0% violations: Perfect
- <5% violations: Excellent
- 5-10% violations: Good (repaired)
- >10% violations: Needs manual review

### Intermediate Artifacts

**thematic_contract.json**
- Research scope definition
- Core questions
- In/out scope boundaries

**PostgreSQL `artifacts` table**
- Contains stage payloads (`reader.outputs`, `extractor.outputs`, `critic.outputs`, `cluster.raw_clusters`, `synthesis.outputs`, etc.)
- Query by `run_id`, `stage_name`, or `logical_name`

**.checkpoints/<thread-id>.json**
- Crash-safe pipeline state, rewritten after each stage
- Useful for `--resume` and debugging; the pipeline logs to stdout (no file logger)

## Optimizing Quality

### Quality Checklist

Before considering output final:

1. **Thematic Coherence**
   - [ ] All content aligns with theme
   - [ ] No off-topic sections
   - [ ] Core questions answered

2. **Technical Depth**
   - [ ] Equations/algorithms included where relevant
   - [ ] Quantitative results cited
   - [ ] Methodological details sufficient

3. **Synthesis Quality**
   - [ ] Cross-paper patterns identified
   - [ ] Contradictions explained
   - [ ] Trade-offs analyzed
   - [ ] Gaps identified

4. **Citation Integrity**
   - [ ] All claims cited
   - [ ] No invalid citations
   - [ ] Citation density >60%

5. **Critical Analysis**
   - [ ] Limitations discussed
   - [ ] Evidence quality assessed
   - [ ] Uncertainty acknowledged

### Improving Quality

**If rubric scores <4.0**:

```bash
# Increase repair iterations
python surgen.py --max-repair 5 --clean

# Adjust LLM settings
# In .env:
LLM_TIMEOUT=600
LLM_TEMPERATURE=0.2
LLM_MAX_TOKENS=16384
```

**If synthesis is weak**:

```bash
# Ensure enough papers
# Minimum: 10 papers
# Recommended: 20-50 papers

# Check cluster count
python surgen.py --clusters auto
```

**If citations are missing**:

```bash
# Inspect the citation map in the DB / state.citation_map (canonical Pxxx IDs)
# Ensure all papers were extracted successfully
# Re-run with --max-repair if needed
```

### Manual Review

Always perform manual review:

1. **Read Abstract and Introduction**
   - Does it match your research goals?
   - Is the scope clear?

2. **Check Core Sections**
   - Are all core questions answered?
   - Is technical depth appropriate?

3. **Verify Citations**
   - Spot-check 5-10 citations
   - Ensure claims match cited papers

4. **Review Gaps Section**
   - Are gaps meaningful?
   - Are they evidence-based?

5. **Polish Writing**
   - Fix any awkward phrasing
   - Ensure consistent terminology
   - Add domain-specific nuance

## Advanced Features

### Custom Prompts

All prompts are in `prompts/` directory:

```bash
# Edit prompts to customize behavior
prompts/writer.system.txt       # Survey writing style
prompts/synthesis.system.txt    # Synthesis approach
prompts/extractor.system.txt    # Fact extraction
# ... etc
```

**After editing prompts**: prompts are read on every run. `--clean` only clears legacy local artifacts, so it will not force re-extraction of cached papers. To re-run reader/extractor/critic, invalidate the corresponding `paper_processing_cache` rows (or use fresh PDFs).

### Semantic PDF Extraction

Enhanced extraction mode (default: enabled):

```bash
# In .env:
USE_SEMANTIC_PDF=true           # Extract structure
INCLUDE_FIGURES_IN_TEXT=true    # Include figure captions
INCLUDE_TABLES_IN_TEXT=true     # Include tables
EXTRACT_PDF_IMAGES=false        # Save images (for vision LLM)
```

**Benefits**:
- 60-80% more information vs plain text
- Preserves figures, tables, equations
- Maintains section structure
- Better context understanding

**Fallback**:
- If semantic parsing fails, auto-falls back to text-only
- No manual intervention needed

### Citations

In-text citations are always canonical Pandoc keys (`[@P001]`, `[@P001; @P003]`).
Bibliography-style switches such as `CITATION_STYLE` are not applied to the
manuscript, because the verifier and repair loop validate citation keys.

### Batch Processing

Process multiple surveys:

```bash
# Survey 1
cp papers-set1/*.pdf papers/
python surgen.py
mv output/survey.md survey1.md

# Survey 2 (use a fresh papers/ set and thread id; DB cache is per PDF)
python surgen.py --thread-id survey2
cp papers-set2/*.pdf papers/
python surgen.py
mv output/survey.md survey2.md
```

### PostgreSQL Persistence (Required)

Enable database persistence:

```bash
# In .env:
SURGEN_DB_DSN=postgresql://user:pass@localhost/soa_db
SURGEN_DB_AUTO_INIT=true

# Initialize schema
python -m scripts.init_database
```

**Benefits**:
- Persistent run history
- Artifact versioning
- Metrics tracking
- Multi-user support

## Troubleshooting

### Common Issues

#### "LLM_API_KEY is not set" / "HTTP 401"

```bash
# Set the key for your provider in .env
LLM_API_KEY=your-key

# Local Ollama/LM Studio without auth:
LLM_API_ALLOW_NO_KEY=true
```

#### "HTTP 404" / model not found

```bash
# Check LLM_API_BASE and LLM_MODEL for your provider.
# OpenRouter model ids usually include the vendor prefix:
LLM_MODEL=openai/gpt-4o-mini
```

#### "Timeout during writer/synthesis"

```bash
# Increase timeout in .env
LLM_TIMEOUT=600

# Or reduce input size
MAX_PDF_CHARS=20000
```

#### "Low citation density"

```bash
# Increase repair iterations
python surgen.py --max-repair 5

# Check recent stage artifacts in PostgreSQL
psql "$SURGEN_DB_DSN" -c "select logical_name, stage_name from artifacts order by created_at desc limit 20;"
```

#### "Papers not clustering well"

```bash
# Try auto-detection
python surgen.py --clusters auto

# Or adjust manually
python surgen.py --clusters 8  # More clusters
python surgen.py --clusters 4  # Fewer clusters
```

#### "PDF extraction truncated"

```bash
# Increase max chars
# In .env:
MAX_PDF_CHARS=50000

# Or enable semantic parsing
USE_SEMANTIC_PDF=true
```

#### "Semantic parsing failed"

```bash
# Pipeline logs to stdout; inspect the run output for parser warnings.

# System auto-falls back to text-only
# To force text-only mode:
USE_SEMANTIC_PDF=false
```

#### "Out of memory"

```bash
# Reduce parallel workers
MAX_WORKERS=5

# Reduce PDF chars
MAX_PDF_CHARS=20000

# Process in batches
# Split papers into smaller sets
```

### Debug Mode

The pipeline logs to stdout/stderr; `DEBUG` is not wired and there is no file logger. Inspect the run output, `.checkpoints/<thread-id>.json`, and the DB artifact volume:

```bash
psql "$SURGEN_DB_DSN" -c "select run_id, count(*) from artifacts group by run_id order by max(created_at) desc limit 5;"
```

### Getting Help

1. **Check stdout/stderr** from the run and `.checkpoints/<thread-id>.json`
2. **Review quality reports**: PostgreSQL `artifacts` and `metrics` tables
3. **Verify configuration**: `.env`
4. **Check documentation**: `docs/`
5. **Open issue**: GitHub Issues

## Best Practices

### For Best Results

1. **Start Small**: Test with 10-20 papers first
2. **Define Theme Clearly**: Specific scope = better output
3. **Curate Papers**: Quality over quantity
4. **Review Incrementally**: Check rubric scores after each run
5. **Iterate**: Use `--max-repair` to improve quality
6. **Manual Polish**: Always review and refine output

### Workflow Tips

1. **Theme First**: Define theme before collecting papers
2. **Pilot Run**: Test with subset of papers
3. **Adjust Settings**: Tune based on pilot results
4. **Full Run**: Process all papers
5. **Quality Check**: Review rubric and hallucination reports
6. **Manual Review**: Read and polish output
7. **Iterate**: Re-run with adjustments if needed

### Time Management

- **Quick draft** (1 hour): 10 papers, default settings
- **Quality survey** (2-4 hours): 30-50 papers, `--max-repair 5`
- **Comprehensive survey** (4-8 hours): 100+ papers, tuned settings

## Next Steps

- **[Configuration Guide](CONFIGURATION.md)**: Detailed settings reference
- **[Implementation Summary](IMPLEMENTATION_SUMMARY.md)**: Technical architecture
- **[LangGraph Guide](LANGGRAPH_GUIDE.md)**: Pipeline internals
- **[Quick Reference](QUICKREF.md)**: Copy-paste commands
- **[Schemas](SCHEMAS.md)**: State and database schema

---

**Ready to generate your survey?**

```bash
python surgen.py
```
