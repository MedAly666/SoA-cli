"""Bibliographic enrichment: precedence and offline safety."""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src import paper_metadata  # noqa: E402

failures: list[str] = []


def check(label: str, ok: bool) -> None:
    if ok:
        print(f"OK   {label}")
    else:
        failures.append(label)


# Reader metadata fills extractor gaps.
record = {"paper_id": "src-1", "title": "ARISE", "authors": [], "year": None, "venue": "", "doi": None}
reader = {
    "title": "ARISE: A Retrieval-Augmented Survey Engine",
    "authors": ["Ada Lovelace", "Alan Turing"],
    "year": 2025,
    "publication_venue": "ACL",
    "doi": "10.1/abc",
}
merged = paper_metadata.merge_bibliographic(record, reader, enrich=False)
check("reader authors backfill", merged["authors"] == ["Ada Lovelace", "Alan Turing"])
check("reader year backfill", merged["year"] == 2025)
check("reader venue backfill", merged["venue"] == "ACL")
check("reader doi backfill", merged["doi"] == "10.1/abc")
check("paper_id preserved", merged["paper_id"] == "src-1")

# Existing extractor metadata is never overwritten.
record = {"title": "Extractor title", "authors": ["Extractor Author"], "year": 2020, "venue": "X", "doi": "10.9/x"}
merged = paper_metadata.merge_bibliographic(record, reader, enrich=False)
check("existing title kept", merged["title"] == "Extractor title")
check("existing year kept", merged["year"] == 2020)
check("existing doi kept", merged["doi"] == "10.9/x")

# Network lookups run only for missing fields and degrade quietly.
calls: list[dict] = []


def fake_enrich(title=None, doi=None, arxiv_id=None):
    calls.append({"title": title, "doi": doi, "arxiv_id": arxiv_id})
    return {"year": 2024, "authors": ["CrossRef Author"], "venue": "NeurIPS", "doi": "10.5555/xyz"}


original = paper_metadata.enrich_metadata
paper_metadata.enrich_metadata = fake_enrich
paper_metadata._CACHE.clear()
try:
    merged = paper_metadata.merge_bibliographic({"title": "ARISE"}, {}, enrich=True)
    check("lookup fills year", merged["year"] == 2024)
    check("lookup fills authors", merged["authors"] == ["CrossRef Author"])
    check("lookup fills doi", merged["doi"] == "10.5555/xyz")
    check("lookup called with title", calls and calls[0]["title"] == "ARISE")

    calls.clear()
    complete = {"title": "T", "authors": ["A"], "year": 2023, "venue": "V", "doi": "10.1/a"}
    paper_metadata.merge_bibliographic(complete, {}, enrich=True)
    check("complete record skips lookup", calls == [])

    # arXiv ids are recovered from the pipeline's PDF stem.
    calls.clear()
    paper_metadata.merge_bibliographic(
        {"title": "SurveyG"}, {}, enrich=True, source_hint="SurveyG - 2510.07733v3"
    )
    check("arxiv id extracted from stem", calls and calls[0]["arxiv_id"] == "2510.07733")
    check(
        "arxiv id extractor rejects non-ids",
        paper_metadata.extract_arxiv_id("ARISE 2511.17689v1") == "2511.17689"
        and paper_metadata.extract_arxiv_id("plain title") is None,
    )
finally:
    paper_metadata.enrich_metadata = original

# Disabled enrichment must not touch the network.
os.environ["SURGEN_ENRICH_METADATA"] = "false"
try:
    check("enrichment can be disabled", not paper_metadata._enabled())
    empty = paper_metadata.enrich_metadata(title="Anything At All")
    check("disabled lookup is empty", empty == {})
finally:
    os.environ.pop("SURGEN_ENRICH_METADATA", None)

if failures:
    print("\nFAILED:")
    for label in failures:
        print(f"  - {label}")
    sys.exit(1)

print("\npaper metadata test: OK")
