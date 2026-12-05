"""Best-effort bibliographic enrichment for paper metadata.

The reader/extractor stages copy title, authors, venue and (now) DOI from the
PDF text, but PDFs frequently omit the publication year and DOI. That produced
``refs.bib`` entries with ``author = {Unknown}`` / ``year = {n.d.}``. This
module merges the reader's metadata into the extractor record and, only when a
field is still missing, asks Crossref / Semantic Scholar / arXiv.

Everything is best-effort: network failures, timeouts and malformed responses
return an empty dict, so an offline run degrades to the PDF-extracted metadata
instead of failing.
"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

_TIMEOUT = float(os.getenv("SURGEN_METADATA_TIMEOUT", "6"))
_USER_AGENT = "SurGen/1.0 (bibliographic metadata; mailto:surgen@example.org)"
_CACHE: dict[str, dict] = {}

_ATOM = {
    "atom": "http://www.w3.org/2005/Atom",
    "arxiv": "http://arxiv.org/schemas/atom",
}


def _enabled() -> bool:
    return os.getenv("SURGEN_ENRICH_METADATA", "true").lower() in {"1", "true", "yes"}


def _normalize(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (title or "").lower()).strip()


def _http(url: str) -> bytes:
    last_error: Exception | None = None
    for attempt in range(2):
        request = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
        try:
            with urllib.request.urlopen(request, timeout=_TIMEOUT) as response:
                return response.read()
        except Exception as exc:  # transient 429/5xx/timeout
            last_error = exc
            if attempt == 0:
                time.sleep(1.5)
    raise last_error  # type: ignore[misc]


def _http_json(url: str) -> dict:
    return json.loads(_http(url).decode("utf-8", errors="replace"))


def _year_from(value) -> int | None:
    """Extract a plausible publication year from Crossref-style date parts."""
    if isinstance(value, dict):
        parts = value.get("date-parts") or []
    elif isinstance(value, list):
        parts = value
    else:
        parts = []
    if parts and isinstance(parts[0], list) and parts[0]:
        try:
            year = int(parts[0][0])
        except (TypeError, ValueError):
            return None
        return year if 1900 <= year <= 2100 else None
    if isinstance(parts, int):
        return parts if 1900 <= parts <= 2100 else None
    return None


def _crossref_author(author: dict) -> str:
    if author.get("family"):
        given = author.get("given") or ""
        return f"{given} {author['family']}".strip()
    return str(author.get("name") or "").strip()


def _crossref_item(item: dict) -> dict:
    authors = [name for name in (_crossref_author(a) for a in item.get("author") or []) if name]
    venue = ""
    for key in ("container-title", "short-container-title"):
        value = item.get(key)
        if isinstance(value, list) and value:
            venue = str(value[0])
            break
    year = _year_from(item.get("issued")) or _year_from(item.get("published-print")) or _year_from(item.get("published-online"))
    return {
        "authors": authors,
        "year": year,
        "venue": venue or str(item.get("publisher") or ""),
        "doi": str(item.get("DOI") or "").lower() or None,
        "title": (item.get("title") or [""])[0] if item.get("title") else None,
    }


def lookup_crossref(doi: str | None = None, title: str | None = None) -> dict:
    if doi:
        try:
            payload = _http_json(f"https://api.crossref.org/works/{urllib.parse.quote(doi)}")
            message = payload.get("message") or {}
            item = _crossref_item(message)
            if item.get("year") or item.get("authors"):
                return item
        except Exception:
            pass
    if title:
        try:
            query = urllib.parse.quote(title)
            payload = _http_json(
                f"https://api.crossref.org/works?query.bibliographic={query}&rows=1"
            )
            items = (payload.get("message") or {}).get("items") or []
            if items:
                item = _crossref_item(items[0])
                # Reject obvious mismatches so we never attach a wrong DOI.
                if _normalize(item.get("title") or "") and _normalize(item.get("title") or "") != _normalize(title):
                    if _normalize(title) not in _normalize(item.get("title") or ""):
                        return {}
                return item
        except Exception:
            pass
    return {}


def lookup_semantic_scholar(title: str) -> dict:
    if not title:
        return {}
    try:
        query = urllib.parse.quote(title)
        payload = _http_json(
            "https://api.semanticscholar.org/graph/v1/paper/search"
            f"?query={query}&limit=1&fields=title,authors,year,venue,externalIds"
        )
        items = payload.get("data") or []
        if not items:
            return {}
        item = items[0]
        authors = [a.get("name", "") for a in item.get("authors") or [] if a.get("name")]
        external = item.get("externalIds") or {}
        return {
            "authors": authors,
            "year": item.get("year"),
            "venue": str(item.get("venue") or ""),
            "doi": str(external.get("DOI") or "").lower() or None,
            "title": item.get("title"),
        }
    except Exception:
        return {}


def lookup_arxiv(title: str) -> dict:
    if not title:
        return {}
    try:
        query = urllib.parse.quote(f'ti:"{title}"')
        raw = _http(f"http://export.arxiv.org/api/query?search_query={query}&max_results=1")
        root = ET.fromstring(raw)
        entry = root.find("atom:entry", _ATOM)
        if entry is None:
            return {}
        authors = [
            node.findtext("atom:name", default="", namespaces=_ATOM)
            for node in entry.findall("atom:author", _ATOM)
        ]
        published = entry.findtext("atom:published", default="", namespaces=_ATOM)
        year = None
        if published[:4].isdigit():
            year = int(published[:4])
        doi = entry.findtext("arxiv:doi", default="", namespaces=_ATOM)
        return {
            "authors": [a for a in authors if a],
            "year": year,
            "venue": "arXiv",
            "doi": doi or None,
            "title": entry.findtext("atom:title", default="", namespaces=_ATOM).strip() or None,
        }
    except Exception:
        return {}


_ARXIV_ID = re.compile(r"(?<!\d)(\d{4}\.\d{4,5})(?:v\d+)?(?!\d)")


def extract_arxiv_id(value: str | None) -> str | None:
    """Pull an arXiv identifier out of a filename, URL, or DOI-ish string."""
    if not value:
        return None
    match = _ARXIV_ID.search(str(value))
    return match.group(1) if match else None


def lookup_arxiv_id(arxiv_id: str) -> dict:
    """Look up an arXiv entry by identifier (exact, unlike a title search)."""
    if not arxiv_id:
        return {}
    try:
        raw = _http(f"http://export.arxiv.org/api/query?id_list={urllib.parse.quote(arxiv_id)}")
        root = ET.fromstring(raw)
        entry = root.find("atom:entry", _ATOM)
        if entry is None:
            return {}
        authors = [
            node.findtext("atom:name", default="", namespaces=_ATOM)
            for node in entry.findall("atom:author", _ATOM)
        ]
        published = entry.findtext("atom:published", default="", namespaces=_ATOM)
        year = int(published[:4]) if published[:4].isdigit() else None
        doi = entry.findtext("arxiv:doi", default="", namespaces=_ATOM)
        title = entry.findtext("atom:title", default="", namespaces=_ATOM).strip()
        if not title:
            return {}
        return {
            "authors": [a for a in authors if a],
            "year": year,
            "venue": "arXiv",
            "doi": doi or None,
            "title": title,
        }
    except Exception:
        return {}


def enrich_metadata(
    title: str | None = None,
    doi: str | None = None,
    arxiv_id: str | None = None,
) -> dict:
    """Look up missing bibliographic fields, cheapest source first."""
    if not _enabled():
        return {}
    arxiv_id = arxiv_id or extract_arxiv_id(title) or extract_arxiv_id(doi)
    key = (doi or "").lower() or arxiv_id or _normalize(title or "")
    if not key:
        return {}
    if key in _CACHE:
        return dict(_CACHE[key])

    result: dict = {}
    sources = [lambda: lookup_crossref(doi=doi, title=title)]
    if arxiv_id:
        sources.append(lambda: lookup_arxiv_id(arxiv_id))
    sources.append(lambda: lookup_semantic_scholar(title or ""))
    sources.append(lambda: lookup_arxiv(title or ""))

    for source in sources:
        candidate = source()
        if not candidate:
            continue
        for field in ("authors", "year", "venue", "doi", "title"):
            if not result.get(field) and candidate.get(field):
                result[field] = candidate[field]
        if all(result.get(field) for field in ("authors", "year", "venue", "doi")):
            break

    # Only cache successful lookups: a transient 429/timeout must not poison
    # every later paper in the same run.
    if result:
        _CACHE[key] = dict(result)
    return result


def merge_bibliographic(
    record: dict,
    paper_data: dict,
    enrich: bool | None = None,
    source_hint: str | None = None,
) -> dict:
    """Return ``record`` with bibliographic fields backfilled.

    Reader metadata wins over extractor output, and a network lookup only runs
    when year, DOI, or authors are still missing. ``source_hint`` is the PDF
    filename/stem; it is used to recover an arXiv id for exact lookup.
    """
    merged = dict(record or {})
    reader = paper_data if isinstance(paper_data, dict) else {}

    def fill(field: str, value) -> None:
        if value in (None, "", [], {}) or merged.get(field) not in (None, "", [], {}):
            return
        merged[field] = value

    fill("title", reader.get("title"))
    fill("authors", reader.get("authors"))
    fill("year", reader.get("year"))
    fill("venue", reader.get("publication_venue") or reader.get("venue"))
    fill("doi", reader.get("doi"))

    should_enrich = _enabled() if enrich is None else enrich
    if should_enrich and merged.get("title") and (
        not merged.get("year") or not merged.get("doi") or not merged.get("authors")
    ):
        hint = source_hint or str(merged.get("paper_id") or "") or str(merged.get("source_path") or "")
        extra = enrich_metadata(
            title=str(merged.get("title")),
            doi=str(merged.get("doi")) if merged.get("doi") else None,
            arxiv_id=extract_arxiv_id(hint),
        )
        for field in ("authors", "year", "venue", "doi"):
            fill(field, extra.get(field))

    return merged
