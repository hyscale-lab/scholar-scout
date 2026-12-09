#!/usr/bin/env python3
"""One-time import of existing Conference Scout JSON outputs into PostgreSQL."""
import json
import logging
import os
import sys
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = PROJECT_ROOT / "src" / "conference_scout"
sys.path.insert(0, str(SRC_DIR))
load_dotenv(PROJECT_ROOT / ".env")

from database import PaperDatabase  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger(__name__)
DATA_DIR = PROJECT_ROOT / "data"


def read_json(filename: str) -> list[dict]:
    path = DATA_DIR / filename
    if not path.exists():
        logger.info("Skipping missing file: %s", path)
        return []
    with path.open(encoding="utf-8") as f:
        value = json.load(f)
    if not isinstance(value, list):
        raise ValueError(f"Expected a JSON list in {path}")
    return value


def main() -> None:
    if not os.getenv("DATABASE_URL", "").strip():
        raise RuntimeError("Set DATABASE_URL in .env before running this importer")

    db = PaperDatabase()
    db.initialize()

    enriched = read_json("papers_enriched.json")
    unenriched = read_json("papers_unenriched.json")
    legacy_classified = read_json("classified_papers.json")

    # Upsert metadata from both source files first, then restore known abstracts.
    source_papers = enriched + unenriched
    unique = {p.get("key"): p for p in source_papers if p.get("key")}
    db.upsert_discovered_papers(list(unique.values()))

    abstract_count = 0
    for paper in unique.values():
        abstract = paper.get("abstract")
        if abstract:
            db.mark_enrichment(paper["key"], abstract)
            abstract_count += 1
        else:
            # Existing no-abstract records are marked failed so they can be
            # retried after the normal seven-day cooldown.
            db.mark_enrichment(
                paper["key"], None, error="No abstract in imported legacy JSON"
            )

    classification_count = 0
    unmatched = 0
    for result in legacy_classified:
        title = result.get("paper_title", "")
        venue = result.get("conference", "")
        url = result.get("url", "")
        categories = result.get("category", [])
        if not title or not venue or not categories:
            unmatched += 1
            continue
        updated = db.mark_existing_classification(title, venue, url, categories)
        if updated:
            classification_count += updated
        else:
            unmatched += 1

    logger.info("Imported %d unique paper records", len(unique))
    logger.info("Restored %d existing abstracts", abstract_count)
    logger.info("Restored %d existing classifications; %d unmatched", classification_count, unmatched)
    logger.info("PostgreSQL counts: %s", db.get_paper_counts())


if __name__ == "__main__":
    main()
