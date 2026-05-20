"""Morning Slack briefing — fetch, partition, triage (workers + orchestrator),
write to Drive, file Todoist tasks, persist items to history DB."""
import argparse
import logging
import os
import re
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml
from dotenv import load_dotenv

from slack_fetcher import SlackFetcher
from partitioner import partition_conversations
from triage import ReadItem, Triager
from drive_writer import DriveWriter
from todoist_creator import TodoistCreator
from state import State
from db import BriefingDB


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true",
                        help="Print briefing; don't write to Drive/Todoist/DB")
    parser.add_argument("--show-input", action="store_true",
                        help="Print every worker's resolved input (debug)")
    parser.add_argument("--since",
                        help="Override cutoff (ISO datetime)")
    parser.add_argument("--config", default="config.yaml")
    args = parser.parse_args()

    load_dotenv()
    config = yaml.safe_load(Path(args.config).read_text())
    tz = ZoneInfo(config["user"]["timezone"])
    now = datetime.now(tz)

    state = State(Path(config["state_file"]))
    db = BriefingDB(Path(config["db_file"]))

    if args.since:
        since = datetime.fromisoformat(args.since)
    elif state.last_run:
        since = state.last_run
    else:
        since = now - timedelta(hours=config["default_lookback_hours"])
    logging.info("Fetching Slack messages since %s", since.isoformat())

    # 1. Fetch
    fetcher = SlackFetcher(token=os.environ["SLACK_USER_TOKEN"])
    conversations = fetcher.fetch_since(since, scope=config["slack"]["scope"])
    msg_count = sum(len(c.messages) for c in conversations)
    logging.info("Fetched %d messages across %d conversations", msg_count, len(conversations))

    if msg_count == 0:
        logging.info("Nothing to triage.")
        if not args.dry_run:
            state.last_run = now
            state.save()
        return 0

    # 2. Partition
    triage_cfg = config["triage"]
    chunks = partition_conversations(
        conversations,
        max_tokens=triage_cfg["max_input_tokens_per_call"],
        model=triage_cfg["worker_model"],
    )
    logging.info("Partitioned into %d chunk(s) for parallel triage", len(chunks))

    # 3. Load history
    history_items = db.recent_items(days=config["history"]["days"])
    logging.info("Loaded %d historical items from past %d days",
                 len(history_items), config["history"]["days"])

    # 4. Triage
    triager = Triager(
        api_key=os.environ["OPENAI_API_KEY"],
        worker_model=triage_cfg["worker_model"],
        orchestrator_model=triage_cfg["orchestrator_model"],
        max_parallel_workers=triage_cfg["max_parallel_workers"],
        user_context=config["user"],
    )
    if args.show_input:
        triager.dump_input(chunks, history_items, now, file=sys.stderr)

    result = triager.triage(chunks, history_items, now=now)
    result = _apply_action_item_guardrails(
        result=result,
        conversations=conversations,
        strict_channel_assignment=triage_cfg.get("strict_channel_assignment", True),
    )
    logging.info("Final: %d action / %d read / %d context / %d channel summaries",
                 len(result.action_items), len(result.you_should_read),
                 len(result.maybe_helpful_context), len(result.summary_by_channel))

    if args.dry_run:
        _print_dry_run(result)
        return 0

    # 5. Drive (best-effort; don't block Todoist/history/state persistence)
    try:
        writer = DriveWriter(
            credentials_path=config["google"]["credentials_path"],
            token_path=config["google"]["token_path"],
            folder_name=config["google"]["folder_name"],
        )
        doc_url = _write_briefing_with_retry(writer, result, now)
        logging.info("Briefing written: %s", doc_url)
    except Exception:
        logging.exception("Drive write failed; continuing with Todoist/history/state")

    # 6. Todoist (best-effort; don't block history/state persistence)
    todoist_cfg = config["todoist"]
    try:
        todoist = TodoistCreator(
            api_token=os.environ["TODOIST_API_TOKEN"],
            project_name=todoist_cfg.get("project_name"),
            read_task_priority=todoist_cfg.get("read_task_priority", "medium"),
            read_task_label=todoist_cfg.get("read_task_label", "read"),
        )
    except Exception:
        logging.exception("Todoist init failed; skipping task creation")
        todoist = None

    if todoist is not None:
        min_action_confidence = float(todoist_cfg.get("min_action_confidence", 0.8))
        require_evidence_marker = bool(todoist_cfg.get("require_evidence_marker", True))
        for item in result.action_items:
            if item.confidence < min_action_confidence:
                logging.info(
                    "Skipping action task below confidence threshold (%.2f < %.2f): %s",
                    item.confidence, min_action_confidence, item.title
                )
                continue
            if require_evidence_marker and not _has_strong_assignment_evidence(item.evidence):
                logging.info(
                    "Skipping action task due to weak assignment evidence (%r): %s",
                    item.evidence, item.title
                )
                continue
            try:
                url = todoist.create_action_task(item)
                logging.info("Action task: %s -> %s", item.title, url)
            except Exception:
                logging.exception("Failed to create action task: %s", item.title)
        for item in result.you_should_read:
            try:
                url = todoist.create_read_task(item, today=now.date().isoformat())
                logging.info("Read task: %s -> %s", item.title, url)
            except Exception:
                logging.exception("Failed to create read task: %s", item.title)

    # 7. Persist to history DB
    briefing_date = now.date().isoformat()
    for it in result.action_items:
        db.insert_item(category="action", title=it.title, summary=it.context,
                       topics=it.topics, due_date=it.due_date,
                       slack_permalink=it.slack_permalink, briefing_date=briefing_date)
    for it in result.you_should_read:
        db.insert_item(category="you_should_read", title=it.title, summary=it.summary,
                       topics=it.topics, due_date=None,
                       slack_permalink=it.slack_permalink, briefing_date=briefing_date)
    for it in result.maybe_helpful_context:
        db.insert_item(category="maybe_helpful_context", title=it.title, summary=it.summary,
                       topics=it.topics, due_date=None,
                       slack_permalink=it.slack_permalink, briefing_date=briefing_date)

    # 8. State
    state.last_run = now
    state.save()
    return 0


def _print_dry_run(result) -> None:
    print("=" * 70)
    print("DRY RUN — no writes performed")
    print("=" * 70)
    print(f"\n## Action items ({len(result.action_items)})")
    for it in result.action_items:
        print(f"\n  [{it.priority.upper():6}] {it.title}")
        print(f"  due:    {it.due_date or '—'}  ({it.due_reasoning})")
        print(f"  conf:   {it.confidence:.2f}")
        print(f"  why-me: {it.evidence}")
        print(f"  topics: {', '.join(it.topics) or '—'}")
        print(f"  ctx:    {it.context}")
        print(f"  slack:  {it.slack_permalink}")
    print(f"\n## You should read ({len(result.you_should_read)})")
    for it in result.you_should_read:
        print(f"\n  {it.title}")
        print(f"  why:    {it.reason}")
        print(f"  topics: {', '.join(it.topics) or '—'}")
        print(f"  ctx:    {it.summary}")
        print(f"  slack:  {it.slack_permalink}")
    print(f"\n## Maybe helpful context ({len(result.maybe_helpful_context)})")
    for it in result.maybe_helpful_context:
        print(f"  - {it.title}: {it.summary}")
        print(f"    topics: {', '.join(it.topics) or '—'}")
        print(f"    {it.slack_permalink}")
    print(f"\n## Channel summaries ({len(result.summary_by_channel)})")
    for c in result.summary_by_channel:
        print(f"\n  {c.channel}")
        for b in c.bullets:
            print(f"    - {b}")


def _apply_action_item_guardrails(result, conversations, strict_channel_assignment: bool):
    """Demote low-confidence channel action items to read items.

    For high fidelity, channel/private-channel action items must contain @YOU
    in the source Slack message when strict mode is enabled.
    """
    if not strict_channel_assignment:
        return result

    msg_by_permalink: dict[str, tuple[str, str]] = {}
    for conv in conversations:
        for msg in conv.messages:
            msg_by_permalink[msg.permalink] = (conv.type, msg.text)

    existing_read_links = {r.slack_permalink for r in result.you_should_read}
    kept_actions = []
    demoted_count = 0

    for item in result.action_items:
        conv_info = msg_by_permalink.get(item.slack_permalink)
        if not conv_info:
            # If we can't trace evidence, don't auto-create a task.
            _demote_to_read(item, result, existing_read_links, "No source message evidence found.")
            demoted_count += 1
            continue

        conv_type, source_text = conv_info
        if conv_type in ("channel", "private_channel"):
            has_you_mention = "@YOU" in source_text
            has_other_mentions = bool(re.search(r"@[A-Za-z0-9._-]+", source_text.replace("@YOU", "")))
            if not has_you_mention:
                reason = "Demoted: channel ask is not directly addressed to @YOU."
                if has_other_mentions:
                    reason += " It appears to target another person."
                _demote_to_read(item, result, existing_read_links, reason)
                demoted_count += 1
                continue

        kept_actions.append(item)

    if demoted_count:
        logging.info("Action-item guardrail demoted %d low-confidence channel item(s)", demoted_count)
    result.action_items = kept_actions
    return result


def _demote_to_read(action_item, result, existing_read_links: set[str], reason: str) -> None:
    if action_item.slack_permalink in existing_read_links:
        return
    result.you_should_read.append(
        ReadItem(
            title=action_item.title,
            summary=action_item.context,
            reason=reason,
            slack_permalink=action_item.slack_permalink,
            topics=action_item.topics,
        )
    )
    existing_read_links.add(action_item.slack_permalink)


def _has_strong_assignment_evidence(evidence: str) -> bool:
    """Require explicit assignee signal before creating Todoist action tasks."""
    e = (evidence or "").lower()
    return "@you" in e or " dm" in e or e.startswith("dm")


def _write_briefing_with_retry(writer: DriveWriter, result, now: datetime) -> str:
    """Retry transient Drive write failures with exponential backoff."""
    delays = [0, 5, 15]
    last_exc: Exception | None = None
    for i, delay in enumerate(delays, start=1):
        if delay:
            time.sleep(delay)
        try:
            return writer.write_briefing(result, date=now)
        except Exception as exc:
            last_exc = exc
            if i < len(delays):
                logging.warning(
                    "Drive write attempt %d/%d failed (%s). Retrying in %ds...",
                    i, len(delays), exc.__class__.__name__, delays[i]
                )
    assert last_exc is not None
    raise last_exc


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    try:
        sys.exit(main())
    except Exception:
        logging.exception("Briefing run failed")
        sys.exit(1)