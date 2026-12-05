"""
PRISMA-Compliant Paper Fetcher for SurGen.

Implements systematic literature review methodology following:
- PRISMA (Preferred Reporting Items for Systematic Reviews and Meta-Analyses)
- Quality filters to avoid predatory journals
- Multi-database search and deduplication
- Automated screening with LLM assistance
"""

import json
import os
import requests
import time
from pathlib import Path
from typing import List, Dict, Tuple, Optional
from dataclasses import dataclass, field, asdict
from datetime import datetime
import re
from src.logging_config import get_logger
from src.logging_config import kv

log = get_logger('__name__')


@dataclass
class PaperCandidate:
    """Paper metadata with PRISMA tracking."""
    # Basic metadata
    title: str
    authors: List[str]
    year: int
    venue: str
    abstract: str = ""
    
    # Identifiers
    doi: Optional[str] = None
    arxiv_id: Optional[str] = None
    semantic_scholar_id: Optional[str] = None
    
    # Quality indicators
    citation_count: int = 0
    publication_type: str = "unknown"  # journal, conference, workshop, preprint
    source: str = ""  # semantic_scholar, arxiv, dblp
    
    # Download info
    pdf_url: Optional[str] = None
    pdf_path: Optional[str] = None
    open_access: bool = False
    
    # PRISMA tracking
    screening_status: str = "pending"  # pending, passed, excluded_abstract
    eligibility_status: str = "pending"  # pending, eligible, excluded_eligibility
    exclusion_reason: str = ""
    exclusion_stage: str = ""  # screening, eligibility_quality, eligibility_criteria
    status: str = "candidate"  # candidate, included, excluded
    
    # Metadata
    identified_date: str = field(default_factory=lambda: datetime.now().isoformat())
    
    def to_dict(self):
        """Convert to dictionary for JSON serialization."""
        return asdict(self)


class PRISMALog:
    """Tracks PRISMA workflow stages and statistics."""
    
    def __init__(self):
        # Identification
        self.search_date = datetime.now().isoformat()
        self.queries = []
        self.databases = []
        self.total_identified = 0
        self.source_results = {}
        
        # Screening
        self.duplicates_removed = 0
        self.records_screened = 0
        self.excluded_abstract = []
        
        # Eligibility
        self.full_text_assessed = 0
        self.excluded_full_text = []
        
        # Included
        self.total_included = 0
        self.included_papers = []
        self.failed_downloads = []
    
    def log_search_strategy(self, queries, databases, date, inclusion_criteria, exclusion_criteria):
        """Document search strategy for PRISMA report."""
        self.queries = queries
        self.databases = databases
        self.search_date = date
        self.inclusion_criteria = inclusion_criteria
        self.exclusion_criteria = exclusion_criteria
    
    def log_source_results(self, source, count):
        """Log results from each database source."""
        self.source_results[source] = count


class VenueWhitelist:
    """Manages venue whitelists and predatory publisher detection."""
    
    def __init__(self, config_file: str = "config/venues.json"):
        self.config_file = Path(config_file)
        self.whitelist = self._load_whitelist()
    
    def _load_whitelist(self) -> Dict:
        """Load venue whitelist from config file."""
        if not self.config_file.exists():
            log.warning(
                kv(
                    "prisma.venue_whitelist_missing",
                    path=str(self.config_file),
                )
            )
            return {"conferences": {}, "journals": {}}
        
        with open(self.config_file, 'r', encoding='utf-8') as f:
            return json.load(f)
    
    def is_whitelisted(self, venue: str) -> bool:
        """Check if venue is on the whitelist."""
        if not venue:
            return False
        
        venue_lower = venue.lower().strip()
        
        # Check conferences
        for category, conferences in self.whitelist.get('conferences', {}).items():
            for conf in conferences:
                if conf.lower() in venue_lower or venue_lower in conf.lower():
                    return True
        
        # Check journals
        for category, journals in self.whitelist.get('journals', {}).items():
            for journal in journals:
                if journal.lower() in venue_lower or venue_lower in journal.lower():
                    return True
        
        return False
    
    def is_predatory(self, venue: str, publisher: str = "") -> bool:
        """Check if venue/publisher is predatory."""
        if not venue:
            return False
        
        venue_lower = venue.lower()
        pub_lower = publisher.lower() if publisher else ""
        
        # Check predatory publishers
        for pred_pub in self.whitelist.get('predatory_publishers', []):
            if pred_pub and pub_lower and pred_pub.lower() in pub_lower:
                return True
        
        # Check predatory patterns
        for pattern in self.whitelist.get('predatory_patterns', []):
            if pattern and pattern in venue_lower:
                return True
        
        return False


class PRISMAPaperFetcher:
    """
    PRISMA-compliant paper fetcher for systematic literature reviews.
    Follows all PRISMA guidelines for transparent and reproducible search.
    """
    
    def __init__(self, contract: Dict, config: Dict):
        """
        Initialize PRISMA paper fetcher.
        
        Args:
            contract: Thematic contract with research scope
            config: Configuration dict with search parameters
        """
        self.contract = contract
        self.config = config
        self.prisma_log = PRISMALog()
        self.venue_whitelist = VenueWhitelist()
        
        # Load configuration
        self.sources = config.get('sources', ['semantic_scholar', 'arxiv'])
        self.max_papers = config.get('max_papers', 50)
        self.min_year = config.get('min_year', 2015)
        self.min_citations = config.get('min_citations', 10)
        self.require_whitelist = config.get('require_venue_whitelist', True)
    
    
    # ========== MAIN WORKFLOW ==========
    
    def run_systematic_search(self, auto_download: bool = False) -> Dict:
        """
        Execute complete PRISMA workflow.
        
        Args:
            auto_download: If True, automatically downloads eligible papers.
                          If False, saves candidates for manual review.
        
        Returns:
            Dictionary with PRISMA report data
        """
        log.info(kv("prisma.review_start"))

        # Stage 1: IDENTIFICATION
        identified = self.identification_stage()

        # Stage 2: SCREENING
        screened = self.screening_stage(identified)

        # Stage 3: ELIGIBILITY
        eligible = self.eligibility_stage(screened)

        # Save candidates for review
        self.save_candidates(eligible, "paper_candidates.json")

        # Stage 4: INCLUSION (optional auto-download)
        if auto_download:
            included = self.inclusion_stage(eligible)
        else:
            log.info(
                kv(
                    "prisma.review_required",
                    eligible=len(eligible),
                    candidates_file="paper_candidates.json",
                    next_steps=(
                        "1. Review paper_candidates.json "
                        "2. Set 'status' to 'approved' or 'rejected' "
                        "3. Run: python surgen.py --download-papers"
                    ),
                )
            )
            included = []
        
        # Generate PRISMA report
        report = self.generate_prisma_report()
        
        return report
    
    
    # ========== STAGE 1: IDENTIFICATION ==========
    
    def identification_stage(self) -> List[PaperCandidate]:
        """
        PRISMA Stage 1: Identify papers from multiple databases.
        """
        log.info(kv("prisma.stage", stage="identification"))

        # Generate search queries from thematic contract
        queries = self.generate_search_queries()
        log.info(kv("prisma.queries_generated", count=len(queries)))
        for i, q in enumerate(queries, 1):
            log.debug(kv("prisma.query", index=i, query=q))

        self.prisma_log.log_search_strategy(
            queries=queries,
            databases=self.sources,
            date=datetime.now().isoformat(),
            inclusion_criteria=self.contract.get('in_scope', []),
            exclusion_criteria=self.contract.get('out_of_scope', [])
        )

        all_papers = []

        # Search each database
        for source in self.sources:
            log.info(kv("prisma.searching", source=source))
            try:
                papers = self.search_database(source, queries)
                log.info(kv("prisma.source_results", source=source, records=len(papers)))

                # Tag with source
                for paper in papers:
                    paper.source = source

                all_papers.extend(papers)
                self.prisma_log.log_source_results(source, len(papers))

            except Exception as e:
                log.error(
                    kv(
                        "prisma.source_failed",
                        source=source,
                        error_type=type(e).__name__,
                        error=str(e),
                    )
                )
                self.prisma_log.log_source_results(source, 0)

        log.info(
            kv(
                "prisma.identified",
                records=len(all_papers),
                sources=len(self.sources),
            )
        )
        self.prisma_log.total_identified = len(all_papers)

        return all_papers
    
    
    def generate_search_queries(self) -> List[str]:
        """
        Generate search queries from thematic contract using LLM.
        """
        from src.llm_client import LLMClient
        from pathlib import Path
        
        # Load system prompt from file
        prompt_path = Path("prompts/query_generator.system.txt")
        with open(prompt_path, 'r', encoding='utf-8') as f:
            system_prompt = f.read()

        user_prompt = f"""Research Theme: {self.contract.get('global_theme', '')}

In Scope:
{chr(10).join('- ' + item for item in self.contract.get('in_scope', [])[:5])}

Out of Scope:
{chr(10).join('- ' + item for item in self.contract.get('out_of_scope', [])[:3])}

Generate search queries now:"""

        try:
            client = LLMClient(timeout=60)
            response = client.call(system_prompt, user_prompt)
            if response.startswith("__LLM_FAILURE__"):
                raise RuntimeError(response)
            
            # Parse queries (one per line)
            queries = [q.strip() for q in response.strip().split('\n') if q.strip() and len(q.strip()) > 5]
            
            # Filter out queries that are just explanations
            queries = [q for q in queries if not q.startswith(('#', '//', 'Query', 'Search'))]
            
            return queries[:7] if queries else [self.contract.get('global_theme', 'research')]
        
        except Exception as e:
            log.warning(
                kv(
                    "prisma.query_generation_failed",
                    error_type=type(e).__name__,
                    error=str(e),
                    fallback="heuristic_queries",
                )
            )
            # Fallback: use thematic contract keywords
            return [self.contract.get('global_theme', 'research')]
    
    
    # ========== QUERY ADAPTATION ==========

    @staticmethod
    def _adapt_query_for_source(query: str, source: str) -> str:
        """
        Translate a canonical boolean query to the native syntax of each API.

        Canonical syntax (produced by the LLM):
            AND, OR, NOT, *, "phrase", (grouping)

        Target syntaxes:
            semantic_scholar : keyword-only (no boolean support) — strip operators,
                               keep quoted phrases and wildcard stems.
            arxiv            : supports AND, OR, ANDNOT (not NOT), no wildcards in
                               field-prefixed queries; wrap in ti_abs_all:(...)
            dblp             : simple keyword search — strip operators.
            sciencedirect    : supports AND, OR, AND NOT (two words), {wildcards},
                               "phrases"; * wildcard is valid.
        """
        import re as _re

        if source == 'semantic_scholar':
            # Semantic Scholar graph API is keyword-only; boolean operators are
            # silently ignored or cause empty results.  Extract meaningful tokens.
            # Keep quoted phrases (strip quotes), drop operators and parentheses.
            tokens: list[str] = []
            # Extract quoted phrases first
            for phrase in _re.findall(r'"([^"]+)"', query):
                tokens.append(phrase)
            # Remove quoted phrases and operators, collect remaining words
            remainder = _re.sub(r'"[^"]+"', ' ', query)
            remainder = _re.sub(r'\b(AND|OR|NOT)\b', ' ', remainder)
            remainder = _re.sub(r'[()\*]', ' ', remainder)
            for word in remainder.split():
                word = word.strip()
                if len(word) > 2:
                    tokens.append(word)
            return ' '.join(dict.fromkeys(tokens))  # deduplicate, preserve order

        elif source == 'arxiv':
            # arXiv supports AND, OR, ANDNOT (not bare NOT).
            # Wildcards are NOT supported in the simple query interface.
            adapted = query
            # Replace NOT with ANDNOT (arXiv keyword)
            adapted = _re.sub(r'\bNOT\b', 'ANDNOT', adapted)
            # Strip wildcards (arXiv rejects them in all: queries)
            adapted = adapted.replace('*', '')
            # Strip double-spaces
            adapted = _re.sub(r'  +', ' ', adapted).strip()
            return adapted

        elif source == 'dblp':
            # DBLP full-text search is keyword-only.
            tokens = []
            for phrase in _re.findall(r'"([^"]+)"', query):
                tokens.append(phrase)
            remainder = _re.sub(r'"[^"]+"', ' ', query)
            remainder = _re.sub(r'\b(AND|OR|NOT)\b', ' ', remainder)
            remainder = _re.sub(r'[()\*]', ' ', remainder)
            for word in remainder.split():
                if len(word) > 2:
                    tokens.append(word)
            return ' '.join(dict.fromkeys(tokens))

        elif source == 'openalex':
            # OpenAlex search is keyword/text based; boolean operators are not
            # reliably honoured, so strip them the same way as Semantic Scholar.
            tokens = []
            for phrase in _re.findall(r'"([^"]+)"', query):
                tokens.append(phrase)
            remainder = _re.sub(r'"[^"]+"', ' ', query)
            remainder = _re.sub(r'\b(AND|OR|NOT)\b', ' ', remainder)
            remainder = _re.sub(r'[()\*]', ' ', remainder)
            for word in remainder.split():
                if len(word) > 2:
                    tokens.append(word)
            return ' '.join(dict.fromkeys(tokens))

        elif source == 'sciencedirect':
            # ScienceDirect supports AND, OR, AND NOT (two words), "phrases", * wildcard.
            # Replace bare NOT with AND NOT.
            adapted = _re.sub(r'(?<!AND )\bNOT\b', 'AND NOT', query)
            return adapted.strip()

        # Default: return as-is
        return query

    def search_database(self, source: str, queries: List[str]) -> List[PaperCandidate]:
        """
        Search a specific database with multiple queries.
        Adapts each boolean query to the native syntax of the target API.
        """
        adapted = [self._adapt_query_for_source(q, source) for q in queries]
        if source == 'semantic_scholar':
            return self.search_semantic_scholar(adapted)
        elif source == 'arxiv':
            return self.search_arxiv(adapted)
        elif source == 'dblp':
            return self.search_dblp(adapted)
        elif source == 'openalex':
            return self.search_openalex(adapted)
        elif source == 'sciencedirect':
            return self.search_sciencedirect(adapted)
        else:
            log.warning(kv("prisma.unknown_source", source=source))
            return []
    
    
    def search_semantic_scholar(self, queries: List[str]) -> List[PaperCandidate]:
        """Search Semantic Scholar API."""
        base_url = "https://api.semanticscholar.org/graph/v1/paper/search"
        all_papers = []
        
        for query in queries:
            try:
                params = {
                    'query': query,
                    'limit': min(100, self.max_papers),
                    'fields': 'title,authors,year,venue,citationCount,abstract,isOpenAccess,externalIds,publicationTypes',
                    'minCitationCount': max(0, self.min_citations - 5),  # Slightly lower for search
                    'year': f'{self.min_year}-'
                }
                
                response = requests.get(base_url, params=params, timeout=30)
                
                if response.status_code == 200:
                    data = response.json()
                    papers_data = data.get('data', [])
                    
                    for item in papers_data:
                        paper = self._parse_semantic_scholar_paper(item)
                        if paper:
                            all_papers.append(paper)
                
                elif response.status_code == 429:
                    log.warning(kv("prisma.rate_limited", source="semantic_scholar", wait_seconds=60))
                    time.sleep(60)
                
                # Be nice to the API
                time.sleep(1)
            
            except Exception as e:
                log.error(
                    kv(
                        "prisma.query_failed",
                        source="semantic_scholar",
                        query=query,
                        error_type=type(e).__name__,
                        error=str(e),
                    )
                )
        
        return all_papers
    
    
    def _parse_semantic_scholar_paper(self, item: Dict) -> Optional[PaperCandidate]:
        """Parse Semantic Scholar API response into PaperCandidate."""
        try:
            # Extract authors
            authors = [a.get('name', 'Unknown') for a in item.get('authors', [])]
            
            # Extract identifiers
            external_ids = item.get('externalIds', {})
            
            # Determine publication type
            pub_types = item.get('publicationTypes') or []
            if pub_types and 'JournalArticle' in pub_types:
                pub_type = 'journal'
            elif pub_types and 'Conference' in pub_types:
                pub_type = 'conference'
            elif pub_types and 'Review' in pub_types:
                pub_type = 'review'
            else:
                pub_type = 'unknown'
            
            paper = PaperCandidate(
                title=item.get('title', 'Untitled'),
                authors=authors,
                year=item.get('year', 0),
                venue=item.get('venue', 'Unknown'),
                abstract=item.get('abstract') or '',  # Handle None
                doi=external_ids.get('DOI'),
                arxiv_id=external_ids.get('ArXiv'),
                semantic_scholar_id=item.get('paperId'),
                citation_count=item.get('citationCount', 0),
                publication_type=pub_type,
                source='semantic_scholar',
                open_access=item.get('isOpenAccess', False)
            )
            
            # Try to get PDF URL from open access
            if paper.open_access and paper.semantic_scholar_id:
                paper.pdf_url = f"https://api.semanticscholar.org/v1/paper/{paper.semantic_scholar_id}"
            
            return paper
        
        except Exception as e:
            log.error(
                kv(
                    "prisma.parse_failed",
                    source="semantic_scholar",
                    error_type=type(e).__name__,
                    error=str(e),
                )
            )
            return None
    
    
    def search_openalex(self, queries: List[str]) -> List[PaperCandidate]:
        """Search OpenAlex (broad, citation-weighted coverage)."""
        base_url = "https://api.openalex.org/works"
        all_papers: list[PaperCandidate] = []

        for query in queries:
            try:
                params = {
                    "search": query,
                    "filter": f"from_publication_date:{self.min_year}-01-01",
                    "per-page": min(100, self.max_papers),
                    "sort": "cited_by_count:desc",
                }
                response = requests.get(
                    base_url,
                    params=params,
                    timeout=30,
                    headers={"User-Agent": "SurGen/1.0 (mailto:surgen@example.org)"},
                )
                if response.status_code == 200:
                    for item in (response.json().get("results") or []):
                        paper = self._parse_openalex_item(item)
                        if paper:
                            all_papers.append(paper)
                elif response.status_code == 429:
                    log.warning(kv("prisma.rate_limited", source="openalex", wait_seconds=30))
                    time.sleep(30)
                time.sleep(0.5)
            except Exception as e:
                log.error(
                    kv(
                        "prisma.query_failed",
                        source="openalex",
                        query=query,
                        error_type=type(e).__name__,
                        error=str(e),
                    )
                )

        return all_papers


    def _parse_openalex_item(self, item: Dict) -> Optional[PaperCandidate]:
        """Parse an OpenAlex work into a PaperCandidate."""
        try:
            if not item.get("title"):
                return None
            authors = [
                (authorship.get("author") or {}).get("display_name", "")
                for authorship in item.get("authorships") or []
            ]
            location = item.get("primary_location") or {}
            source_info = location.get("source") or {}
            venue = source_info.get("display_name") or "Unknown"
            doi = str(item.get("doi") or "").replace("https://doi.org/", "") or None
            open_access = item.get("open_access") or {}
            pdf_url = open_access.get("oa_url") or None

            paper = PaperCandidate(
                title=str(item.get("title")),
                authors=[name for name in authors if name] or ["Unknown"],
                year=int(item.get("publication_year") or 0),
                venue=venue,
                abstract=self._openalex_abstract(item.get("abstract_inverted_index")),
                doi=doi,
                citation_count=int(item.get("cited_by_count") or 0),
                publication_type="unknown",
                source="openalex",
                open_access=bool(open_access.get("is_oa")),
            )
            paper.pdf_url = pdf_url
            return paper
        except Exception as e:
            log.error(
                kv(
                    "prisma.parse_failed",
                    source="openalex",
                    error_type=type(e).__name__,
                    error=str(e),
                )
            )
            return None


    @staticmethod
    def _openalex_abstract(inverted: Optional[Dict]) -> str:
        """Reconstruct plain text from OpenAlex's inverted abstract index."""
        if not isinstance(inverted, dict):
            return ""
        positions: list[tuple[int, str]] = []
        for word, indexes in inverted.items():
            for position in indexes or []:
                positions.append((int(position), word))
        positions.sort()
        return " ".join(word for _, word in positions)


    def search_arxiv(self, queries: List[str]) -> List[PaperCandidate]:
        """Search arXiv API."""
        base_url = "http://export.arxiv.org/api/query"
        all_papers = []
        
        for query in queries:
            try:
                params = {
                    'search_query': f'all:{query}',
                    'start': 0,
                    'max_results': min(100, self.max_papers),
                    'sortBy': 'relevance'
                }
                
                response = requests.get(base_url, params=params, timeout=30)
                
                if response.status_code == 200:
                    # Parse XML response
                    import xml.etree.ElementTree as ET
                    root = ET.fromstring(response.content)
                    
                    # Namespace handling
                    ns = {'atom': 'http://www.w3.org/2005/Atom'}
                    
                    for entry in root.findall('atom:entry', ns):
                        paper = self._parse_arxiv_entry(entry, ns)
                        if paper:
                            all_papers.append(paper)
                
                # Be nice to the API
                time.sleep(3)
            
            except Exception as e:
                log.error(
                    kv(
                        "prisma.query_failed",
                        source="arxiv",
                        query=query,
                        error_type=type(e).__name__,
                        error=str(e),
                    )
                )
        
        return all_papers
    
    
    def _parse_arxiv_entry(self, entry, ns) -> Optional[PaperCandidate]:
        """Parse arXiv XML entry into PaperCandidate."""
        try:
            title_elem = entry.find('atom:title', ns)
            title = title_elem.text.strip() if title_elem is not None and title_elem.text else 'Untitled'
            summary_elem = entry.find('atom:summary', ns)
            abstract = summary_elem.text.strip() if summary_elem is not None and summary_elem.text else ''
            
            # Extract arXiv ID
            arxiv_id = entry.find('atom:id', ns).text.split('/abs/')[-1]
            
            # Extract authors
            authors = [author.find('atom:name', ns).text 
                      for author in entry.findall('atom:author', ns)]
            
            # Extract year from published date
            published = entry.find('atom:published', ns).text
            year = int(published[:4])
            
            # PDF URL
            pdf_url = f"https://arxiv.org/pdf/{arxiv_id}.pdf"
            
            paper = PaperCandidate(
                title=title,
                authors=authors,
                year=year,
                venue='arXiv',
                abstract=abstract or '',  # Handle None/empty
                arxiv_id=arxiv_id,
                citation_count=0,  # arXiv doesn't provide citations
                publication_type='preprint',
                source='arxiv',
                pdf_url=pdf_url,
                open_access=True
            )
            
            return paper
        
        except Exception as e:
            log.error(
                kv(
                    "prisma.arxiv_parse_failed",
                    error_type=type(e).__name__,
                    error=str(e),
                )
            )
            return None
    
    
    def search_dblp(self, queries: List[str]) -> List[PaperCandidate]:
        """Search DBLP (computer science bibliography)."""
        # DBLP API implementation
        # For now, return empty (can be implemented later)
        log.info(kv("prisma.source_unsupported", source="dblp"))
        return []


    def search_sciencedirect(self, queries: List[str]) -> List[PaperCandidate]:
        """
        Search Elsevier content via the Scopus Search API.

        The ScienceDirect full-text search API (/content/search/sciencedirect)
        requires an institutional subscription and returns 401 with a free
        developer key.  The Scopus Search API (/content/search/scopus) is
        accessible with the same free key and returns identical bibliographic
        metadata (title, authors, year, venue, DOI, citation count, OA flag).

        Requires ELSEVIER_API_KEY in environment (or .env).
        API docs: https://dev.elsevier.com/documentation/ScopusSearchAPI.wadl

        Rate limits (free tier): 9 req/s, 20 000 req/week.
        """
        api_key = os.getenv("ELSEVIER_API_KEY", "").strip()
        if not api_key:
            log.warning(
                kv(
                    "prisma.elsevier_skipped",
                    reason="ELSEVIER_API_KEY not set",
                    hint="Set ELSEVIER_API_KEY in .env to enable this source.",
                )
            )
            return []

        base_url = "https://api.elsevier.com/content/search/scopus"
        headers = {
            "X-ELS-APIKey": api_key,
            "Accept": "application/json",
        }
        inst_token = os.getenv("ELSEVIER_INST_TOKEN", "").strip()
        if inst_token:
            headers["X-ELS-Insttoken"] = inst_token

        all_papers: List[PaperCandidate] = []
        seen_dois: set = set()
        seen_eids: set = set()

        for query in queries:
            start = 0
            per_page = 100
            fetched_this_query = 0
            max_per_query = min(100, self.max_papers)

            while fetched_this_query < max_per_query:
                params = {
                    "query": query,
                    "count": per_page,
                    "start": start,
                    "date": f"{self.min_year}-{datetime.now().year}",
                    "sort": "citedby-count",
                }

                try:
                    response = requests.get(
                        base_url, headers=headers, params=params, timeout=30
                    )

                    if response.status_code == 401:
                        log.error(
                            kv(
                                "prisma.elsevier_invalid_key",
                                hint="Get a free key at https://dev.elsevier.com/apikey/manage",
                            )
                        )
                        return all_papers

                    if response.status_code == 429:
                        log.warning(kv("prisma.rate_limited", source="elsevier", wait_seconds=60))
                        time.sleep(60)
                        continue

                    if response.status_code != 200:
                        log.error(
                            kv(
                                "prisma.elsevier_http_error",
                                status_code=response.status_code,
                                body=response.text[:200],
                            )
                        )
                        break

                    data = response.json()
                    results_container = data.get("search-results") or {}
                    entries = results_container.get("entry", [])

                    if not entries:
                        break

                    for entry in entries:
                        paper = self._parse_sciencedirect_paper(entry)
                        if paper is None:
                            continue
                        # Deduplicate by DOI then by Scopus EID
                        eid = (entry.get("eid") or "").strip()
                        if paper.doi and paper.doi in seen_dois:
                            continue
                        if eid and eid in seen_eids:
                            continue
                        if paper.doi:
                            seen_dois.add(paper.doi)
                        if eid:
                            seen_eids.add(eid)
                        all_papers.append(paper)
                        fetched_this_query += 1

                    total_results_str = results_container.get("opensearch:totalResults", "0")
                    try:
                        total_results = int(total_results_str)
                    except (ValueError, TypeError):
                        total_results = 0

                    start += len(entries)
                    if start >= total_results or len(entries) < per_page:
                        break

                    time.sleep(0.5)

                except requests.exceptions.Timeout:
                    log.warning(
                        kv(
                            "prisma.scopus_timeout",
                            query=query[:60],
                        )
                    )
                    break
                except Exception as exc:
                    log.error(
                    kv(
                        "prisma.scopus_failed",
                        error_type=type(exc).__name__,
                        error=str(exc),
                    )
                )
                    break

            time.sleep(1)

        log.info(kv("prisma.scopus_results", records=len(all_papers)))
        return all_papers


    def _parse_sciencedirect_paper(self, entry: Dict) -> Optional[PaperCandidate]:
        """
        Parse a single Scopus search-results entry into a PaperCandidate.

        Scopus field reference:
          dc:title, dc:creator, prism:publicationName, prism:coverDate,
          prism:doi, citedby-count, openaccess, openaccessFlag,
          eid, pii, subtypeDescription, prism:aggregationType
        """
        try:
            title = (
                entry.get("dc:title")
                or entry.get("title")
                or "Untitled"
            ).strip()

            # dc:creator is a single string "Last F." (first author only in Scopus search)
            raw_creator = entry.get("dc:creator") or entry.get("authors") or ""
            if isinstance(raw_creator, str) and raw_creator:
                authors = [a.strip() for a in raw_creator.split(";") if a.strip()]
            elif isinstance(raw_creator, list):
                authors = [str(a).strip() for a in raw_creator if str(a).strip()]
            else:
                authors = ["Unknown"]

            # Year from prism:coverDate (YYYY-MM-DD)
            cover_date = entry.get("prism:coverDate") or entry.get("coverDate") or ""
            year = 0
            if cover_date:
                m = re.match(r"(\d{4})", str(cover_date))
                if m:
                    year = int(m.group(1))

            venue = (
                entry.get("prism:publicationName")
                or entry.get("publicationName")
                or "Scopus"
            ).strip()

            # Scopus search API does not return abstracts inline;
            # dc:description is empty. Leave blank — screening uses title+venue.
            abstract = (
                entry.get("dc:description")
                or entry.get("description")
                or ""
            ).strip()

            doi = (
                entry.get("prism:doi")
                or entry.get("doi")
                or None
            )
            if doi:
                doi = doi.strip()

            citation_count_raw = (
                entry.get("citedby-count")
                or entry.get("citedByCount")
                or 0
            )
            try:
                citation_count = int(citation_count_raw)
            except (ValueError, TypeError):
                citation_count = 0

            # Open access: Scopus uses integer "1"/"0" or boolean openaccessFlag
            oa_raw = entry.get("openaccess") or entry.get("openaccessFlag") or "0"
            open_access = str(oa_raw).lower() in ("true", "1", "yes")

            # Publication type from Scopus subtypeDescription
            subtype = (entry.get("subtypeDescription") or "").lower()
            if "review" in subtype:
                pub_type = "review"
            elif "conference" in subtype:
                pub_type = "conference"
            elif "article" in subtype or "journal" in (entry.get("prism:aggregationType") or "").lower():
                pub_type = "journal"
            else:
                pub_type = "journal"  # Scopus is predominantly journal content

            # PDF URL for open-access articles via Elsevier API
            pdf_url: Optional[str] = None
            pii = (entry.get("pii") or "").strip()
            if open_access and doi:
                pdf_url = f"https://api.elsevier.com/content/article/doi/{doi}?httpAccept=application/pdf"
            elif pii:
                pdf_url = f"https://www.sciencedirect.com/science/article/pii/{pii}"

            if year == 0:
                return None

            return PaperCandidate(
                title=title,
                authors=authors,
                year=year,
                venue=venue,
                abstract=abstract,
                doi=doi,
                citation_count=citation_count,
                publication_type=pub_type,
                source="sciencedirect",
                pdf_url=pdf_url,
                open_access=open_access,
            )

        except Exception as exc:
            log.error(
                kv(
                    "prisma.scopus_parse_failed",
                    error_type=type(exc).__name__,
                    error=str(exc),
                )
            )
            return None
    
    
    # ========== STAGE 2: SCREENING ==========
    
    def screening_stage(self, papers: List[PaperCandidate]) -> List[PaperCandidate]:
        """
        PRISMA Stage 2: Screen titles and abstracts.
        """
        log.info(kv("prisma.stage", stage="screening"))
        
        log.info(kv("prisma.screening_input", records=len(papers)))
        
        # Step 2.1: Remove duplicates
        deduplicated = self.remove_duplicates(papers)
        n_duplicates = len(papers) - len(deduplicated)
        log.info(kv("prisma.duplicates_removed", count=n_duplicates))
        self.prisma_log.duplicates_removed = n_duplicates
        self.prisma_log.records_screened = len(deduplicated)
        
        # Step 2.2: Title/Abstract screening
        log.info(kv("prisma.abstract_screening", records=len(deduplicated)))
        screened = []
        excluded_abstract = []
        
        for i, paper in enumerate(deduplicated, 1):
            if i % 10 == 0:
                log.debug(kv("prisma.screening_progress", index=i, total=len(deduplicated)))
            
            decision, reason = self.screen_title_abstract(paper)
            
            if decision == "include":
                paper.screening_status = "passed"
                screened.append(paper)
                log.info(
                    kv(
                        "prisma.screen_included",
                        index=i,
                        title=paper.title[:60],
                    )
                )
            else:
                paper.screening_status = "excluded_abstract"
                paper.exclusion_reason = reason
                paper.exclusion_stage = "screening"
                paper.status = "excluded"
                excluded_abstract.append(paper)
                log.info(
                    kv(
                        "prisma.screen_excluded",
                        index=i,
                        title=paper.title[:60],
                        reason=reason,
                    )
                )
        
        log.info(
            kv(
                "prisma.screening_results",
                passed=len(screened),
                excluded=len(excluded_abstract),
            )
        )
        
        # Show summary of exclusion reasons
        if excluded_abstract:
            for paper in excluded_abstract[:5]:  # Show first 5
                log.debug(
                    kv(
                        "prisma.exclusion_summary",
                        title=paper.title[:50],
                        reason=paper.exclusion_reason,
                    )
                )
            if len(excluded_abstract) > 5:
                log.debug(
                    kv(
                        "prisma.exclusion_summary_more",
                        remaining=len(excluded_abstract) - 5,
                    )
                )
        
        self.prisma_log.excluded_abstract = excluded_abstract
        
        return screened
    
    
    def remove_duplicates(self, papers: List[PaperCandidate]) -> List[PaperCandidate]:
        """Remove duplicate papers based on DOI, arXiv ID, or title similarity."""
        seen_dois = set()
        seen_arxiv = set()
        seen_titles = set()
        unique_papers = []
        
        for paper in papers:
            # Check DOI
            if paper.doi and paper.doi in seen_dois:
                continue
            
            # Check arXiv ID
            if paper.arxiv_id and paper.arxiv_id in seen_arxiv:
                continue
            
            # Check title (normalized)
            title_normalized = re.sub(r'[^a-z0-9]', '', paper.title.lower())
            if title_normalized in seen_titles:
                continue
            
            # Add to unique set
            if paper.doi:
                seen_dois.add(paper.doi)
            if paper.arxiv_id:
                seen_arxiv.add(paper.arxiv_id)
            seen_titles.add(title_normalized)
            
            unique_papers.append(paper)
        
        return unique_papers
    
    
    def _load_screening_prompt(self) -> str:
        """Load and cache the screening system prompt (called once per screening stage)."""
        if not hasattr(self, '_screening_prompt_cache'):
            prompt_path = Path("prompts/paper_screening.system.txt")
            with open(prompt_path, 'r', encoding='utf-8') as f:
                template = f.read()
            # paper_screening.system.txt has no format placeholders — append contract context
            context = (
                f"\n\nResearch Theme: {self.contract.get('global_theme', '')}\n"
                f"In Scope:\n"
                + '\n'.join('- ' + item for item in self.contract.get('in_scope', [])[:5])
                + f"\nOut of Scope:\n"
                + '\n'.join('- ' + item for item in self.contract.get('out_of_scope', [])[:5])
            )
            self._screening_prompt_cache = template + context
        return self._screening_prompt_cache

    def screen_title_abstract(self, paper: PaperCandidate) -> Tuple[str, str]:
        """
        Screen paper based on title and abstract using LLM.
        Returns: (decision, reason)
        """
        import json as _json
        from src.llm_client import LLMClient

        system_prompt = self._load_screening_prompt()

        abstract_preview = (
            (paper.abstract[:300] + "...") if paper.abstract and len(paper.abstract) > 300
            else (paper.abstract or "[No abstract available]")
        )

        user_prompt = f"""Title: {paper.title}

Abstract: {abstract_preview}

Venue: {paper.venue}
Year: {paper.year}

Return a JSON decision object."""

        try:
            client = LLMClient(timeout=30)
            response = client.call(system_prompt, user_prompt)
            if response.startswith("__LLM_FAILURE__"):
                raise RuntimeError(response)
            response = response.strip()

            # The prompt requests JSON; parse it
            try:
                obj = _json.loads(response)
                decision = str(obj.get("decision", "")).lower()
                reasons = obj.get("reasons", [])
                reason_str = "; ".join(reasons) if isinstance(reasons, list) else str(reasons)
                if decision == "include":
                    return ("include", "")
                elif decision == "uncertain":
                    # Be conservative: include uncertain papers
                    return ("include", "")
                else:
                    return ("exclude", reason_str or "Not relevant to research theme")
            except (_json.JSONDecodeError, AttributeError):
                # Fallback: plain-text heuristic
                lower = response.lower()
                if lower.startswith("include") or '"decision": "include"' in lower:
                    return ("include", "")
                reason = response.replace("EXCLUDE:", "").replace("EXCLUDE", "").strip()
                return ("exclude", reason or "Not relevant to research theme")

        except Exception as e:
            log.warning(
                kv(
                    "prisma.screening_failed",
                    title=paper.title[:50],
                    error_type=type(e).__name__,
                    error=str(e),
                )
            )
            return ("include", "LLM screening unavailable")
    
    
    # ========== STAGE 3: ELIGIBILITY ==========
    
    def eligibility_stage(self, papers: List[PaperCandidate]) -> List[PaperCandidate]:
        """
        PRISMA Stage 3: Assess eligibility with quality criteria.
        """
        log.info(kv("prisma.stage", stage="eligibility"))
        
        log.info(kv("prisma.quality_assessment", papers=len(papers)))
        
        eligible = []
        excluded_full_text = []
        
        for paper in papers:
            # Check quality criteria
            quality_passed, reason = self.check_quality_criteria(paper)
            
            if not quality_passed:
                paper.exclusion_reason = reason
                paper.exclusion_stage = "eligibility_quality"
                paper.status = "excluded"
                excluded_full_text.append(paper)
                continue
            
            # Check inclusion/exclusion criteria
            criteria_passed, reason = self.check_inclusion_criteria(paper)
            
            if criteria_passed:
                paper.eligibility_status = "eligible"
                paper.status = "approved"  # Ready for download
                eligible.append(paper)
            else:
                paper.exclusion_reason = reason
                paper.exclusion_stage = "eligibility_criteria"
                paper.status = "excluded"
                excluded_full_text.append(paper)
        
        log.info(
            kv(
                "prisma.eligibility_results",
                eligible=len(eligible),
                excluded=len(excluded_full_text),
            )
        )
        
        # Log exclusion reasons
        self.log_exclusion_reasons(excluded_full_text)
        self.prisma_log.excluded_full_text = excluded_full_text
        self.prisma_log.full_text_assessed = len(papers)
        
        return eligible
    
    
    def check_quality_criteria(self, paper: PaperCandidate) -> Tuple[bool, str]:
        """
        Check quality criteria: venue whitelist, citations, year, peer review.
        Returns: (passed, reason)
        """
        # Year filter
        if paper.year < self.min_year:
            return (False, f"Year ({paper.year}) before {self.min_year}")
        
        # Citation filter (with exception for very recent papers)
        current_year = datetime.now().year
        if paper.year < current_year - 1 and paper.citation_count < self.min_citations:
            return (False, f"Insufficient citations ({paper.citation_count} < {self.min_citations})")
        
        # Venue whitelist check
        if self.require_whitelist:
            if not self.venue_whitelist.is_whitelisted(paper.venue):
                # Exception for highly cited arXiv preprints
                if paper.source == 'arxiv' and paper.citation_count >= 50:
                    return (True, "")  # Highly cited preprint
                return (False, f"Venue not whitelisted: {paper.venue}")
        
        # Check for predatory publishers
        if self.venue_whitelist.is_predatory(paper.venue):
            return (False, f"Predatory publisher detected: {paper.venue}")
        
        # Publication type filter
        if paper.publication_type in ['workshop', 'poster', 'abstract']:
            return (False, f"Publication type: {paper.publication_type}")
        
        return (True, "")
    
    
    def check_inclusion_criteria(self, paper: PaperCandidate) -> Tuple[bool, str]:
        """
        Check against thematic contract inclusion/exclusion criteria.
        Returns: (included, reason)
        """
        text = f"{paper.title} {paper.abstract}".lower()
        
        # Check for out-of-scope terms (strict)
        for oos in self.contract.get('out_of_scope', []):
            if len(oos) > 5 and oos.lower() in text:
                return (False, f"Out-of-scope: {oos}")
        
        # Check for in-scope terms (need multiple matches)
        in_scope = self.contract.get('in_scope', [])
        matches = 0
        for term in in_scope:
            if len(term) > 3:
                # Split compound terms and check for keywords
                keywords = [w.lower() for w in term.split() if len(w) > 3]
                if any(kw in text for kw in keywords):
                    matches += 1
        
        # Require at least 2 in-scope matches
        if matches < 2:
            return (False, "Insufficient relevance to research scope")
        
        return (True, "")
    
    
    def log_exclusion_reasons(self, excluded_papers: List[PaperCandidate]):
        """Summarize and log exclusion reasons."""
        reason_counts = {}
        for paper in excluded_papers:
            reason = paper.exclusion_reason[:50]  # Truncate long reasons
            reason_counts[reason] = reason_counts.get(reason, 0) + 1
        
        if reason_counts:
            for reason, count in sorted(reason_counts.items(), key=lambda x: -x[1])[:5]:
                log.info(kv("prisma.exclusion_reason", reason=reason, count=count))
    
    
    # ========== STAGE 4: INCLUSION ==========
    
    def inclusion_stage(self, papers: List[PaperCandidate]) -> List[PaperCandidate]:
        """
        PRISMA Stage 4: Download approved papers.
        """
        log.info(kv("prisma.stage", stage="inclusion"))
        
        log.info(kv("prisma.downloading", papers=len(papers)))
        
        included = []
        failed = []
        
        for i, paper in enumerate(papers, 1):
            if paper.status == "approved":
                success = self.download_paper(paper)
                
                if success:
                    paper.status = "included"
                    included.append(paper)
                    log.info(
                        kv(
                            "prisma.downloaded",
                            index=i,
                            total=len(papers),
                            title=paper.title[:60],
                        )
                    )
                else:
                    paper.status = "excluded"
                    paper.exclusion_reason = "PDF download failed"
                    failed.append(paper)
                    log.warning(
                        kv(
                            "prisma.download_failed",
                            index=i,
                            total=len(papers),
                            title=paper.title[:60],
                        )
                    )
        
        log.info(kv("prisma.inclusion_results", included=len(included)))
        if failed:
            log.warning(kv("prisma.download_failures", count=len(failed)))
        
        self.prisma_log.total_included = len(included)
        self.prisma_log.included_papers = included
        self.prisma_log.failed_downloads = failed
        
        return included
    
    
    def download_paper(self, paper: PaperCandidate) -> bool:
        """
        Download PDF for a paper.
        Returns: success boolean
        """
        if not paper.pdf_url:
            # Try to construct URL from known identifiers
            if paper.arxiv_id:
                paper.pdf_url = f"https://arxiv.org/pdf/{paper.arxiv_id}.pdf"
            else:
                return False

        if not paper.pdf_url:
            return False

        try:
            # Create safe filename
            safe_title = re.sub(r'[^\w\s-]', '', paper.title)[:100]
            safe_title = re.sub(r'[-\s]+', '_', safe_title)
            filename = f"{safe_title}_{paper.year}.pdf"

            output_path = Path("papers") / filename
            output_path.parent.mkdir(parents=True, exist_ok=True)

            # Build request headers — Elsevier requires API key for PDF downloads
            headers: Dict[str, str] = {}
            if paper.source == "sciencedirect":
                api_key = os.getenv("ELSEVIER_API_KEY", "").strip()
                if api_key:
                    headers["X-ELS-APIKey"] = api_key
                    headers["Accept"] = "application/pdf"
                inst_token = os.getenv("ELSEVIER_INST_TOKEN", "").strip()
                if inst_token:
                    headers["X-ELS-Insttoken"] = inst_token

            response = requests.get(
                paper.pdf_url, headers=headers, timeout=60, stream=True
            )

            if response.status_code == 200:
                # Verify we actually got a PDF (not an HTML error page)
                content_type = response.headers.get("Content-Type", "")
                if "html" in content_type and paper.source == "sciencedirect":
                    # Elsevier returned an HTML page — article is paywalled
                    log.warning(
                        kv(
                            "prisma.sciencedirect_paywalled",
                            title=paper.title[:50],
                        )
                    )
                    return False

                with open(output_path, 'wb') as f:
                    for chunk in response.iter_content(chunk_size=8192):
                        f.write(chunk)

                paper.pdf_path = str(output_path)
                return True

            elif response.status_code == 403 and paper.source == "sciencedirect":
                log.warning(
                    kv(
                        "prisma.sciencedirect_denied",
                        title=paper.title[:50],
                        hint="Check institutional access or the ELSEVIER_API_KEY.",
                    )
                )

        except Exception as e:
            log.error(
                kv(
                    "prisma.download_error",
                    title=paper.title[:50],
                    error_type=type(e).__name__,
                    error=str(e),
                )
            )

        return False
    
    
    # ========== PRISMA REPORTING ==========
    
    def save_candidates(self, papers: List[PaperCandidate], output_file: str):
        """Save paper candidates to JSON for review."""
        data = {
            "search_metadata": {
                "theme": self.contract.get('global_theme', ''),
                "search_date": self.prisma_log.search_date,
                "queries_used": self.prisma_log.queries,
                "databases": self.sources,
                "total_identified": self.prisma_log.total_identified,
                "duplicates_removed": self.prisma_log.duplicates_removed,
                "screened": self.prisma_log.records_screened,
                "eligible": len(papers)
            },
            "candidates": [paper.to_dict() for paper in papers]
        }
        
        Path(output_file).parent.mkdir(parents=True, exist_ok=True)
        with open(output_file, 'w', encoding='utf-8') as f:
            json.dump(data, f, indent=2)
        
        log.info(kv("prisma.candidates_saved", path=output_file))
    
    
    def generate_prisma_report(self) -> Dict:
        """
        Generate comprehensive PRISMA report.
        Returns report dictionary and saves artifacts.
        """
        log.info(kv("prisma.report.start"))
        
        report = {
            "identification": {
                "total_records": self.prisma_log.total_identified,
                "by_source": self.prisma_log.source_results,
                "search_date": self.prisma_log.search_date,
                "queries": self.prisma_log.queries
            },
            "screening": {
                "duplicates_removed": self.prisma_log.duplicates_removed,
                "records_screened": self.prisma_log.records_screened,
                "excluded_abstract": len(self.prisma_log.excluded_abstract),
                "exclusions_with_reasons": [
                    {
                        "title": paper.title,
                        "reason": paper.exclusion_reason,
                        "venue": paper.venue,
                        "year": paper.year
                    }
                    for paper in self.prisma_log.excluded_abstract
                ]
            },
            "eligibility": {
                "full_text_assessed": self.prisma_log.full_text_assessed,
                "excluded_full_text": len(self.prisma_log.excluded_full_text),
                "exclusions_with_reasons": [
                    {
                        "title": paper.title,
                        "reason": paper.exclusion_reason,
                        "venue": paper.venue,
                        "year": paper.year
                    }
                    for paper in self.prisma_log.excluded_full_text
                ]
            },
            "included": {
                "total_included": self.prisma_log.total_included
            }
        }
        
        # Generate flow diagram and include in report
        flow_diagram = self.generate_prisma_flow_diagram(report)
        report["flow_diagram"] = flow_diagram
        
        # Save detailed report with flow diagram included
        Path("artifacts/prisma").mkdir(parents=True, exist_ok=True)
        with open("artifacts/prisma/prisma_report.json", 'w', encoding='utf-8') as f:
            json.dump(report, f, indent=2)
        
        log.info(kv("prisma.report.saved", path="artifacts/prisma/prisma_report.json"))
        
        # Save excluded papers log
        self.save_excluded_papers()
        
        return report
    
    
    def generate_prisma_flow_diagram(self, report: Dict) -> str:
        """
        Generate PRISMA flow diagram in Mermaid format.
        Returns the diagram as a string.
        """
        n_identified = report['identification']['total_records']
        n_duplicates = report['screening']['duplicates_removed']
        n_screened = report['screening']['records_screened']
        n_excluded_screening = report['screening']['excluded_abstract']
        n_assessed = report['eligibility']['full_text_assessed']
        n_excluded_eligibility = report['eligibility']['excluded_full_text']
        n_included = report['included']['total_included']
        
        mermaid = f"""# PRISMA Flow Diagram

```mermaid
graph TD
    A[Identification<br/>Records identified: n={n_identified}] --> B[Duplicates removed: n={n_duplicates}]
    B --> C[Records screened<br/>n={n_screened}]
    C --> D[Records excluded<br/>n={n_excluded_screening}]
    C --> E[Full-text assessed<br/>n={n_assessed}]
    E --> F[Records excluded<br/>n={n_excluded_eligibility}]
    E --> G[Studies included<br/>n={n_included}]
    
    style A fill:#e1f5ff
    style C fill:#fff4e1
    style E fill:#ffe1f5
    style G fill:#e1ffe1
    style D fill:#ffe1e1
    style F fill:#ffe1e1
```

## Identification
- **Total records identified**: {n_identified}
- **Sources**: {', '.join(report['identification']['by_source'].keys())}
- **Search date**: {report['identification']['search_date'][:10]}

## Screening
- **Duplicates removed**: {n_duplicates}
- **Records screened**: {n_screened}
- **Excluded at screening**: {n_excluded_screening}

## Eligibility
- **Full-text assessed**: {n_assessed}
- **Excluded at eligibility**: {n_excluded_eligibility}

## Included
- **Studies included in review**: {n_included}
"""
        
        # Still save separate markdown file for convenience
        Path("artifacts/prisma").mkdir(parents=True, exist_ok=True)
        with open("artifacts/prisma/prisma_flow_diagram.md", 'w', encoding='utf-8') as f:
            f.write(mermaid)
        
        log.info(
            kv(
                "prisma.flow_diagram_saved",
                path="artifacts/prisma/prisma_flow_diagram.md",
            )
        )
        
        return mermaid
    
    
    def save_excluded_papers(self):
        """Save detailed log of excluded papers with reasons."""
        excluded_data = {
            "excluded_at_screening": [
                {
                    "title": p.title,
                    "venue": p.venue,
                    "year": p.year,
                    "reason": p.exclusion_reason
                }
                for p in self.prisma_log.excluded_abstract
            ],
            "excluded_at_eligibility": [
                {
                    "title": p.title,
                    "venue": p.venue,
                    "year": p.year,
                    "reason": p.exclusion_reason,
                    "citations": p.citation_count
                }
                for p in self.prisma_log.excluded_full_text
            ]
        }
        
        Path("artifacts/prisma").mkdir(parents=True, exist_ok=True)
        with open("artifacts/prisma/excluded_papers.json", 'w', encoding='utf-8') as f:
            json.dump(excluded_data, f, indent=2)
        
        log.info(
            kv(
                "prisma.excluded_log_saved",
                path="artifacts/prisma/excluded_papers.json",
            )
        )
