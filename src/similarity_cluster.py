"""
Similarity-based clustering using FAISS vectors.
Mathematical clustering - LLM only interprets, not decides.
Built according to vectordb.md specifications.
"""

import json
import numpy as np
from sklearn.cluster import AgglomerativeClustering
from sklearn.metrics import silhouette_score
from pathlib import Path
from src.logging_config import get_logger
from src.logging_config import kv

log = get_logger('__name__')

# NOTE: faiss is optional at import time (loaded inside the functions that
# need it) so the live graph can start without the vector dependencies.


def find_optimal_clusters(vectors, min_k=2, max_k=10):
    """
    Find optimal number of clusters using silhouette analysis.
    
    Args:
        vectors: Embedding vectors (n_samples x n_features)
        min_k: Minimum number of clusters to try
        max_k: Maximum number of clusters to try
        
    Returns:
        Tuple of (optimal_k, silhouette_score, all_scores)
    """
    n_samples = len(vectors)
    
    # Adjust max_k to not exceed n_samples - 1
    max_k = min(max_k, n_samples - 1)
    
    if n_samples < min_k:
        log.warning(
            kv(
                "cluster.too_few_papers",
                count=n_samples,
                min_k=min_k,
                fallback="single_cluster",
                warning=(
                    f"Too few papers ({n_samples}) for clustering, "
                    "treating as single cluster"
                ),
            )
        )
        return 1, 0.0, {}

    log.info(
        kv(
            "cluster.silhouette_start",
            min_k=min_k,
            max_k=max_k,
            samples=n_samples,
            analysis="silhouette",
            testing="k_range",
        )
    )

    scores = {}
    best_k = min_k
    best_score = -1.0

    for k in range(min_k, max_k + 1):
        # Perform clustering
        clustering = AgglomerativeClustering(
            n_clusters=k,
            metric="cosine",
            linkage="average"
        )
        labels = clustering.fit_predict(vectors)

        # Calculate silhouette score
        score = silhouette_score(vectors, labels, metric='cosine')
        scores[k] = score

        log.debug(kv("cluster.silhouette_candidate", k=k, score=round(score, 4)))

        if score > best_score:
            best_score = score
            best_k = k

    log.info(
        kv(
            "cluster.silhouette_best",
            k=best_k,
            best_k=best_k,
            score=round(best_score, 4),
            best_score=round(best_score, 4),
            optimal=True,
        )
    )

    return best_k, best_score, scores


def run_similarity_clustering(n_clusters=None, output_file="artifacts/clusters/preclusters.json"):
    """
    Perform agglomerative clustering on paper vectors.
    
    This is MATHEMATICAL clustering - the LLM will only interpret these clusters,
    not create them from scratch.
    
    Args:
        n_clusters: Number of clusters to create. If None, auto-detect optimal k.
        output_file: Where to save the cluster assignments
        
    Returns:
        Dictionary mapping cluster IDs to paper IDs
    """
    log.info(kv("cluster.loading_vectors", database="faiss_vector_database"))
    import faiss

    index = faiss.read_index("artifacts/vector_db/index.faiss")

    # Load JSON metadata
    with open("artifacts/vector_db/meta.json", "r", encoding='utf-8') as f:
        meta = json.load(f)

    n_papers = len(meta)
    log.info(
        kv(
            "cluster.vectors_loaded",
            papers=n_papers,
            vectors=index.ntotal,
            found=n_papers,
        )
    )

    # Handle edge case: too few papers for clustering
    if n_papers < 3:
        log.warning(
            kv(
                "cluster.too_few_papers",
                count=n_papers,
                fallback="single_cluster",
                warning=(
                    f"Only {n_papers} paper(s) - treating as single cluster"
                ),
            )
        )
        clusters = {"C0": [paper["paper_id"] for paper in meta]}

        # Save to disk
        Path(output_file).parent.mkdir(parents=True, exist_ok=True)
        if not output_file.endswith('.json'):
            output_file = output_file + '.json'

        with open(output_file, 'w', encoding='utf-8') as f:
            json.dump(clusters, f, indent=2)

        log.info(
            kv(
                "cluster.created",
                clusters=1,
                papers=n_papers,
                output_file=output_file,
                saved=True,
            )
        )
        return clusters

    log.debug(
        kv(
            "cluster.reconstructing_vectors",
            count=index.ntotal,
            source="faiss_index",
        )
    )
    vectors = np.zeros((index.ntotal, index.d), dtype='float32')
    for i in range(index.ntotal):
        vectors[i] = index.reconstruct(i)

    # Auto-detect optimal k if not specified
    if n_clusters is None:
        log.info(
            kv(
                "cluster.auto_detect",
                detecting="optimal_number_of_clusters",
            )
        )
        n_clusters, silhouette, all_scores = find_optimal_clusters(
            vectors,
            min_k=2,
            max_k=min(10, n_papers - 1)
        )
    else:
        # Manual override - still show silhouette score
        log.info(
            kv(
                "cluster.manual_k",
                n_clusters=n_clusters,
                manually_specified=True,
            )
        )
        silhouette = None

    log.info(
        kv(
            "cluster.running",
            n_clusters=n_clusters,
            papers=n_papers,
            method="agglomerative_clustering",
        )
    )
    clustering = AgglomerativeClustering(
        n_clusters=n_clusters,
        metric="cosine",
        linkage="average"
    )

    labels = clustering.fit_predict(vectors)

    # Calculate silhouette score if not already done
    if silhouette is None and n_clusters > 1:
        silhouette = silhouette_score(vectors, labels, metric='cosine')
        log.info(kv("cluster.silhouette", score=round(float(silhouette), 4)))

    # Group papers by cluster
    clusters = {}
    for label, paper in zip(labels, meta):
        cluster_id = f"C{label}"
        if cluster_id not in clusters:
            clusters[cluster_id] = []
        clusters[cluster_id].append(paper["paper_id"])

    # Save to disk
    Path(output_file).parent.mkdir(parents=True, exist_ok=True)
    # Save as JSON
    if not output_file.endswith('.json'):
        output_file = output_file + '.json'

    with open(output_file, 'w', encoding='utf-8') as f:
        json.dump(clusters, f, indent=2)

    log.info(
        kv(
            "cluster.created",
            clusters=len(clusters),
            papers=len(meta),
            output_file=output_file,
            clustered=len(meta),
            saved=True,
        )
    )
    for cid, papers in sorted(clusters.items()):
        log.debug(kv("cluster.membership", cluster_id=cid, cid=cid, papers=len(papers)))

    return clusters


def get_cluster_summary(clusters):
    """Generate a summary of cluster sizes."""
    summary = {
        "total_clusters": len(clusters),
        "total_papers": sum(len(papers) for papers in clusters.values()),
        "cluster_sizes": {cid: len(papers) for cid, papers in clusters.items()}
    }
    return summary


if __name__ == "__main__":
    import sys
    
    n = None  # Auto-detect by default
    if len(sys.argv) > 1:
        arg = sys.argv[1]
        if arg.lower() == 'auto':
            n = None  # Explicit auto-detect
        else:
            n = int(arg)
    
    clusters = run_similarity_clustering(n_clusters=n)
    summary = get_cluster_summary(clusters)

    log.info(kv("cluster.summary", **summary))
