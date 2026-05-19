# Morning Slack Briefing

Daily automation: fetches overnight Slack activity, runs it through a parallel-worker + orchestrator LLM pipeline, writes a Google Doc summary, and files Todoist tasks for both action items and important reading — with topic-aware prioritization based on what you've been working on lately.

## Pipeline (v2)

```
Slack
  ↓
Fetcher              resolves @-mentions, thread-aware
  ↓
Partitioner          token-budgeted chunking; threads are atomic
  ↓
N parallel Workers ──┐  each sees: chunk + user_context + history
(gpt-4o-mini)        │  produces candidates in 4 categories
  ↓                  │
Worker outputs       │
  ↓                  │
Orchestrator ────────┘  dedupes, consolidates summaries,
(gpt-4o)                re-prioritizes via topic overlap with history
  ↓
Google Doc + Todoist tasks + history DB
```

The orchestrator's job isn't just to merge — it re-prioritizes. When a candidate item's topics overlap with what you've been actively engaging with (per the history DB), it gets promoted toward `you_should_read`. When they don't, it gets demoted toward `maybe_helpful_context`. This is the "directly relevant to things I've been working on" signal you asked for.

## Categories

1. **Action items** — things you must do. Strict attribution (an ask addressed to `@SomeoneElse` will never become your action item). Creates Todoist tasks with due dates.
2. **You should read** — substantive threads directly relevant to your current work. Creates Todoist "read" tasks (label: `read`, due today, medium priority by default).
3. **Maybe helpful context** — ambient awareness; peripheral but useful. Drive doc only, no task.
4. **Channel summaries** — terse per-channel bullets for catching up by channel.

Workers and orchestrator share a single JSON schema for all four categories. The orchestrator may demote workers' action items (if attribution looks shaky) but never promote new ones — strict attribution is a worker guarantee.

## Topic-aware prioritization

Every item gets 1-3 kebab-case topic tags (`precision-proactivity-paper`, `soc2-compliance`, `atlas-study`, etc.) assigned by the worker. These are stored in `state/history.db` (SQLite). On the next run, the past 14 days of items get formatted topic-grouped and injected into both worker and orchestrator prompts:

```
Topic: soc2-compliance
  - 2026-05-19 [maybe_helpful_context] SOC 2 fieldwork agenda
Topic: precision-proactivity-paper
  - 2026-05-18 [action] Review GRU pipeline
  - 2026-05-17 [you_should_read] Wharton conference call-for-papers update
```

The orchestrator uses this to decide what's signal vs. peripheral for *you specifically*. Topics also serve as Todoist labels — single concept, no duplication.

**Important:** the prioritization signal needs history to kick in. Your first 1-2 weeks of runs will have a sparse/empty history DB and the orchestrator will fall back to user-context-only reasoning. That's expected.

## One-time setup

### 1. Tokens

```bash
cp .env.example .env
# Edit .env:
#   SLACK_USER_TOKEN=xoxp-…    (user token, not bot)
#   OPENAI_API_KEY=sk-…
#   TODOIST_API_TOKEN=…
```

Place `credentials.json` from Google Cloud Console at `secrets/credentials.json`.

### 2. Config

```bash
cp config.example.yaml config.yaml
# Edit user.context to match your current projects/collaborators.
# Defaults for triage/history/todoist are sensible to start.
```

### 3. Install

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

Python 3.11+ required. `tiktoken` is new in v2 — needed for token-budgeted partitioning.

### 4. First dry-run

First invocation triggers Google OAuth in a browser; approve and `secrets/token.json` is cached.

```bash
.venv/bin/python briefing.py --dry-run
```

Outputs the final briefing without writing anywhere or persisting to the history DB. To also see every worker's resolved input (useful for debugging attribution or chunking):

```bash
.venv/bin/python briefing.py --dry-run --show-input 2> debug.log
```

### 5. First real run

```bash
.venv/bin/python briefing.py
```

Produces a Google Doc in your Drive, Todoist tasks, and records all items to `state/history.db` for future prioritization.

### 6. Schedule via launchd

```bash
# Optional: set custom repo path if not using $HOME/Repositories/local/morning-briefing
# launchctl setenv MORNING_BRIEFING_DIR "$(pwd)"

cp com.brandon.slack-briefing.plist ~/Library/LaunchAgents/
launchctl load ~/Library/LaunchAgents/com.brandon.slack-briefing.plist

# Sanity check — fire it manually once
launchctl start com.brandon.slack-briefing
tail -f logs/run.log
```

## Files

```
morning-briefing/
├── briefing.py              entry point; orchestrates the pipeline
├── slack_fetcher.py         Slack ingestion + mention resolution
├── partitioner.py           token-budgeted chunking; threads atomic
├── triage.py                workers + orchestrator (TRIAGE_SCHEMA, prompts)
├── db.py                    SQLite history + topic-grouped formatting
├── drive_writer.py          Google Doc writer (4 sections)
├── todoist_creator.py       create_action_task + create_read_task
├── state.py                 last_run cursor
├── config.example.yaml
├── requirements.txt
├── com.brandon.slack-briefing.plist
└── README.md
```

## Tuning levers

| Symptom | Lever |
|---|---|
| Action items misattributed | Tighten attribution rules in `_build_worker_prompt` |
| Items in wrong read/context bucket | Edit `user.context` to clarify projects; tweak orchestrator prompt's reprioritization rule |
| Workers hit context limits / fail | Lower `triage.max_input_tokens_per_call` (forces more chunks) |
| Want more aggressive history-based prioritization | Increase `history.days` (default 14) |
| Cost concerns | Switch `orchestrator_model` → `gpt-4o-mini` (~10× cheaper) |
| Long thread loses nuance in middle | The thread is still sent atomically; if a single thread truly maxes context, the next escalation is per-thread triage (one call per huge thread) |
| Empty briefings on first runs | Expected; history needs 1-2 weeks to inform prioritization |

## Cost (rough)

- Workers: N × ~$0.001 (gpt-4o-mini, parallel)
- Orchestrator: ~$0.02 (gpt-4o, single call)
- Daily: ~$0.03-0.05 typical
- Annual if daily: ~$10-20

## Inspecting the history DB

```bash
sqlite3 state/history.db

# Recent items
SELECT briefing_date, category, title FROM items
ORDER BY briefing_date DESC LIMIT 20;

# Topic frequency
SELECT topics, COUNT(*) FROM items
GROUP BY topics ORDER BY COUNT(*) DESC;

# What's been deemed action vs read vs context
SELECT category, COUNT(*) FROM items
GROUP BY category;
```

To wipe history: `rm state/history.db` (recreated on next run).

## Troubleshooting

**`SLACK_USER_TOKEN` errors** — must start with `xoxp-` (user token, gives DM access), not `xoxb-`.

**`drive.file` scope can't find pre-existing folders** — expected. Let the script create the `Slack Briefings` folder; don't pre-make one in the Drive UI.

**Google tokens expired** — delete `secrets/token.json` and re-run.

**Mac asleep at 6:30** — launchd fires on next wake (`StartCalendarInterval` + `WakeFromSleep`). For long absences, run `launchctl start com.brandon.slack-briefing` manually.

**A worker failed mid-run** — caught and that worker returns an empty result; the orchestrator continues. Check `logs/run.log` for the stack trace. The briefing still ships, just with fewer items.

**Wrong items getting prioritized** — likely stale `user.context` or insufficient history. Edit config, let a few days accumulate.

**Threads on older parent messages aren't surfaced** — `conversations.history` returns top-level messages in the cutoff window only, so replies on older parents get missed. Known limitation; fixable if it gets annoying.

**Orchestrator deduplicating things you wanted separate** — adjust the orchestrator prompt's dedup language in `_build_orchestrator_prompt`, or lower temperature in `_call_openai`.