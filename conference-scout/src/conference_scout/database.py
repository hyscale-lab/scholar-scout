"""PostgreSQL persistence for discovered papers and enrichment state.

Configure DATABASE_URL with a PostgreSQL connection string, e.g. the Supabase
pooler connection string. Never commit credentials to source control.
"""
from __future__ import annotations

import json
import logging
import os
from typing import Any

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

logger = logging.getLogger(__name__)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS papers (
    dblp_key TEXT PRIMARY KEY,
    mdate DATE,
    title TEXT NOT NULL,
    authors JSONB NOT NULL DEFAULT '[]'::jsonb,
    venue TEXT,
    ee TEXT,
    dblp_url TEXT,
    abstract TEXT,
    enrichment_status TEXT NOT NULL DEFAULT 'pending'
        CHECK (enrichment_status IN ('pending', 'completed', 'failed')),
    enrichment_attempts INTEGER NOT NULL DEFAULT 0,
    enrichment_last_attempt TIMESTAMPTZ,
    enrichment_error TEXT,
    classification JSONB,
    classification_status TEXT NOT NULL DEFAULT 'pending'
        CHECK (classification_status IN ('pending', 'completed', 'failed')),
    classification_last_attempt TIMESTAMPTZ,
    classification_error TEXT,
    raw_data JSONB NOT NULL DEFAULT '{}'::jsonb,
    first_seen_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_seen_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_papers_enrichment_pending
    ON papers (enrichment_status, enrichment_last_attempt);
CREATE INDEX IF NOT EXISTS idx_papers_classification_pending
    ON papers (classification_status);
CREATE INDEX IF NOT EXISTS idx_papers_mdate ON papers (mdate);
"""


class PaperDatabase:
    """Small persistence layer; each method owns a short-lived connection."""

    def __init__(self, database_url: str | None = None):
        self.database_url = database_url or os.getenv("DATABASE_URL", "").strip()
        if not self.database_url:
            raise RuntimeError(
                "DATABASE_URL is not set. Add your PostgreSQL connection string to .env."
            )

    def connect(self):
        return psycopg.connect(self.database_url, row_factory=dict_row, connect_timeout=15)

    def initialize(self) -> None:
        with self.connect() as conn:
            for statement in SCHEMA_SQL.split(";"):
                statement = statement.strip()
                if statement:
                    conn.execute(statement)
        logger.info("PostgreSQL schema is ready")

    def upsert_discovered_papers(self, papers: list[dict[str, Any]]) -> int:
        """Insert newly discovered papers; refresh metadata without erasing enrichment."""
        if not papers:
            return 0
        # Deduplicate the incoming batch too: PostgreSQL cannot update the same
        # ON CONFLICT target twice within one INSERT statement.
        unique_papers = {}
        for paper in papers:
            key = str(paper.get("key") or "").strip()
            if key:
                unique_papers[key] = paper

        rows = []
        for paper in unique_papers.values():
            key = str(paper.get("key") or "").strip()
            title = str(paper.get("title") or "").strip()
            if not key or not title:
                logger.warning("Skipping DBLP record without key/title: %r", paper)
                continue
            rows.append((
                key,
                paper.get("mdate") or None,
                title,
                Jsonb(paper.get("authors") or []),
                paper.get("venue") or "",
                paper.get("ee") or "",
                paper.get("dblp_url") or "",
                Jsonb(paper),
            ))
        if not rows:
            return 0

        sql = """
            INSERT INTO papers
                (dblp_key, mdate, title, authors, venue, ee, dblp_url, raw_data)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (dblp_key) DO UPDATE SET
                mdate = EXCLUDED.mdate,
                title = EXCLUDED.title,
                authors = EXCLUDED.authors,
                venue = EXCLUDED.venue,
                ee = EXCLUDED.ee,
                dblp_url = EXCLUDED.dblp_url,
                raw_data = papers.raw_data || EXCLUDED.raw_data,
                last_seen_at = NOW(),
                updated_at = NOW()
        """
        with self.connect() as conn:
            with conn.cursor() as cur:
                cur.executemany(sql, rows)
        return len(rows)

    def get_pending_enrichment(self, retry_after_days: int = 7) -> list[dict[str, Any]]:
        """Return papers needing an abstract, retrying failures after a cooldown."""
        sql = """
            SELECT dblp_key, raw_data
            FROM papers
            WHERE abstract IS NULL
              AND (
                enrichment_status = 'pending'
                OR (enrichment_status = 'failed'
                    AND enrichment_last_attempt < NOW() - (%s * INTERVAL '1 day'))
              )
            ORDER BY first_seen_at ASC
        """
        with self.connect() as conn:
            rows = conn.execute(sql, (retry_after_days,)).fetchall()
        result = []
        for row in rows:
            data = row["raw_data"] or {}
            if isinstance(data, str):
                data = json.loads(data)
            data["key"] = row["dblp_key"]
            result.append(data)
        return result

    def mark_enrichment(
        self, dblp_key: str, abstract: str | None, error: str | None = None
    ) -> None:
        status = "completed" if abstract else "failed"
        sql = """
            UPDATE papers
            SET abstract = COALESCE(%s, abstract),
                enrichment_status = %s,
                enrichment_attempts = enrichment_attempts + 1,
                enrichment_last_attempt = NOW(),
                enrichment_error = %s,
                updated_at = NOW()
            WHERE dblp_key = %s
        """
        with self.connect() as conn:
            conn.execute(sql, (abstract, status, error, dblp_key))

    def mark_existing_classification(
        self, title: str, venue: str, url: str, categories: list[str]
    ) -> int:
        """Attach a legacy classification result to its DBLP paper record."""
        sql = """
            UPDATE papers
            SET classification = %s,
                classification_status = 'completed',
                classification_last_attempt = NOW(),
                classification_error = NULL,
                updated_at = NOW()
            WHERE title = %s AND venue = %s
              AND (ee = %s OR (%s = '' AND COALESCE(ee, '') = ''))
        """
        with self.connect() as conn:
            cur = conn.execute(sql, (Jsonb(categories), title, venue, url, url))
            return cur.rowcount

    def get_pending_classification_keys(
        self, dblp_keys: list[str], retry_after_days: int = 7
    ) -> set[str]:
        """Return candidate DBLP keys that are pending or due for retry.

        Completed classifications are never returned, even if DBLP metadata or
        mdate was refreshed during extraction.
        """
        keys = list(dict.fromkeys(str(key) for key in dblp_keys if key))
        if not keys:
            return set()
        sql = """
            SELECT dblp_key
            FROM papers
            WHERE dblp_key = ANY(%s)
              AND (
                classification_status = 'pending'
                OR (classification_status = 'failed'
                    AND (classification_last_attempt IS NULL OR
                         classification_last_attempt < NOW() - (%s * INTERVAL '1 day')))
              )
        """
        with self.connect() as conn:
            rows = conn.execute(sql, (keys, retry_after_days)).fetchall()
        return {row['dblp_key'] for row in rows}

    def get_classifications(self, dblp_keys: list[str]) -> dict[str, list[str]]:
        """Fetch saved classifications for the supplied DBLP keys."""
        keys = list(dict.fromkeys(str(key) for key in dblp_keys if key))
        if not keys:
            return {}
        sql = """
            SELECT dblp_key, classification
            FROM papers
            WHERE dblp_key = ANY(%s)
              AND classification_status = 'completed'
        """
        with self.connect() as conn:
            rows = conn.execute(sql, (keys,)).fetchall()
        result = {}
        for row in rows:
            value = row["classification"] or []
            if isinstance(value, str):
                value = json.loads(value)
            result[row["dblp_key"]] = value
        return result

    def mark_classification_completed(self, dblp_key: str, categories: list[str]) -> None:
        """Persist a successful Gemini classification for a paper."""
        sql = """
            UPDATE papers
            SET classification = %s,
                classification_status = 'completed',
                classification_last_attempt = NOW(),
                classification_error = NULL,
                updated_at = NOW()
            WHERE dblp_key = %s
        """
        with self.connect() as conn:
            conn.execute(sql, (Jsonb(categories), dblp_key))

    def mark_classification_failed(self, dblp_key: str, error: str) -> None:
        """Persist a failed classification so it can be retried after cooldown."""
        sql = """
            UPDATE papers
            SET classification_status = 'failed',
                classification_last_attempt = NOW(),
                classification_error = %s,
                updated_at = NOW()
            WHERE dblp_key = %s
        """
        with self.connect() as conn:
            conn.execute(sql, (str(error)[:4000], dblp_key))

    def get_paper_counts(self) -> dict[str, int]:
        sql = """
            SELECT COUNT(*)::int AS total,
                   COUNT(*) FILTER (WHERE enrichment_status = 'completed')::int AS enriched,
                   COUNT(*) FILTER (WHERE enrichment_status = 'pending')::int AS pending,
                   COUNT(*) FILTER (WHERE enrichment_status = 'failed')::int AS failed,
                   COUNT(*) FILTER (WHERE classification_status = 'completed')::int AS classified
            FROM papers
        """
        with self.connect() as conn:
            return conn.execute(sql).fetchone()
