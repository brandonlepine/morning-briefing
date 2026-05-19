"""Morning Slack briefing — fetch overnight messages, triage with OpenAI, write to Drive, file Todoist tasks."""
import argparse
import logging
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml
from dotenv import load_dotenv

from slack_fetcher import SlackFetcher
from triage import Triager
from drive_writer import DriveWriter
from todoist_creator import TodoistCreator
from state import State


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true",
                        help="Print briefing to stdout; don't write to Drive or Todoist")
    parser.add_argument("--show-input", action="store_true",
                        help="Print the resolved messages being sent to OpenAI (debug)")
    parser.add_argument("--since",
                        help="Override cutoff (ISO datetime, e.g. 2026-05-19T20:00:00-07:00)")
    parser.add_argument("--config", default="config.yaml")
    args = parser.parse_args()

    load_dotenv()
    config = yaml.safe_load(Path(args.config).read_text())
    tz = ZoneInfo(config["user"]["timezone"])
    now = datetime.now(tz)

    state = State(Path(config["state_file"]))

    # Determine fetch cutoff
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
        logging.info("Nothing to triage. Done.")
        if not args.dry_run:
            state.last_run = now
            state.save()
        return 0

    # 2. Triage
    triager = Triager(
        api_key=os.environ["OPENAI_API_KEY"],
        model=config["openai"]["model"],
        user_context=config["user"],
    )
    if args.show_input:
        # Dump exactly what the LLM will see, so you can verify mention resolution
        # and message formatting before paying for the call.
        formatted = triager._format_conversations(conversations, now=now)
        print("=" * 70, file=sys.stderr)
        print("LLM INPUT (resolved messages):", file=sys.stderr)
        print("=" * 70, file=sys.stderr)
        print(formatted, file=sys.stderr)
        print("=" * 70, file=sys.stderr)
    result = triager.triage(conversations, now=now)
    logging.info("Triage: %d action items, %d need-your-read, %d channel summaries",
                 len(result.action_items), len(result.needs_your_read), len(result.summary_by_channel))

    if args.dry_run:
        _print_dry_run(result)
        return 0

    # 3. Write Drive doc
    writer = DriveWriter(
        credentials_path=config["google"]["credentials_path"],
        token_path=config["google"]["token_path"],
        folder_name=config["google"]["folder_name"],
    )
    doc_url = writer.write_briefing(result, date=now)
    logging.info("Briefing written: %s", doc_url)

    # 4. Create Todoist tasks
    if result.action_items:
        todoist = TodoistCreator(
            api_token=os.environ["TODOIST_API_TOKEN"],
            project_name=config["todoist"].get("project_name"),
        )
        for item in result.action_items:
            try:
                url = todoist.create_task(item)
                logging.info("Task: %s -> %s", item.title, url)
            except Exception:
                logging.exception("Failed to create Todoist task for: %s", item.title)

    # 5. Persist state only on full success
    state.last_run = now
    state.save()
    return 0


def _print_dry_run(result) -> None:
    print("=" * 70)
    print("DRY RUN — no writes performed")
    print("=" * 70)
    print(f"\n## Action items ({len(result.action_items)})")
    for it in result.action_items:
        due = it.due_date or "—"
        print(f"\n  [{it.priority.upper():6}] {it.title}")
        print(f"  due:    {due}  ({it.due_reasoning})")
        print(f"  labels: {', '.join(it.labels) or '—'}")
        print(f"  ctx:    {it.context}")
        print(f"  slack:  {it.slack_permalink}")
    print(f"\n## Worth your read ({len(result.needs_your_read)})")
    for n in result.needs_your_read:
        print(f"  - [{n.channel}] {n.summary}")
        print(f"    {n.slack_permalink}")
    print(f"\n## Channel summaries ({len(result.summary_by_channel)})")
    for c in result.summary_by_channel:
        print(f"\n  {c.channel}")
        for b in c.bullets:
            print(f"    - {b}")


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