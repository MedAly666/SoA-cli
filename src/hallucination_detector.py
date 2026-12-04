"""
Multi-layer hallucination detection system.
Built according to hallucination.md specifications.

Detects:
1. Ungrounded claims (no supporting evidence)
2. Bad citations (cited papers don't support claim)
3. New concepts (out-of-vocabulary methods/assumptions)
4. Cross-agent contradictions
"""

import re
import json
import numpy as np
from pathlib import Path

from src.logging_config import get_logger
from src.logging_config import kv

log = get_logger(__name__)


MIN_CHECKED_CLAIMS = 5


def resolve_tex_path() -> Path:
    """Resolve SoA LaTeX path with fallback and explicit failure."""
    tex_path = Path("output/soa/survey_final.tex")
    if not tex_path.exists():
        tex_path = Path("output/soa/survey.tex")
    if not tex_path.exists():
        tex_path = Path("artifacts/soa/survey_final.tex")
    if not tex_path.exists():
        tex_path = Path("artifacts/soa/survey.tex")
    if not tex_path.exists():
        # Last-resort fallback when writer output is markdown and conversion failed.
        md_path = Path("output/survey.md")
        if md_path.exists():
            return md_path
        raise FileNotFoundError(
            "No LaTeX output found at output/ or artifacts/soa/. "
            "The writer node may have failed. Check state['errors']."
        )
    return tex_path


def count_cited_claims(tex_content: str) -> tuple[int, list[str]]:
    """Count checkable claims containing markdown or LaTeX-style citations."""
    sentences = re.split(r'(?<=[.!?])\s+', tex_content)
    cited_sentences = [
        s for s in sentences
        if (r'\cite{' in s) or bool(re.search(r'\[@[^\]]+\]', s)) or bool(re.search(r'(?<!\w)@[A-Za-z0-9_:\-.]+', s))
    ]
    return len(cited_sentences), cited_sentences


def split_into_claims(latex_text):
    """Split LaTeX text into atomic claims (sentences)."""
    # Remove LaTeX commands for cleaner processing
    text = re.sub(r'\\cite\{[^}]+\}', '', latex_text)
    text = re.sub(r'\\[a-z]+\{[^}]*\}', '', text)
    text = re.sub(r'\\[a-z]+', '', text)
    
    # Split into sentences
    sentences = re.split(r'(?<=[.!?])\s+', text)
    
    # Filter out very short sentences
    return [s.strip() for s in sentences if len(s.strip()) > 20]


def extract_citations(sentence):
    """Extract citation IDs from markdown/LaTeX citation syntax."""
    citations = set()

    # [@id; @id2]
    for bracket in re.findall(r'\[([^\]]+)\]', sentence):
        for cid in re.findall(r'@([A-Za-z0-9_:\-.]+)', bracket):
            citations.add(cid)

    # Bare @id
    for cid in re.findall(r'(?<!\w)@([A-Za-z0-9_:\-.]+)', sentence):
        citations.add(cid)

    # \cite{a,b}
    for chunk in re.findall(r'\\cite[a-zA-Z]*\{([^}]+)\}', sentence):
        for cid in chunk.split(','):
            clean = cid.strip()
            if clean:
                citations.add(clean)

    return sorted(citations)


def _norm_id(value: str) -> str:
    return re.sub(r'[^A-Za-z0-9]+', '', value).lower()


# ========== DETECTOR 1: Claim-Evidence Grounding ==========

def retrieve_support(claim, index, meta, embedder, top_k=5, threshold=0.45):
    """
    Retrieve supporting papers for a claim using vector similarity.
    
    Args:
        claim: The claim to verify
        index: FAISS index
        meta: Paper metadata
        embedder: SentenceTransformer model
        top_k: Number of similar papers to retrieve
        threshold: Minimum similarity score
        
    Returns:
        List of supporting paper IDs
    """
    vec = embedder.encode([claim], normalize_embeddings=True).astype('float32')
    scores, ids = index.search(vec, top_k)
    
    return [
        meta[i]["paper_id"]
        for i, s in zip(ids[0], scores[0])
        if s > threshold
    ]


def detect_ungrounded_claims(claims, index, meta, embedder):
    """
    Detector 1: Find claims with no supporting evidence in the corpus.
    """
    violations = []
    
    log.info(kv("hallucination.detector_start", detector=1, claims=len(claims)))
    
    for c in claims:
        support = retrieve_support(c, index, meta, embedder)
        if len(support) == 0:
            violations.append({
                "claim": c,
                "issue": "no supporting papers",
                "detector": "claim_evidence_grounding"
            })
    
    log.info(kv("hallucination.ungrounded_claims", count=len(violations)))
    return violations


# ========== DETECTOR 2: Citation Verification ==========

def verify_citations(sentence, cited_papers, extracted_db):
    """
    Check if cited papers actually support the claim.
    """
    supported = False
    
    normalized_lookup = {_norm_id(k): k for k in extracted_db.keys()}

    for pid in cited_papers:
        resolved_pid = pid if pid in extracted_db else normalized_lookup.get(_norm_id(pid))
        if not resolved_pid:
            continue

        paper = extracted_db[resolved_pid]
        
        # Check if key terms from the sentence appear in paper's contributions/assumptions/limitations
        sentence_lower = sentence.lower()
        
        # Build searchable content from paper
        searchable = []
        searchable.extend(paper.get("claimed_contributions", []))
        searchable.extend(paper.get("assumptions", []))
        searchable.extend(paper.get("limitations_explicit", []))
        searchable.append(paper.get("research_problem", ""))
        searchable.append(paper.get("prediction_component", {}).get("method", ""))
        searchable.append(paper.get("optimization_component", {}).get("method", ""))
        
        # Check for keyword overlap
        for item in searchable:
            if item and len(str(item)) > 3:
                keywords = [w.lower() for w in str(item).split() if len(w) > 3]
                if any(kw in sentence_lower for kw in keywords[:5]):  # Check first 5 keywords
                    supported = True
                    break
        
        if supported:
            break
    
    return supported


def detect_bad_citations(claims, extracted_db):
    """
    Detector 2: Find claims where citations don't support the statement.
    """
    violations = []
    
    log.info(kv("hallucination.detector_start", detector=2))
    
    for c in claims:
        cited = extract_citations(c)
        if cited and not verify_citations(c, cited, extracted_db):
            violations.append({
                "claim": c,
                "issue": "citation does not support claim",
                "citations": cited,
                "detector": "citation_verification"
            })
    
    log.info(kv("hallucination.bad_citations", count=len(violations)))
    return violations


# ========== DETECTOR 3: Fact Coverage Consistency ==========

def build_fact_vocabulary(extracted_papers):
    """
    Build allowed vocabulary from extracted papers.
    The SoA cannot introduce methods/assumptions not in the corpus.
    """
    vocab = set()
    
    for p in extracted_papers:
        # Add assumptions (handle strings and dicts)
        for a in p.get("assumptions", []):
            if isinstance(a, str):
                vocab.add(a.lower())
            elif isinstance(a, dict):
                # Extract text from dict values
                for v in a.values():
                    if isinstance(v, str):
                        vocab.add(v.lower())
        
        # Add metrics (handle strings and dicts)
        for m in p.get("evaluation_metrics", []):
            if isinstance(m, str):
                vocab.add(m.lower())
            elif isinstance(m, dict):
                # Extract text from dict values
                for v in m.values():
                    if isinstance(v, str):
                        vocab.add(v.lower())
        
        # Add methods
        pred = p.get("prediction_component", {})
        if pred and pred.get("method"):
            vocab.add(str(pred["method"]).lower())
        
        opt = p.get("optimization_component", {})
        if opt and opt.get("method"):
            vocab.add(str(opt["method"]).lower())
        
        # Add learning paradigm
        lp = p.get("learning_paradigm", "")
        if lp:
            vocab.add(lp.lower())
        
        # Add data types
        data = p.get("data", {})
        if data.get("type"):
            vocab.add(data["type"].lower())
    
    return vocab


def detect_new_concepts(soa_text, vocab):
    """
    Detector 3: Find technical terms in SoA that don't exist in corpus.
    """
    # Extract potential technical terms (5+ char words)
    tokens = set(re.findall(r'\b[a-zA-Z\-]{5,}\b', soa_text.lower()))
    
    # Remove common academic words
    common_words = {
        'paper', 'study', 'research', 'method', 'approach', 'model', 'system',
        'problem', 'solution', 'results', 'section', 'figure', 'table',
        'shows', 'demonstrated', 'proposed', 'using', 'based', 'literature',
        'state', 'however', 'therefore', 'furthermore', 'several', 'various'
    }
    tokens = tokens - common_words
    
    # Find out-of-vocabulary concepts
    new_concepts = [t for t in tokens if t not in vocab and len(t) > 6]
    
    return new_concepts


# ========== DETECTOR 4: Cross-Agent Contradiction Check ==========

def detect_contradictions(claim, extracted_db, critic_db):
    """
    Detector 4: Check if claim contradicts critic assessments.
    This is a simplified version - full implementation would use LLM verifier.
    """
    # Look for common contradiction patterns
    contradictions = []
    
    claim_lower = claim.lower()
    
    # Extract cited papers from claim
    cited = extract_citations(claim)
    
    for pid in cited:
        if pid not in critic_db:
            continue
        
        critic = critic_db[pid]
        
        # Check for contradictory statements
        if "real-time" in claim_lower or "real time" in claim_lower:
            if not critic.get("real_time_applicability", True):
                contradictions.append({
                    "claim": claim,
                    "issue": "contradiction with critic assessment",
                    "detail": f"{pid} marked as not real-time applicable",
                    "detector": "contradiction_check"
                })
        
        if "scalable" in claim_lower or "scalability" in claim_lower:
            if not critic.get("scalability_addressed", True):
                contradictions.append({
                    "claim": claim,
                    "issue": "contradiction with critic assessment",
                    "detail": f"{pid} scalability not addressed",
                    "detector": "contradiction_check"
                })
    
    return contradictions


# ========== UNIFIED HALLUCINATION CHECK ==========

def run_hallucination_checks(soa_text, extracted_db, critic_db=None):
    """
    Run all hallucination detectors on the survey text.
    
    Args:
        soa_text: The generated SoA LaTeX text
        extracted_db: Dictionary of extracted paper data (paper_id -> data)
        critic_db: Dictionary of critic assessments (paper_id -> critique)
        
    Returns:
        Dictionary with violation report
    """
    log.info(kv("hallucination.detection_start"))
    
    # Load vector database for claim grounding
    try:
        import faiss
        from .vectorize import get_embedder
        
        index = faiss.read_index("artifacts/vector_db/index.faiss")
        # Load JSON metadata
        with open("artifacts/vector_db/meta.json", "r", encoding='utf-8') as f:
            meta = json.load(f)
        embedder = get_embedder()
    except Exception as e:
        log.warning(
            kv(
                "hallucination.vector_db_unavailable",
                error_type=type(e).__name__,
                error=str(e),
            )
        )
        index, meta, embedder = None, None, None
    
    # Split text into claims
    claims = split_into_claims(soa_text)
    log.info(kv("hallucination.claims_extracted", count=len(claims)))

    cited_claim_count, cited_sentences = count_cited_claims(soa_text)
    log.info(kv("hallucination.cited_candidates", count=cited_claim_count))
    
    all_violations = []
    
    # Detector 1: Ungrounded claims
    if index and meta and embedder:
        violations_1 = detect_ungrounded_claims(claims, index, meta, embedder)
        all_violations.extend(violations_1)
    else:
        log.warning(kv("hallucination.detector_skipped", detector=1, reason="vector_db_unavailable"))
    
    # Detector 2: Bad citations
    violations_2 = detect_bad_citations(claims, extracted_db)
    all_violations.extend(violations_2)
    
    # Detector 3: New concepts
    log.info(kv("hallucination.detector_start", detector=3))
    vocab = build_fact_vocabulary(list(extracted_db.values()))
    new_concepts = detect_new_concepts(soa_text, vocab)
    if new_concepts:
        log.info(
            kv(
                "hallucination.new_concepts",
                count=len(new_concepts),
                sample=new_concepts[:10],
            )
        )
        all_violations.append({
            "issue": "new concepts not in corpus",
            "concepts": new_concepts,
            "detector": "fact_coverage"
        })
    else:
        log.info(kv("hallucination.new_concepts", count=0))
    
    # Detector 4: Contradictions (if critic data available)
    if critic_db:
        log.info(kv("hallucination.detector_start", detector=4))
        contradiction_count = 0
        for claim in claims:
            contras = detect_contradictions(claim, extracted_db, critic_db)
            all_violations.extend(contras)
            contradiction_count += len(contras)
        log.info(kv("hallucination.contradictions", count=contradiction_count))
    
    # Generate report
    report = {
        "severity": "high" if len(all_violations) > 5 else "medium" if len(all_violations) > 0 else "low",
        "total_claims": len(claims),
        "total_claims_checked": cited_claim_count,
        "min_checked_claims_required": MIN_CHECKED_CLAIMS,
        "checked_claims_threshold_met": cited_claim_count >= MIN_CHECKED_CLAIMS,
        "violations": {
            "ungrounded": len([v for v in all_violations if v.get("detector") == "claim_evidence_grounding"]),
            "bad_citations": len([v for v in all_violations if v.get("detector") == "citation_verification"]),
            "new_concepts": len([v for v in all_violations if v.get("detector") == "fact_coverage"]),
            "contradictions": len([v for v in all_violations if v.get("detector") == "contradiction_check"])
        },
        "total_violations": len(all_violations),
        "hallucination_rate": (len(all_violations) / cited_claim_count) if cited_claim_count >= MIN_CHECKED_CLAIMS else None,
        "repair_triggered": (len(all_violations) > 0) and (cited_claim_count >= MIN_CHECKED_CLAIMS),
        "low_confidence": cited_claim_count < MIN_CHECKED_CLAIMS,
        "details": all_violations
    }
    
    log.info(kv("hallucination.results", **{
        "severity": report["severity"].upper(),
        "total_claims": report["total_claims"],
        "total_violations": report["total_violations"],
        "ungrounded": report["violations"]["ungrounded"],
        "bad_citations": report["violations"]["bad_citations"],
        "new_concepts": report["violations"]["new_concepts"],
        "contradictions": report["violations"]["contradictions"],
    }))
    
    return report


if __name__ == "__main__":
    import sys
    
    if len(sys.argv) < 3:
        log.info("Usage: python hallucination_detector.py <soa_file> <extracted_folder>")
        sys.exit(1)
    
    # Load SoA text (with graceful fallback when path argument is invalid)
    soa_path = Path(sys.argv[1]) if len(sys.argv) > 1 else resolve_tex_path()
    if not soa_path.exists():
        soa_path = resolve_tex_path()

    with open(soa_path, 'r', encoding='utf-8') as f:
        soa_text = f.read()
    
    # Load extracted papers
    extracted_path = Path(sys.argv[2])
    extracted_db = {}
    # Load extracted facts - JSON only
    for f in list(extracted_path.glob("*.json")):
        with open(f, 'r', encoding='utf-8') as file:
            data = json.load(file)
        extracted_db[data["paper_id"]] = data
    
    # Run checks
    report = run_hallucination_checks(soa_text, extracted_db)
    
    # Save report
    Path("artifacts/soa").mkdir(parents=True, exist_ok=True)
    with open("artifacts/soa/hallucination_report.json", 'w', encoding='utf-8') as f:
        json.dump(report, f, indent=2)
    
    log.info(kv("hallucination.report_saved", path="artifacts/soa/hallucination_report.json"))
