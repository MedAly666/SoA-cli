# SurGen: Automated Survey Generator

**SurGen** is a production-grade, multi-agent system that automatically generates publication-quality surveys from research papers. Built on LangGraph, it orchestrates an 18-node pipeline through a fault-tolerant graph to produce academically rigorous surveys ready for submission to top-tier venues.

## 🎯 What Does It Do?

**Input**: A folder of PDF research papers + your research theme  
**Output**: A publication-ready survey in Markdown format

The system:
- ✅ Extracts structured facts from papers (methods, results, limitations)
- ✅ **Dual-Evidence Synthesis**: Separates direct findings from literature review claims
- ✅ Performs cross-paper synthesis (identifies patterns, contradictions, gaps)
- ✅ Generates publication-grade prose with proper citations and attribution
- ✅ Self-validates and repairs hallucinations automatically
- ✅ Produces surveys that meet standards of Nature Reviews, ACM Computing Surveys, IEEE TPAMI

## 🚀 Quick Start

### Prerequisites

1. **Python 3.10+**
2. **LLM API access** - one of:
   - Any OpenAI-compatible API (OpenAI, OpenRouter, NVIDIA NIM, Groq, DeepSeek, Together, Mistral, Ollama, LM Studio, vLLM, ...)
   - Anthropic Messages API
   - Google Gemini API

   SurGen talks to these over HTTP. No CLI binaries are required.

### Installation

```bash
# Clone repository
git clone <repository-url>
cd SurGen

# Recommended: isolated virtualenv (reuses any torch already installed)
./setup.sh
source activate.sh

# ...or install into the current interpreter
pip install -r requirements.txt

# Configure environment
cp .env.example .env
# Edit .env and set LLM_API_STYLE, LLM_API_BASE, LLM_API_KEY, LLM_MODEL
```

> Slow PyPI? `pip install -i https://mirrors.aliyun.com/pypi/simple/ -r requirements.txt`
> is usually much faster. The vector stack (`faiss-cpu`, `sentence-transformers`) is
> optional: without it the pipeline starts fine and falls back to heuristic clustering.

### Choosing a free provider

| Provider | Base URL | Notes |
|----------|----------|-------|
| OpenRouter free | `https://openrouter.ai/api/v1` | Model ids end with `:free`; strict daily request cap, fine for smoke tests. Prefer non-reasoning models (`particle-ai/particle-1:free`) for the writer stage |
| Ollama (local) | `http://localhost:11434/v1` | Free and offline; `LLM_API_ALLOW_NO_KEY=true` |
| Groq | `https://api.groq.com/openai/v1` | Free tier, high rate limits |
| Google AI Studio | `https://generativelanguage.googleapis.com/v1beta` | Use `LLM_API_STYLE=gemini`, free tier |

### Basic Usage

```bash
# 1. Add your PDF papers to the papers/ directory
mkdir -p papers
cp /path/to/your/papers/*.pdf papers/

# 2. Run the pipeline
python surgen.py

# 3. Find your survey
# Output: output/survey.md
```

That's it! The system will:
1. Build a thematic contract from your papers
2. Extract facts from all PDFs in parallel
3. Cluster papers by similarity
4. Synthesize cross-paper insights
5. Write a publication-grade survey
6. Verify and repair any hallucinations
7. Output the final markdown document

## 📋 Logging & debugging

SurGen logs through the standard `logging` module with run/node context, automatic secret redaction and a machine-readable summary.

```bash
# Console: timestamp, level, node, message
00:12:03.115 INFO  [reader] node.start node=reader
00:12:41.902 INFO  [reader] llm.response model=particle-ai/particle-1:free http_attempt=1 http_max_attempts=3 seconds=6.2 response_chars=2139
00:12:41.903 INFO  [reader] paper.processed stage=reader paper_id=1710.08005v5 mode=semantic sections=8 figures=3 tables=2

# Full-detail file log (always DEBUG level)
logs/surgen-<thread-id>.log

# Machine-readable event stream
SURGEN_LOG_JSON=true python surgen.py
logs/surgen-<thread-id>.jsonl

# Capture every LLM prompt and response for inspection
SURGEN_LOG_PROMPTS=true python surgen.py
logs/prompts/

# Machine-readable run result (timings, errors by node, LLM stats)
logs/run_summary.json
```

Every message is a structured `event key=value ...` pair, so it can be grepped or parsed:

```bash
# All LLM failures with the model and reason
grep "llm.failed\|llm.exhausted\|llm.call.failed" logs/surgen-default.log

# Which node was slowest
jq -r 'select(.message | startswith("node.complete")) | "\(.node)\t\(.message)"' logs/surgen-default.jsonl

# Oversized prompts (the usual cause of provider timeouts)
grep "llm.call.large_payload\|paper.payload_oversized" logs/surgen-default.log

# Papers served from the PostgreSQL cache
grep "paper.cache_hit" logs/surgen-default.log

# Model output that had to be repaired before it could be parsed
grep "llm.json_repaired" logs/surgen-default.log

# Third-party output captured during the embedding model load
grep "embedding.model_load" logs/surgen-default.log
```

Two retry layers are named distinctly: `http_attempt` (transport retries inside the API client) and `outer_attempt` (parse-level retries around each prompt call).

At startup SurGen probes the provider with a minimal request. A dead endpoint, wrong model id or exhausted quota is reported in seconds instead of after hours of retries.

Output from third-party libraries (model download progress bars, Hugging Face Hub notices, PyTorch CUDA warnings) is captured and re-emitted as structured records, so the log stays readable and every line is attributable to a node.

| Variable | Default | Purpose |
|----------|---------|---------|
| `SURGEN_LOG_LEVEL` | `INFO` | Console level (`DEBUG`/`INFO`/`WARNING`/`ERROR`) |
| `SURGEN_LOG_DIR` | `logs` | Log directory |
| `SURGEN_LOG_FILE` | `logs/surgen-<thread-id>.log` | Explicit log file path |
| `SURGEN_LOG_JSON` | `false` | Also write a `.jsonl` log |
| `SURGEN_LOG_PROMPTS` | `false` | Capture LLM prompts/responses to `logs/prompts/` |
| `SURGEN_LOG_CONSOLE` | `true` | Toggle console output |

See `docs/CONFIGURATION.md` for the full reference and event catalogue.

## 📖 How to Use This Efficiently

### 1. Define Your Research Theme

**Option A: Interactive (Recommended for First-Time Users)**
```bash
# Just run the pipeline - it will prompt you
python surgen.py
# Enter: "Analyze deep learning methods for image generation quality assessment"
```

**Option B: Manual Control**
```bash
# Create theme input
python src/theme_builder.py template
# Edit theme_input.json with your research scope
python src/theme_builder.py build
# Review thematic_contract.json
python surgen.py
```

**What is a Thematic Contract?**
- Defines your research scope (what's in, what's out)
- Lists core questions your survey will answer
- Guides all agents to focus on relevant content
- Prevents scope drift and off-topic content

### 2. Prepare Your Papers

**Manual Collection**
```bash
# Simply drop PDFs into papers/
cp ~/Downloads/*.pdf papers/
python surgen.py
```

**Automatic Paper Search (PRISMA Methodology)**
```bash
# Search for papers automatically
python surgen.py --search-papers
# Optional: deterministic first pass (year floor, required/excluded terms)
python scripts/screen_papers.py --min-year 2022 --require "survey" --dry-run
# Review candidates in paper_candidates.json
# Edit 'status' field: 'approved' or 'rejected'
python surgen.py --download-papers
# Run pipeline
python surgen.py
```

`--download-papers` only downloads records a human marked `approved`. Passing
`--approve-all` also accepts records still marked `pending`/`candidate` and logs
a warning for each batch it auto-approves.

### 3. Configure for Your Needs

Edit `.env` to customize:

```bash
# LLM Configuration
LLM_API_STYLE=openai       # openai | anthropic | gemini
LLM_API_BASE=https://openrouter.ai/api/v1
LLM_API_KEY=your-key
LLM_MODEL=openai/gpt-4o-mini
LLM_TIMEOUT=300            # Increase for large surveys

# Pipeline Settings
MAX_WORKERS=10             # Parallel processing (adjust for your CPU)
MAX_PDF_CHARS=30000        # ~15-20 pages per paper
CLUSTER_COUNT=6            # Number of paper clusters (or 'auto')

# PDF Extraction
USE_SEMANTIC_PDF=true      # Extract figures/tables (recommended)
INCLUDE_FIGURES_IN_TEXT=true
INCLUDE_TABLES_IN_TEXT=true

# Citations are canonical Pandoc keys ([@P001]); no style switch is needed.
```

### 4. Advanced Usage

**Resume from Checkpoint**
```bash
# If pipeline crashes, resume where it left off
python surgen.py --resume
```

**Clean Start**
```bash
# Clear all cached artifacts
python surgen.py --clean
```

**Custom Repair Iterations**
```bash
# Allow more repair attempts for better quality
python surgen.py --max-repair 5
```

**Auto-detect Cluster Count**
```bash
# Let the system determine optimal clusters
python surgen.py --clusters auto
```

### 5. Understanding Output

**Primary Output**
- `output/survey.md` - Your final survey (Markdown). This is the only file the pipeline produces.

**Diagnostics** (not part of the result)
- `logs/run_summary.json` - timings, error counts and LLM statistics for the run
- `logs/debug/` - raw model output when a JSON parse exhausts its retries
- `thematic_contract.json` - Research scope definition
- PostgreSQL `artifacts` table - stage outputs (`reader`, `extractor`, `critic`, `cluster`, `synthesis`, etc.)
- PostgreSQL `metrics` table - verification and timing metrics
- `.checkpoints/<thread-id>.json` - crash-safe pipeline state (not written to `logs/`; the pipeline logs to stdout)

## 🏗️ How the System Works Internally

### Architecture Overview

SurGen uses **LangGraph** to orchestrate an 18-node pipeline where each node is a specialized agent:

```
┌─────────────────────────────────────────────────────────────┐
│                    LANGGRAPH PIPELINE                        │
│                                                              │
│  theme_builder → reader_map → extractor_map → critic_map    │
│       ↓              ↓             ↓              ↓          │
│  vectorize → build_graph → cluster → interpret_clusters     │
│       ↓              ↓             ↓              ↓          │
│  synthesis → table_generator → writer → reflector           │
│       ↓              ↓             ↓              ↓          │
│  rubric_evaluator → reviewer → verifier → repair (loop)     │
│       ↓              ↓             ↓              ↓          │
│  final_output → figures_generator → END                     │
└─────────────────────────────────────────────────────────────┘
```

### Pipeline Stages Explained

#### Stage 1: Theme Building
**Node**: `theme_builder`  
**Purpose**: Create immutable thematic contract  
**Input**: `theme_input.json` or interactive prompt  
**Output**: `thematic_contract.json`

Defines:
- Global research theme
- Core questions to answer
- In-scope topics (what to include)
- Out-of-scope topics (what to exclude)
- Preferred methods and evaluation criteria

#### Stage 2: Paper Reading (Parallel)
**Node**: `reader_map`  
**Purpose**: Parse PDFs into structured text  
**Parallelism**: Up to `MAX_WORKERS` papers simultaneously  
**Output**: Structured JSON per paper

Features:
- **Semantic PDF parsing**: Extracts sections, figures, tables with context
- **Smart truncation**: Prioritizes Abstract, Intro, Methods, Results over References
- **Fallback**: Plain text extraction if semantic parsing fails

#### Stage 3: Fact Extraction (Parallel)
**Node**: `extractor_map`  
**Purpose**: Extract structured facts from papers  
**Parallelism**: Up to `MAX_WORKERS` papers simultaneously  
**Output**: Structured facts per paper

Extracts:
- Research context (problem, questions, scope)
- Methodology (algorithms, architectures, complexity)
- Data & evaluation (datasets, baselines, metrics)
- Results (quantitative findings, ablations, error analysis)
- Assumptions and limitations

#### Stage 4: Methodological Critique (Parallel)
**Node**: `critic_map`  
**Purpose**: Assess methodological quality  
**Parallelism**: Up to `MAX_WORKERS` papers simultaneously  
**Output**: Quality assessment per paper

Evaluates:
- Problem-method fit
- Experimental rigor
- Baseline fairness
- Statistical validity
- Reproducibility
- Thematic relevance

#### Stage 5: Vectorization
**Node**: `vectorize`  
**Purpose**: Create embeddings for clustering  
**Technology**: sentence-transformers (in-memory vectors)  
**Output**: Embedding payload in state + PostgreSQL artifact

#### Stage 6: Citation Graph Building
**Node**: `build_graph`  
**Purpose**: Build citation network  
**Output**: Directed graph of paper relationships

Captures:
- Citation links between papers
- Thematic similarity edges
- Hierarchical structure

#### Stage 7: Clustering
**Node**: `cluster`  
**Purpose**: Group papers by similarity  
**Method**: K-means or auto-detection (silhouette analysis)  
**Output**: Paper clusters

#### Stage 8: Cluster Interpretation
**Node**: `interpret_clusters`  
**Purpose**: LLM interprets cluster meaning  
**Output**: Named clusters with themes

Identifies:
- Cluster names (e.g., "Attention-Based Sequence Models")
- Methodological cohesion
- Within-cluster variations
- Shared assumptions and limitations

#### Stage 9: Cross-Paper Synthesis
**Node**: `synthesis`  
**Purpose**: Synthesize insights across papers  
**Output**: Cross-paper patterns

Generates:
- Convergences (what papers agree on)
- Contradictions (conflicting findings + explanations)
- Methodological trade-offs
- Temporal evolution
- Research gaps

#### Stage 10: Survey Writing
**Node**: `writer`  
**Purpose**: Generate publication-grade prose  
**Output**: Markdown document

Features:
- Cross-paper synthesis (not paper-by-paper summaries)
- Proper citation formatting (Pandoc-compatible)
- Technical depth (equations, algorithms, tables)
- Structured sections (Abstract, Intro, Methods, Analysis, Gaps, Conclusion)

#### Stage 11: Hierarchical Reflection
**Node**: `reflector`  
**Purpose**: Multi-level quality check  
**Levels**: L1 (structure), L2 (sections), L3 (paragraphs)  
**Output**: Feedback for rewriting

Checks:
- Heading count and depth
- Citation density
- Section completeness
- Logical flow

**Loop**: If reflector fails, returns to writer (max 2 rewrites)

#### Stage 12: Rubric Evaluation
**Node**: `rubric_evaluator`  
**Purpose**: Multi-dimensional quality scoring  
**Output**: Scores + failing dimensions

Dimensions:
- Thematic coherence
- Technical depth
- Synthesis quality
- Evidence & citation integrity
- Critical analysis rigor
- Writing quality
- Structural completeness
- Publication readiness

#### Stage 13: Verification
**Node**: `verifier`  
**Purpose**: Detect hallucinations  
**Output**: Violation list

Checks:
- Invalid citation IDs
- Uncited claims
- Citation-claim mismatches
- Overgeneralizations

#### Stage 14: Repair (Loop)
**Node**: `repair`  
**Purpose**: Fix hallucinations  
**Loop**: Repair → Verifier (max `--max-repair` iterations)  
**Output**: Corrected document

#### Stage 15: Final Output
**Node**: `final_output`  
**Purpose**: Finalize and persist  
**Output**: Timing summary, metadata

#### Stage 16: Figures Generation
**Node**: `figures_generator`  
**Purpose**: Generate Mermaid diagrams and embed them in final markdown  
**Status**: Active in markdown mode

### State Management

**LangGraph State** (`SOAState`):
- **Immutable inputs**: `thematic_contract`, `paper_paths`, `max_repair_iterations`
- **Aggregating collections**: `reader_outputs`, `extracted_facts`, `critic_assessments` (merge across parallel ops)
- **Single-value fields**: `embeddings`, `clusters`, `synthesis`, `soa_draft` (last write wins)
- **Quality signals**: `rubric_scores`, `reflector_feedback`, `verification_results`
- **Timing**: `stage_durations`, `total_wall_clock_seconds`

**Persistence**:
- **In-memory**: LangGraph state (checkpointed with MemorySaver)
- **Disk**: Final markdown only (`output/survey.md`)
- **PostgreSQL** (required): Run metadata, stage artifacts, and metrics

### Fault Tolerance

**Parallel Processing**:
- ThreadPoolExecutor for reader/extractor/critic stages
- Errors isolated per paper (don't crash entire pipeline)
- Partial results preserved

**Retry Logic**:
- LLM calls: 3 retries with exponential backoff
- JSON parsing errors: Retry with stronger instructions
- Markdown validation: Retry with completion instructions

**Checkpointing**:
- LangGraph MemorySaver enables `--resume`
- Artifacts cached on disk (skip reprocessing)

**Error Handling**:
- Errors collected in `state["errors"]`
- Pipeline continues despite individual failures
- Final report shows all errors

## 🔧 Configuration Reference

### Environment Variables

| Variable | Default | Description |
|----------|---------|-------------|
| `LLM_API_STYLE` | `openai` | Wire format: `openai`, `anthropic`, `gemini` |
| `LLM_API_BASE` | provider default | API base URL, e.g. `https://openrouter.ai/api/v1` |
| `LLM_API_KEY` | (empty) | API key; local servers can use `LLM_API_ALLOW_NO_KEY=true` |
| `LLM_MODEL` | (empty) | Model id understood by your provider |
| `LLM_TEMPERATURE` | `0.3` | Sampling temperature; set `none` to omit |
| `LLM_MAX_TOKENS` | `8192` | Max output tokens per call |
| `LLM_TIMEOUT` | `120` | Timeout in seconds (increase for large tasks) |
| `REVIEWER_LLM_*` | (inherits) | Optional separate API/model for peer review |
| `CITATION_STYLE` | deprecated | Ignored for in-text citations; canonical Pandoc keys (`[@P001]`) are always used |
| `MAX_WORKERS` | `10` | Parallel processing threads |
| `MAX_PDF_CHARS` | `30000` | Max chars per PDF (~15-20 pages) |
| `CLUSTER_COUNT` | `auto` | Number of clusters or 'auto' |
| `USE_SEMANTIC_PDF` | `true` | Extract figures/tables/structure |
| `EXTRACT_PDF_IMAGES` | `false` | Save figure images |
| `INCLUDE_FIGURES_IN_TEXT` | `true` | Include figure captions in LLM input |
| `INCLUDE_TABLES_IN_TEXT` | `true` | Include tables in LLM input |

### Migrating from CLI mode

Older versions shelled out to `qwen`, `claude`, `gemini`, etc. That transport is gone. Remove `LLM_PROVIDER` / `REVIEWER_LLM_PROVIDER` and set `LLM_API_STYLE`, `LLM_API_BASE`, `LLM_API_KEY`, and `LLM_MODEL` instead.

### Command-Line Options

```bash
python surgen.py [OPTIONS]

Options:
  --papers DIR          Papers directory (default: papers)
  --max-repair N        Max repair iterations (default: 3)
  --thread-id ID        Thread ID for checkpointing (default: default)
  --resume              Resume from checkpoint
  --clean               Clear all artifacts before running
  --clusters N|auto     Number of clusters or 'auto' (default: auto)
  --format FORMAT       Output format: markdown (default: markdown)
```

## 📊 Quality Assurance

### Multi-Layer Validation

1. **Reflector** (L1-L3): Structural and content quality
2. **Rubric Evaluator**: 8-dimensional scoring
3. **Verifier**: Hallucination detection
4. **Repair Loop**: Automatic correction (up to `--max-repair` iterations)

### Quality Metrics

The system tracks:
- Citation density (target: 60%+ of paragraphs cited)
- Heading count (target: 6+ major sections)
- Invalid citation rate (target: 0%)
- Synthesis paper coverage (target: 50%+ papers referenced)
- Rubric scores (target: 3.5+ on all dimensions)

### Output Quality

Generated surveys meet standards of:
- Nature Reviews
- ACM Computing Surveys
- IEEE TPAMI
- Annual Reviews
- JMLR

## 🐛 Troubleshooting

### Common Issues

**"LLM_API_KEY is not set" / "HTTP 401"**
```bash
# Set the key for your provider in .env
LLM_API_KEY=your-key

# Local Ollama/LM Studio without auth:
LLM_API_ALLOW_NO_KEY=true
```

**"HTTP 404" / model not found**
```bash
# Check the model id and base URL for your provider.
# OpenRouter examples use the vendor prefix:
LLM_MODEL=openai/gpt-4o-mini
```

**"Timeout during writer/synthesis"**
```bash
# Increase timeout in .env
LLM_TIMEOUT=600
```

**"Low citation density"**
```bash
# Increase repair iterations
python surgen.py --max-repair 5
```

**"Papers not clustering well"**
```bash
# Try auto-detection
python surgen.py --clusters auto
# Or adjust manually
python surgen.py --clusters 8
```

**"PDF extraction truncated"**
```bash
# Increase max chars in .env
MAX_PDF_CHARS=50000
```

**"Semantic parsing failed"**
```bash
# System auto-falls back to text-only
# To force text-only mode:
USE_SEMANTIC_PDF=false
```

### Debug Mode

The pipeline logs to stdout/stderr; there is no file logger and `DEBUG` is not wired. For debugging, inspect the run summary, the PostgreSQL `artifacts`/`metrics` rows, and `.checkpoints/<thread-id>.json`.

## 📚 Documentation

- **[User Guide](docs/USAGE.md)**: Detailed usage instructions
- **[Quick Reference](docs/QUICKREF.md)**: Copy-paste commands
- **[Configuration Guide](docs/CONFIGURATION.md)**: All settings explained
- **[Implementation Summary](docs/IMPLEMENTATION_SUMMARY.md)**: What is active vs legacy
- **[LangGraph Guide](docs/LANGGRAPH_GUIDE.md)**: Pipeline orchestration details
- **[Quality and Grounding](docs/QUALITY_AND_GROUNDING_PIPELINE.md)**: Writer, reflector, rubric, verifier, repair
- **[Schemas](docs/SCHEMAS.md)**: LangGraph state and PostgreSQL schema
- **[Database Integration](docs/DATABASE_INTEGRATION.md)**: Tables, queries, and persistence behavior
- **[Paper Fetcher Guide](docs/PAPER_FETCHER_GUIDE.md)**: Automatic paper search
- **[Roadmap](docs/ROADMAP.md)**: Shipped quality gates and deferred work

## 🤝 Contributing

Contributions welcome! Areas for improvement:
- Additional LLM API adapters
- Enhanced figure generation
- Multi-language support
- Web interface
- Batch processing

## 📄 License

[Add your license here]

## 🙏 Acknowledgments

Built with:
- **LangGraph**: Pipeline orchestration
- **PostgreSQL**: DB-first artifact and metrics persistence
- **PyMuPDF**: PDF parsing
- **sentence-transformers**: Embeddings
- **scikit-learn**: Clustering

## 📞 Support

- Issues: [GitHub Issues](your-repo-url/issues)
- Documentation: [docs/](docs/)
- Examples: [examples/](examples/)

---

**Ready to generate your first survey?**

```bash
python surgen.py
```

The system will guide you through the process interactively!
