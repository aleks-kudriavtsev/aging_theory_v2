#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Scholarly Google Scholar scraper:
- queries the following review-only variants:
    "aging theory" review
    "ageing theory" review
    "theories of aging" review
    "longevity theory" review
- prioritizes quantity (runs until blocked / StopIteration)
- attempts to fill lite dict results by semantic scholar api
- deduplicates by DOI (using extract_doi) then by normalized title
- prints progress and logs failures
- saves results in JSON (list of ScholarlyRecord-like dicts)
"""

import argparse
import json
import os
import re
import sys
import time
import random
import string
from dataclasses import dataclass, asdict
from typing import Dict, Iterable, List, Mapping, Any, Optional, Set, Union

import requests
from scholarly import scholarly, ProxyGenerator

# --- Configuration: queries you asked for ---
QUERY_VARIANTS = [
    '"aging theory" review',
    '"ageing theory" review',
    '"theories of aging" review',
    '"longevity theory" review',
]



# --- helpers (your existing doi extractor adapted) ---
def extract_doi(pub_url: Optional[str]) -> Optional[str]:
    if not pub_url:
        return None
    doi_pattern = r'10\.\d{4,9}/[-._;()/:A-Za-z0-9]+'
    match = re.search(doi_pattern, pub_url)
    if match:
        return match.group(0).lower()
    return None



def normalize_title(title: str) -> str:
    if not title:
        return ""
    t = title.lower().strip()
    # remove punctuation
    t = t.translate(str.maketrans("", "", string.punctuation))
    # collapse whitespace
    t = re.sub(r'\s+', ' ', t)
    return t

# --- dataclass to store records in your target format ---
@dataclass
class ScholarlyRecord:
    pmid: Optional[str]
    title: str
    abstract: str
    publication_types: List[str]
    authors: List[str]
    journal: Optional[str]
    publication_year: Optional[str]
    doi: Optional[str]
    fulltext_links: Optional[Dict[str, str]]
    sources: List[str]

    @classmethod
    def from_scholarly(cls, payload: Mapping[str, Any]) -> "ScholarlyRecord":
        # payload may be dict or object-like; convert to dict-like access
        if hasattr(payload, "get"):
            p = payload
        else:
            # fallback: try to turn into dict
            p = dict(payload)
        bib = p.get("bib", {}) or {}
        abstract = (bib.get("abstract") or "").strip()
        # some scholarly versions use 'author' list in bib, some use 'author' string
        authors = bib.get("author") or bib.get("author_names") or []
        if isinstance(authors, str):
            authors = [a.strip() for a in authors.split(",") if a.strip()]
        pub_year = bib.get("pub_year") or bib.get("year")
        pub_url = p.get("pub_url") or p.get("url")
        fulltext_links = {}
        pdf_url = p.get("eprint_url")
        if isinstance(pdf_url, str) and pdf_url.strip():
            fulltext_links["pdf"] = pdf_url.strip()
        doi = extract_doi(pub_url) or None

        journal = bib.get("journal") or bib.get("venue") or None
        if isinstance(journal, str):
            journal = journal.strip() or None

        return cls(
            pmid=None,
            title=(bib.get("title") or "").strip(),
            abstract=abstract,
            publication_types=["review"] if "review" in (bib.get("title") or "").lower() else ["journal-article"],
            authors=authors,
            journal=journal,
            publication_year=str(pub_year).strip() if pub_year else None,
            doi=doi,
            fulltext_links=fulltext_links or None,
            sources=["scholarly"],
        )

# --- utility: ensure directory exists ---
def ensure_directory(path: str) -> None:
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)


# Crossref's polite public API URL for works
CROSSREF_API_URL = "https://api.crossref.org/works"

def query_crossref_by_title(title: str) -> Optional[Dict]:
    """
    Searches Crossref by title and returns the best matching item's metadata.
    """
    params = {
        "query.title": title,
        "rows": 1,
        # IMPORTANT: Use an email for polite identification (replace with your own)
        "mailto": "your_email@example.com", 
    }
    
    # Use a small, stable delay (Crossref is generous, but still be polite)
    time.sleep(random.uniform(0.5, 1.5))
    
    try:
        response = requests.get(CROSSREF_API_URL, params=params, timeout=15)
        response.raise_for_status()
        
        data = response.json()
        items = data.get('message', {}).get('items', [])
        
        if not items:
            return None
            
        # Crossref results are usually highly reliable for the first item
        return items[0]
        
    except requests.exceptions.RequestException as e:
        # Crossref errors are rare, but handle them gracefully
        print(f"    -> Crossref API request failed: {e}")
        return None

def enrich_with_crossref(record: 'ScholarlyRecord') -> bool:
    """
    Attempts to fetch missing DOI and abstract using the Crossref API.
    Updates the record in-place.
    """
        
    if not record.title:
        return False

    print(f"    -> Enriching via Crossref: {record.title[:60]}...")
    
    # 1. Search Crossref by Title
    crossref_data = query_crossref_by_title(record.title)
    
    if not crossref_data:
        # No match found on Crossref
        return False
        
    updated = False

    # 2. Update DOI (Problem 1)
    if not record.doi and crossref_data.get('DOI'):
        record.doi = crossref_data['DOI'].lower()
        updated = True

    # 3. Update Abstract (Problem 2)
    # Crossref returns abstract as a list of strings or a single string
    abstract_raw = crossref_data.get('abstract')
    
    # Check if Crossref returned an abstract
    if abstract_raw:
        
        # Crossref abstracts often contain XML-like tags that need removal
        abstract_clean = re.sub(r'<[^>]*>', '', abstract_raw).strip() 
        
        if abstract_clean:
            # FIX: Abstract is incomplete by default, so we OVERWRITE 
            # if we find a clean abstract from Crossref.
            record.abstract = abstract_clean
            updated = True
            
            print(f"    -> Crossref Abstract ENRICHED (new length: {len(abstract_clean)}).")
        else:
            print("    -> Abstract was empty after cleaning (skipping).")
    return updated

# --- main fetch logic ---
def fetch_for_query(
    query: str,
    dedupe_dois: Set[str],
    dedupe_titles: Set[str],
    all_records: List[ScholarlyRecord], # MODIFIED: Accepts the master list
    output_path: str,    
    max_per_query: Optional[int] = None,
    delay_min: float = 1.0,
    delay_max: float = 4.0,
):
    """
    Iterate over search_pubs(query) until StopIteration or repeated failures.
    Deduping is performed externally using dedupe_dois and dedupe_titles.
    """
    fetched = 0
    collected_this_run = 0
    consecutive_errors = 0
    max_consecutive_errors = 6  # stop if too many errors in a row (likely blocked)
    it = scholarly.search_pubs(query)

    print(f"Starting query: {query!r}")
    start_t = time.time()

    while True:
        if max_per_query is not None and fetched >= max_per_query:
            print(f"Reached per-query limit {max_per_query}. Stopping query.")
            break

        try:
            pub_lite = next(it)
        except StopIteration:
            print("No more results from search generator (StopIteration).")
            break
        except Exception as e:
            print(f"Error pulling next item from search generator: {e}")
            consecutive_errors += 1
            if consecutive_errors >= max_consecutive_errors:
                print("Too many consecutive errors fetching search results — stopping this query.")
                break
            backoff = min(60, 2 ** consecutive_errors)
            print(f"Sleeping for {backoff:.1f}s before retrying generator...")
            time.sleep(backoff)
            continue

        # Reset consecutive_errors on success
        consecutive_errors = 0
        fetched += 1

        title_preview = ""
        try:
            title_preview = pub_lite.get("bib", {}).get("title") if isinstance(pub_lite, dict) else getattr(pub_lite, "bib", {}).get("title", "")
        except Exception:
            title_preview = "<unknown title>"

        print(f"[{query}] Fetched #{fetched}: {title_preview}")

        pub_full = pub_lite
        

        # At this point pub_full contains either a full object (usually dict) or a Publication-like object
        # Convert to ScholarlyRecord and dedupe by doi/title
        try:
            # convert to dict where necessary
            if hasattr(pub_full, "get"):
                payload_dict = pub_full
            else:
                # best-effort: try to get a dict representation
                try:
                    payload_dict = dict(pub_full)
                except Exception:
                    payload_dict = {}
                    print("    -> Warning: cannot coerce pub_full to dict; skipping.")
                    continue

            # extract doi: try pub_url, eprint_url and redirects
            doi = extract_doi(payload_dict.get("pub_url") or payload_dict.get("url"))
            if not doi:
                # try eprint_url
                doi = extract_doi(payload_dict.get("eprint_url"))

            title_raw = (payload_dict.get("bib", {}) or {}).get("title") or ""
            normalized = normalize_title(title_raw)

            # dedupe: by DOI if available, otherwise by title
            already_seen = False
            if doi:
                if doi in dedupe_dois:
                    already_seen = True
                else:
                    dedupe_dois.add(doi)
            else:
                if normalized in dedupe_titles:
                    already_seen = True
                else:
                    dedupe_titles.add(normalized)

            if already_seen:
                print("    -> Duplicate detected (skipping).")
                continue

            record = ScholarlyRecord.from_scholarly(payload_dict)
            # if DOI still None, set from our extraction attempt
            if not record.doi and doi:
                record.doi = doi
            enrich_with_crossref(record)
            all_records.append(record) 
            collected_this_run += 1

        except Exception as e:
            print(f"    -> Error converting/finalizing record: {e}")
            continue

        # print progress summary occasionally
        if fetched % 10 == 0:
            elapsed = time.time() - start_t
            print(f"Progress for [{query}]: fetched={fetched}, collected={len(all_records)}, elapsed={elapsed:.0f}s")
            # --- ADDED SAVE LOGIC ---
            ensure_directory(output_path)
            with open(output_path, "w", encoding="utf-8") as fh:
                json.dump([asdict(r) for r in all_records], fh, ensure_ascii=False, indent=2)
            print(f"    -> Checkpoint saved to {output_path}")            
        # Sleep a bit between iteration loop to be polite (randomized)

        sleep_duration = random.uniform(delay_min, delay_max)
        time.sleep(sleep_duration)        
    total_elapsed = time.time() - start_t
    print(f"Finished query: {query!r}. fetched={fetched}, filled={filled}, collected={len(all_records)}, elapsed={total_elapsed:.1f}s")


# --- coordinator to run all queries and manage dedupe sets ---
def collect_all(
    queries: Iterable[str],
    output_path: str,
    max_per_query: Optional[int] = None,
    delay_min: float = 2.0,
    delay_max: float = 6.0,
):
    dedupe_dois: Set[str] = set()
    dedupe_titles: Set[str] = set()
    all_records: List[ScholarlyRecord] = []
    total_queries = 0

    for q in queries:
        total_queries += 1
        print("=" * 80)
        print(f"QUERY [{total_queries}/{len(queries)}]: {q}")
        
        fetch_for_query(
            q,
            dedupe_dois,
            dedupe_titles,
            all_records,
            output_path,
            max_per_query=max_per_query,
            delay_min=delay_min,
            delay_max=delay_max,
        )
                
        # The fetch_for_query function handles all appending and saving.
        
        cooldown = random.uniform(5.0, 15.0)
        print(f"Cooldown for {cooldown:.1f}s before next query...")
        time.sleep(cooldown)        

    return all_records

def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", default="data/pipeline/start_reviews_scholarly.json")
    parser.add_argument("--max-per-query", type=int, default=None, help="Optional hard limit per query (leave empty to run until blocked/StopIteration).")
    parser.add_argument("--delay-min", type=float, default=2.0, help="Minimum delay before fill requests (seconds).")
    parser.add_argument("--delay-max", type=float, default=6.0, help="Maximum delay before fill requests (seconds).")
    args = parser.parse_args(argv)

    print("--- Starting Scholarly Search ---")

    records = []
    try:
        records = collect_all(
            QUERY_VARIANTS,
            args.output,
            max_per_query=args.max_per_query,
            delay_min=args.delay_min,
            delay_max=args.delay_max,
        )
    except KeyboardInterrupt:
        print("Interrupted by user.")
        return 0

    except Exception as e:
        print(f"Unhandled exception during collection: {e}", file=sys.stderr)
        # try to save whatever we have
        ensure_directory(args.output)
        with open(args.output, "w", encoding="utf-8") as fh:
            json.dump([asdict(r) for r in records], fh, ensure_ascii=False, indent=2)
        return 2

    # final save (already periodically checkpointed)
    ensure_directory(args.output)
    with open(args.output, "w", encoding="utf-8") as fh:
        json.dump([asdict(r) for r in records], fh, ensure_ascii=False, indent=2)

    print(f"\nSaved {len(records)} Google Scholar records to {args.output}")
    print("Done.")
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
