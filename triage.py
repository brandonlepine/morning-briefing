"""Triage Slack messages via OpenAI structured outputs."""
from __future__ import annotations
import json
import logging
from dataclasses import dataclass
from datetime import datetime

from openai import OpenAI

log = logging.getLogger(__name__)


# JSON schema for OpenAI structured outputs (strict mode requires
# additionalProperties=false and all fields in `required`).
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
                    "labels": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["title", "context", "slack_permalink", "due_date",
                             "due_reasoning", "priority", "labels"],
            },
        },
        "needs_your_read": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "channel": {"type": "string"},
                    "summary": {"type": "string"},
                    "slack_permalink": {"type": "string"},
                },
                "required": ["channel", "summary", "slack_permalink"],
            },
        },
    },
    "required": ["summary_by_channel", "action_items", "needs_your_read"],
}


@dataclass
class ActionItem:
    title: str
    context: str
    slack_permalink: str
    due_date: str | None
    due_reasoning: str
    priority: str
    labels: list[str]


@dataclass
class ChannelSummary:
    channel: str
    bullets: list[str]


@dataclass
class NeedsRead:
    channel: str
    summary: str
    slack_permalink: str


@dataclass
class TriageResult:
    summary_by_channel: list[ChannelSummary]
    action_items: list[ActionItem]
    needs_your_read: list[NeedsRead]


def _build_system_prompt(user_context: dict) -> str:
    name = user_context.get("name", "the user")
    ctx = user_context.get("context", "").strip()
    return f"""You are a triage assistant for {name}. Their colleagues message overnight (Pacific time) and {name} needs to catch up each morning.

About {name}:
{ctx}

═══════════════════════════════════════════════════════════════════════
ATTRIBUTION RULES — READ CAREFULLY. MOST COMMON FAILURE MODE.
═══════════════════════════════════════════════════════════════════════

Messages contain @-mentions in two forms:
  • `@YOU` — refers to {name} themselves
  • `@SomeoneElseName` — refers to other people

An action item is something {name} needs to DO. Apply these rules:

(1) In a DM or group DM TO {name}, asks default to being for {name} unless
    explicitly addressed to another participant by name.

(2) In a channel, an ask is for {name} ONLY IF one of:
      (a) the message contains `@YOU` AND it's framed as a request, or
      (b) it's a broadcast ask ("everyone please…", "can someone…") and
          {name} is naturally on the hook for that domain, or
      (c) it's a thread reply where {name} is the clearly-addressed responder.

(3) If a message contains `@SomeoneElseName` with a request, the request is
    FOR THAT PERSON, not for {name}. Even if {name} is in the channel. Even
    if {name} is mentioned elsewhere in the same message ("@YOU has been
    working on X; @SomeoneElse can you handle Y?" — Y is for SomeoneElse,
    not {name}). DO NOT extract this as a {name} action item. If it's
    contextually important (decision, blocker on {name}'s work), put it in
    `needs_your_read`. Otherwise drop it.

(4) `@YOU` mentions are not automatically action items. They might be:
      • Status references: "@YOU finished the refactor last week"
      • Routing tags: "ask @YOU about this"
      • FYI visibility: "fyi @YOU"
    Only treat as action item if the message clearly asks {name} to DO
    something specific.

(5) WHEN IN DOUBT: prefer `needs_your_read` or skip. {name} would rather
    miss an action than receive a wrong one. False positives destroy trust
    in this system faster than misses do.

═══════════════════════════════════════════════════════════════════════
OUTPUT STRUCTURE
═══════════════════════════════════════════════════════════════════════

1. SUMMARY_BY_CHANNEL — 1-4 bullets per conversation. This section is
   PURELY INFORMATIONAL. Summarize all substantive activity, regardless of
   whether asks are directed at {name}. The goal is to keep {name} caught
   up on what happened, not to filter for actions.

   IMPORTANT: Even if a channel only contains asks directed at OTHER people
   (not {name}), still summarize them. Example: in #product, if Chanyoung
   asks Jean to run the pipeline, write:
     "Chanyoung asked Jean Liu to run the HGT prediction pipeline
      (PR #83, unzip data, run Docker, hit batch-analyze endpoint)."

   Bullets are terse and specific (names, decisions, numbers, blockers).
   Bad:  "Discussion about the model."
   Good: "Jin proposed swapping LSTM for GRU; awaiting Brandon's call by Thursday."

   Skip a channel ONLY if it's genuinely just noise (memes, banter, bot
   spam, pure emoji reactions). If a channel has substantive activity but
   nothing for {name}, summarize it anyway — never leave a channel heading
   with no bullets.

2. ACTION_ITEMS — apply attribution rules above. For each:
     • title: imperative, short
     • context: who asked, what specifically, constraints. 1-3 sentences.
     • slack_permalink: exact permalink of the message containing the ask
     • due_date: ISO YYYY-MM-DD or null. Rules:
         - Explicit date/weekday → use it
         - "EOD" / "today" / "ASAP" → today
         - "tomorrow" / "by morning" → tomorrow
         - "this week" / "by Friday" → next Friday
         - "next week" → next Monday
         - "before our meeting" → null (note in due_reasoning)
         - No signal → null. Do NOT fabricate. Null > wrong.
     • due_reasoning: one short sentence
     • priority: high / medium / low
     • labels: 1-3 short kebab-case tags

3. NEEDS_YOUR_READ — substantive threads {name} should be aware of. This
   is the "surfaced for attention" view; it OVERLAPS with summary_by_channel
   by design. The same item can and should appear in both sections when
   it's important — they serve different purposes:
     • summary_by_channel = caught up on each conversation
     • needs_your_read = bubbled up to the top, regardless of channel

   Default to inclusion. If a thread isn't trivial (banter, emoji,
   one-word acknowledgments), it probably belongs here. Examples of what
   to include:
     • Decisions, direction changes, open strategic questions
     • Asks of others that {name} should track (tight deadlines, blockers
       on shared work)
     • Customer or partner communication
     • Compliance, security, legal, policy items
     • Research/methodology debates in {name}'s domain
     • Sustained back-and-forth in any channel {name} is in

   For each: one-line summary + the most useful permalink (usually the
   thread start). Don't repeat action item content; do repeat from
   channel summaries when it warrants attention.

Aim for short, signal-dense output. {name} hates summaries that pad."""


class Triager:
    def __init__(self, api_key: str, model: str, user_context: dict):
        self.client = OpenAI(api_key=api_key)
        self.model = model
        self.system_prompt = _build_system_prompt(user_context)

    def triage(self, conversations, now: datetime) -> TriageResult:
        user_content = self._format_conversations(conversations, now)

        log.info("Calling OpenAI (model=%s, input ~%d chars)", self.model, len(user_content))
        resp = self.client.chat.completions.create(
            model=self.model,
            messages=[
                {"role": "system", "content": self.system_prompt},
                {"role": "user", "content": user_content},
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
        data = json.loads(resp.choices[0].message.content)

        return TriageResult(
            summary_by_channel=[ChannelSummary(**c) for c in data["summary_by_channel"]],
            action_items=[ActionItem(**a) for a in data["action_items"]],
            needs_your_read=[NeedsRead(**n) for n in data["needs_your_read"]],
        )

    @staticmethod
    def _format_conversations(conversations, now: datetime) -> str:
        lines = [
            f"Current date/time: {now.strftime('%A, %Y-%m-%d %H:%M %Z')}",
            f"Today's date for due-date inference: {now.strftime('%Y-%m-%d')}",
            "",
        ]
        for conv in conversations:
            lines.append(f"=== {conv.name} ({conv.type}) ===")
            for m in conv.messages:
                # Truncate very long messages to keep prompt size sane
                text = m.text if len(m.text) < 2000 else m.text[:2000] + "…[truncated]"
                lines.append(f"[{m.user_name} | {m.permalink}]")
                lines.append(text)
                lines.append("")
        return "\n".join(lines)