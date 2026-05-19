"""Two-stage triage: parallel workers produce candidates, orchestrator finalizes.

Workers each see a token-bounded chunk of conversations plus the user's recent
activity context. They produce candidate items across four categories.

The orchestrator receives ALL worker outputs plus the same recent activity
context, and produces the final briefing — deduplicating, consolidating channel
summaries, and re-prioritizing based on topical overlap with recent activity.
"""
from __future__ import annotations
import json
import logging
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime

from openai import OpenAI

from db import format_history

log = logging.getLogger(__name__)


# Shared output schema for both workers and orchestrator (strict mode).
TRIAGE_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "summary_by_channel": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "channel": {"type": "string"},
                    "bullets": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["channel", "bullets"],
            },
        },
        "action_items": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "title": {"type": "string"},
                    "context": {"type": "string"},
                    "slack_permalink": {"type": "string"},
                    "due_date": {"type": ["string", "null"]},
                    "due_reasoning": {"type": "string"},
                    "priority": {"type": "string", "enum": ["high", "medium", "low"]},
                    "evidence": {"type": "string"},
                    "confidence": {"type": "number", "minimum": 0, "maximum": 1},
                    "topics": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["title", "context", "slack_permalink", "due_date",
                             "due_reasoning", "priority", "evidence", "confidence", "topics"],
            },
        },
        "you_should_read": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "title": {"type": "string"},
                    "summary": {"type": "string"},
                    "reason": {"type": "string"},
                    "slack_permalink": {"type": "string"},
                    "topics": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["title", "summary", "reason", "slack_permalink", "topics"],
            },
        },
        "maybe_helpful_context": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "title": {"type": "string"},
                    "summary": {"type": "string"},
                    "slack_permalink": {"type": "string"},
                    "topics": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["title", "summary", "slack_permalink", "topics"],
            },
        },
    },
    "required": ["summary_by_channel", "action_items",
                 "you_should_read", "maybe_helpful_context"],
}


@dataclass
class ActionItem:
    title: str
    context: str
    slack_permalink: str
    due_date: str | None
    due_reasoning: str
    priority: str
    evidence: str
    confidence: float
    topics: list[str]


@dataclass
class ReadItem:
    title: str
    summary: str
    reason: str
    slack_permalink: str
    topics: list[str]


@dataclass
class ContextItem:
    title: str
    summary: str
    slack_permalink: str
    topics: list[str]


@dataclass
class ChannelSummary:
    channel: str
    bullets: list[str]


@dataclass
class TriageResult:
    summary_by_channel: list[ChannelSummary]
    action_items: list[ActionItem]
    you_should_read: list[ReadItem]
    maybe_helpful_context: list[ContextItem]


EMPTY_RESULT = {
    "summary_by_channel": [],
    "action_items": [],
    "you_should_read": [],
    "maybe_helpful_context": [],
}


# ─────────────────────────────────────────────────────────────────────
# Prompts
# ─────────────────────────────────────────────────────────────────────

def _build_worker_prompt(user_context: dict, history_context: str) -> str:
    name = user_context.get("name", "the user")
    ctx = user_context.get("context", "").strip()
    return f"""You are a Slack triage WORKER for {name}. You see a SLICE of overnight messages and produce CANDIDATE items. An orchestrator will reconcile candidates from multiple workers, dedupe, and re-prioritize. Don't worry about cross-chunk consistency — that's the orchestrator's job.

ABOUT {name.upper()}:
{ctx}

{name.upper()}'S RECENT ACTIVITY (past days — signal for what they care about):
{history_context}

═══════════════════════════════════════════════════════════════════════
CATEGORIES
═══════════════════════════════════════════════════════════════════════

1. ACTION_ITEMS — things {name} must DO. Strict attribution (rules below).
2. YOU_SHOULD_READ — important threads {name} should READ, no action needed.
   Orchestrator will create a Todoist 'read' task for these.
3. MAYBE_HELPFUL_CONTEXT — ambient awareness, peripheral but useful. No task.
4. SUMMARY_BY_CHANNEL — informational per-channel bullets (overlaps fine).

═══════════════════════════════════════════════════════════════════════
ATTRIBUTION RULES — apply STRICTLY to action_items only.
═══════════════════════════════════════════════════════════════════════

Mentions are pre-resolved:
  • `@YOU` = {name}
  • `@OtherName` = someone else

(1) In DM/group DM to {name}, asks default to being for {name}.
(2) In a channel, an ask is for {name} ONLY if:
    (a) message contains `@YOU` AND is framed as a request, or
    (b) broadcast ask in {name}'s domain ("everyone please…"), or
    (c) thread reply addressed to {name}.
(3) If a message contains `@OtherName` with a request, that ask is FOR THAT
    PERSON. DO NOT extract as a {name} action item.
(4) `@YOU` alone is not automatically an action item (might be a status mention).
(5) When in doubt: NOT an action item. False positives destroy trust.

═══════════════════════════════════════════════════════════════════════
HOW TO SPLIT NON-ACTION ITEMS
═══════════════════════════════════════════════════════════════════════

YOU_SHOULD_READ — substantive thread DIRECTLY relevant to {name}'s current
work. Use the recent activity above to decide what "directly relevant" means:
if the thread's topics overlap with topics {name} has been engaging with,
it's READ. Examples: decisions in their project areas, customer/partner
threads on their accounts, research/methodology discussions in their domain,
blockers on shared work, direction changes.

MAYBE_HELPFUL_CONTEXT — substantive but peripheral. Topics don't strongly
overlap with recent activity. Examples: compliance/legal updates {name}
doesn't own, team news on adjacent projects, status updates from leads on
non-overlapping work.

═══════════════════════════════════════════════════════════════════════
TOPICS
═══════════════════════════════════════════════════════════════════════

Every item needs 1-3 kebab-case topic tags. REUSE topics from the recent
activity above when applicable — that's how the orchestrator detects overlap.
Examples: `precision-proactivity-paper`, `atlas-study`, `rhythm`,
`soc2-compliance`, `andela-customer`, `hgt-prediction-pipeline`.

═══════════════════════════════════════════════════════════════════════
OUTPUT
═══════════════════════════════════════════════════════════════════════

Channel summaries are informational — populate them for every conversation
even if all asks are addressed to others. Bullets are terse, specific,
correctly attributed.

Due-date rules (action items):
  • Explicit date/weekday → use it
  • "EOD"/"today"/"ASAP" → today
  • "tomorrow"/"by morning" → tomorrow
  • "this week"/"by Friday" → next Friday
  • "next week" → next Monday
  • "before our meeting" → null
  • No signal → null. Null > wrong.

Every action_item MUST include:
  • evidence: one short sentence with the concrete reason this is assigned to {name}
    (e.g., "DM request to {name}", "Contains @YOU with explicit ask").
  • confidence: float 0.0-1.0 for assignment confidence.
    Use <0.7 when assignment is ambiguous; use >0.85 only when attribution is explicit."""


def _build_orchestrator_prompt(user_context: dict, history_context: str) -> str:
    name = user_context.get("name", "the user")
    ctx = user_context.get("context", "").strip()
    return f"""You are the ORCHESTRATOR for {name}'s morning Slack briefing. Workers have triaged slices of overnight messages and produced candidate items. You reconcile them into the final briefing.

ABOUT {name.upper()}:
{ctx}

{name.upper()}'S RECENT ACTIVITY (past days):
{history_context}

═══════════════════════════════════════════════════════════════════════
YOUR JOB
═══════════════════════════════════════════════════════════════════════

Input: a JSON array of WORKER OUTPUTS, each containing candidate items
in four categories.

1. DEDUPLICATE — same message/thread surfaced by multiple workers appears
   once in your output. Pick the best wording.

2. CONSOLIDATE CHANNEL SUMMARIES — when multiple workers reported bullets
   for the same channel (which happens when a big conversation got split
   across workers), merge them into one coherent set of 1-4 bullets.

3. REPRIORITIZE using recent activity overlap:
   • If a candidate's topics OVERLAP with {name}'s recent activity topics
     → it's more relevant. Move maybe_helpful_context → you_should_read
     when overlap is clear.
   • If topics DON'T overlap → less relevant. Move you_should_read →
     maybe_helpful_context when it's peripheral.
   • For action_items: workers do strict attribution. You may DEMOTE
     (to read or context) if a worker's action item looks misattributed,
     but NEVER promote into action_items from other categories.

4. KEEP THE BAR HIGH — {name} would rather see fewer, better-prioritized
   items than be flooded. Typical good output: ~1-3 action items, ~2-5
   you_should_read, ~2-5 maybe_helpful_context, plus channel summaries.

5. PRESERVE ALL FIELDS — every item retains its slack_permalink, topics,
   etc. from the worker that produced it (or merge fields when deduping).

6. ACTION ITEM QUALITY BAR:
   • Keep only high-fidelity action items truly assigned to {name}.
   • Ensure each action item has:
     - evidence: concrete assignment proof ("@YOU ask", "DM request", etc.)
     - confidence: 0.0-1.0 assignment confidence score.
   • If uncertain, demote to you_should_read or maybe_helpful_context.

Output the same JSON shape as workers, as the authoritative final answer."""


# ─────────────────────────────────────────────────────────────────────
# Triager
# ─────────────────────────────────────────────────────────────────────

class Triager:
    def __init__(
        self,
        *,
        api_key: str,
        worker_model: str,
        orchestrator_model: str,
        max_parallel_workers: int,
        user_context: dict,
    ):
        self.client = OpenAI(api_key=api_key)
        self.worker_model = worker_model
        self.orchestrator_model = orchestrator_model
        self.max_parallel = max_parallel_workers
        self.user_context = user_context

    def triage(self, chunks: list, history_items: list[dict], *, now: datetime) -> TriageResult:
        history_ctx = format_history(history_items)
        worker_system = _build_worker_prompt(self.user_context, history_ctx)

        def run_worker(idx_chunk):
            idx, chunk = idx_chunk
            user_content = self._format_chunk(chunk, now)
            log.info("Worker %d/%d: %d conversations, ~%d chars",
                     idx + 1, len(chunks), len(chunk), len(user_content))
            try:
                return self._call_openai(self.worker_model, worker_system, user_content)
            except Exception:
                log.exception("Worker %d failed; returning empty result", idx + 1)
                return dict(EMPTY_RESULT)

        if len(chunks) == 1:
            worker_outputs = [run_worker((0, chunks[0]))]
        else:
            with ThreadPoolExecutor(max_workers=self.max_parallel) as ex:
                worker_outputs = list(ex.map(run_worker, enumerate(chunks)))

        log.info("All %d workers complete; running orchestrator (%s)",
                 len(chunks), self.orchestrator_model)

        orch_system = _build_orchestrator_prompt(self.user_context, history_ctx)
        orch_input = (
            "WORKER OUTPUTS — JSON array, one element per worker:\n\n"
            + json.dumps(worker_outputs, indent=2)
        )
        final_data = self._call_openai(self.orchestrator_model, orch_system, orch_input)
        return _parse(final_data)

    def dump_input(self, chunks: list, history_items: list[dict], now: datetime, file) -> None:
        """Print the full LLM input (history + each worker chunk) for debugging."""
        history_ctx = format_history(history_items)
        print("=" * 70, file=file)
        print(f"HISTORY CONTEXT ({len(history_items)} items, topic-grouped):", file=file)
        print("=" * 70, file=file)
        print(history_ctx, file=file)
        print(file=file)
        for i, chunk in enumerate(chunks):
            print("=" * 70, file=file)
            print(f"WORKER {i + 1}/{len(chunks)} INPUT "
                  f"({len(chunk)} conversation(s)):", file=file)
            print("=" * 70, file=file)
            print(self._format_chunk(chunk, now), file=file)
        print("=" * 70, file=file)

    def _call_openai(self, model: str, system: str, user: str) -> dict:
        resp = self.client.chat.completions.create(
            model=model,
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            response_format={
                "type": "json_schema",
                "json_schema": {
                    "name": "triage_result",
                    "schema": TRIAGE_SCHEMA,
                    "strict": True,
                },
            },
            temperature=0.2,
        )
        return json.loads(resp.choices[0].message.content)

    @staticmethod
    def _format_chunk(conversations, now: datetime) -> str:
        lines = [
            f"Current date/time: {now.strftime('%A, %Y-%m-%d %H:%M %Z')}",
            f"Today's date for due-date inference: {now.strftime('%Y-%m-%d')}",
            "",
        ]
        for conv in conversations:
            lines.append(f"=== {conv.name} ({conv.type}) ===")
            for m in conv.messages:
                text = m.text if len(m.text) < 2000 else m.text[:2000] + "…[truncated]"
                lines.append(f"[{m.user_name} | {m.permalink}]")
                lines.append(text)
                lines.append("")
        return "\n".join(lines)


def _parse(data: dict) -> TriageResult:
    return TriageResult(
        summary_by_channel=[ChannelSummary(**c) for c in data["summary_by_channel"]],
        action_items=[ActionItem(**a) for a in data["action_items"]],
        you_should_read=[ReadItem(**r) for r in data["you_should_read"]],
        maybe_helpful_context=[ContextItem(**c) for c in data["maybe_helpful_context"]],
    )