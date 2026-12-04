"""
Vector embedding and indexing module for methodological similarity clustering.
Built according to vectordb.md specifications.
"""

import json
import numpy as np
from pathlib import Path
from src.logging_config import capture_output
from src.logging_config import get_logger
from src.logging_config import kv
from src.logging_config import quiet_third_party_noise

log = get_logger('__name__')

# NOTE: sentence-transformers and faiss are optional at import time. The live
# graph imports this module eagerly, so heavy/optional dependencies are loaded
# inside the functions that need them. Nodes that use these helpers already
# degrade gracefully when the packages are unavailable.

MODEL = "sentence-transformers/all-MiniLM-L6-v2"


def load_embedding_model():
    """Load the sentence-transformers model, routing its output to the log."""
    quiet_third_party_noise()
    with capture_output(log, event="embedding.model_load"):
        from sentence_transformers import SentenceTransformer

        return SentenceTransformer(MODEL)


def build_embedding_text(paper):
    """
    Build methodological fingerprint for embedding.
    DO NOT embed full papers - only method signatures.
    """
    prediction_method = paper.get('prediction_component', {}).get('method', 'not specified')
    optimization_method = paper.get('optimization_component', {}).get('method', 'not specified')
    objective = paper.get('optimization_component', {}).get('objective_function', 'not specified')
    decision_vars = paper.get('decision_variables', 'not specified')
    assumptions = ', '.join(paper.get('assumptions', []))
    limitations = ', '.join(paper.get('limitations_explicit', []))
    research_problem = paper.get('research_problem', 'not specified')
    
    return f"""
Research problem: {research_problem}
Prediction method: {prediction_method}
Optimization method: {optimization_method}
Decision variables: {decision_vars}
Objective: {objective}
Assumptions: {assumptions}
Limitations: {limitations}
"""


def build_vector_db(extracted_files):
    """
    Build FAISS vector database from extracted paper facts.
    
    Args:
        extracted_files: List of paths to extracted JSON files
        
    Returns:
        None (writes to disk: artifacts/vector_db/index.faiss and artifacts/vector_db/meta.json)
    """
    log.info(kv("vectorize.model_loading", model=MODEL, embedding_model=MODEL))
    model = load_embedding_model()

    texts, meta = [], []

    log.info(kv("vectorize.processing", files=len(extracted_files)))
    for f in extracted_files:
        try:
            # Convert to Path object if it's a string
            f_path = Path(f) if isinstance(f, str) else f

            # Load JSON files only
            if f_path.suffix == '.json':
                with open(f_path, 'r', encoding='utf-8') as file:
                    paper = json.load(file)

            texts.append(build_embedding_text(paper))
            meta.append({"paper_id": paper["paper_id"]})
        except Exception as e:
            log.error(
                kv(
                    "vectorize.file_failed",
                    path=str(f),
                    error_type=type(e).__name__,
                    error=str(e),
                )
            )
            continue

    if not texts:
        log.error(
            kv(
                "vectorize.no_papers",
                encode="aborted",
                warning="No papers to encode after processing",
                hint=(
                    "Check if papers passed the thematic filter or if the "
                    "extraction format is valid."
                ),
            )
        )
        raise ValueError("No papers to encode - vector DB requires at least 1 paper")

    log.info(
        kv(
            "vectorize.encoding",
            papers=len(texts),
            encoding="methodological_fingerprints",
        )
    )
    embeddings = model.encode(texts, normalize_embeddings=True)

    # Build FAISS index
    import faiss

    dim = embeddings.shape[1]
    index = faiss.IndexFlatIP(dim)  # Inner product for normalized vectors = cosine similarity
    index.add(np.array(embeddings).astype('float32'))

    # Save to disk
    Path("artifacts/vector_db").mkdir(parents=True, exist_ok=True)

    faiss.write_index(index, "artifacts/vector_db/index.faiss")
    with open("artifacts/vector_db/meta.json", 'w', encoding='utf-8') as f:
        json.dump(meta, f, indent=2)

    log.info(
        kv(
            "vectorize.built",
            vectors=index.ntotal,
            ntotal=index.ntotal,
            papers_indexed=index.ntotal,
            dim=dim,
            index_path="artifacts/vector_db/index.faiss",
            saved=True,
        )
    )


def get_embedder():
    """Get the sentence transformer model for encoding queries."""
    return load_embedding_model()


def load_vector_db():
    """Load the FAISS index and metadata from disk."""
    import faiss

    index = faiss.read_index("artifacts/vector_db/index.faiss")
    
    # Load JSON metadata
    with open("artifacts/vector_db/meta.json", "r", encoding='utf-8') as f:
        meta = json.load(f)
    
    return index, meta


if __name__ == "__main__":
    # Simple test
    import sys
    if len(sys.argv) > 1:
        extracted_path = Path(sys.argv[1])
        # Load JSON files only
        files = list(extracted_path.glob("*.json"))
        build_vector_db(files)
    else:
        log.info("Usage: python vectorize.py <path_to_extracted_folder>")
