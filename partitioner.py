"""Partition conversations into token-bounded chunks for parallel triage.

Rules:
  • Threads are atomic — never split mid-thread (preserves context).
  • Conversations stay together when they fit; bigger conversations get
    split at thread boundaries into sub-conversations.
  • A thread that alone exceeds the budget is still sent as one chunk.
"""
from __future__ import annotations
import logging

import tiktoken

from slack_fetcher import Conversation, SlackMessage

log = logging.getLogger(__name__)


def _encoder(model: str):
    try:
        return tiktoken.encoding_for_model(model)
    except KeyError:
        return tiktoken.get_encoding("o200k_base")


def _conv_tokens(conv: Conversation, enc) -> int:
    total = len(enc.encode(conv.name)) + 10
    for m in conv.messages:
        total += len(enc.encode(m.text)) + len(enc.encode(m.user_name)) + 20
    return total


def _thread_tokens(messages: list[SlackMessage], enc) -> int:
    total = 10
    for m in messages:
        total += len(enc.encode(m.text)) + len(enc.encode(m.user_name)) + 20
    return total


def _group_threads(messages: list[SlackMessage]) -> list[list[SlackMessage]]:
    """Group messages into threads. Standalone messages become 1-element threads."""
    groups: dict[str, list[SlackMessage]] = {}
    for m in messages:
        key = m.thread_ts or m.ts
        groups.setdefault(key, []).append(m)
    return [sorted(g, key=lambda m: float(m.ts)) for g in groups.values()]


def partition_conversations(
    conversations: list[Conversation],
    max_tokens: int,
    model: str,
) -> list[list[Conversation]]:
    """Return a list of chunks, where each chunk is a list of (sub-)conversations."""
    enc = _encoder(model)
    chunks: list[list[Conversation]] = []
    current: list[Conversation] = []
    current_tokens = 0

    for conv in conversations:
        conv_tokens = _conv_tokens(conv, enc)

        if conv_tokens > max_tokens:
            # Conversation too big — split into thread-sized sub-conversations
            log.info("Conversation %s exceeds budget (%d > %d tokens); splitting by thread",
                     conv.name, conv_tokens, max_tokens)
            if current:
                chunks.append(current)
                current = []
                current_tokens = 0
            for thread in _group_threads(conv.messages):
                t_tokens = _thread_tokens(thread, enc)
                if t_tokens > max_tokens:
                    log.warning("Thread in %s exceeds budget alone (%d > %d); sending as-is",
                                conv.name, t_tokens, max_tokens)
                sub = Conversation(id=conv.id, type=conv.type, name=conv.name, messages=thread)
                chunks.append([sub])
            continue

        if current_tokens + conv_tokens > max_tokens:
            chunks.append(current)
            current = []
            current_tokens = 0

        current.append(conv)
        current_tokens += conv_tokens

    if current:
        chunks.append(current)

    return chunks