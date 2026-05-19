"""SQLite-backed history of items surfaced by past briefings.

Used to give the triage pipeline a 'recent activity' signal for prioritization
— if a new message's topic overlaps with topics the user has been engaging
with recently, the orchestrator can promote it.
"""
from __future__ import annotations
import json
import logging
import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path

log = logging.getLogger(__name__)


class BriefingDB:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.path))
        self.conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                briefing_date TEXT NOT NULL,
                category TEXT NOT NULL,
                title TEXT NOT NULL,
                summary TEXT,
                topics TEXT,
                due_date TEXT,
                slack_permalink TEXT,
                created_at TEXT NOT NULL
            )
            """
        )
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_items_briefing_date ON items(briefing_date)"
        )
        self.conn.commit()

    def insert_item(
        self,
        *,
        category: str,
        title: str,
        summary: str | None,
        topics: list[str] | None,
        due_date: str | None,
        slack_permalink: str | None,
        briefing_date: str,
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO items
              (briefing_date, category, title, summary, topics,
               due_date, slack_permalink, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                briefing_date,
                category,
                title,
                summary,
                json.dumps(topics or []),
                due_date,
                slack_permalink,
                datetime.utcnow().isoformat(),
            ),
        )
        self.conn.commit()

    def recent_items(self, days: int) -> list[dict]:
        cutoff = (date.today() - timedelta(days=days)).isoformat()
        rows = self.conn.execute(
            """
            SELECT briefing_date, category, title, summary, topics,
                   due_date, slack_permalink
            FROM items
            WHERE briefing_date >= ?
            ORDER BY briefing_date DESC, id DESC
            """,
            (cutoff,),
        ).fetchall()
        return [
            {
                "briefing_date": r["briefing_date"],
                "category": r["category"],
                "title": r["title"],
                "summary": r["summary"],
                "topics": json.loads(r["topics"] or "[]"),
                "due_date": r["due_date"],
                "slack_permalink": r["slack_permalink"],
            }
            for r in rows
        ]

    def close(self) -> None:
        self.conn.close()


def format_history(items: list[dict], max_per_topic: int = 8) -> str:
    """Format historical items as topic-grouped context for LLM prompts."""
    if not items:
        return "(no recent activity recorded yet)"

    by_topic: dict[str, list[dict]] = {}
    for item in items:
        topics = item.get("topics") or ["(uncategorized)"]
        for t in topics:
            by_topic.setdefault(t, []).append(item)

    # Order topics by most-recent activity
    def latest(items: list[dict]) -> str:
        return max(i["briefing_date"] for i in items)

    sorted_topics = sorted(by_topic.items(), key=lambda kv: latest(kv[1]), reverse=True)

    lines: list[str] = []
    for topic, topic_items in sorted_topics:
        # Dedupe by title within topic, preserving order (most recent first)
        seen: set[str] = set()
        unique: list[dict] = []
        for item in topic_items:
            if item["title"] not in seen:
                unique.append(item)
                seen.add(item["title"])
        lines.append(f"Topic: {topic}")
        for item in unique[:max_per_topic]:
            lines.append(f"  - {item['briefing_date']} [{item['category']}] {item['title']}")
        lines.append("")
    return "\n".join(lines).strip()