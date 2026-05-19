# Morning Slack Briefing

Daily automation: fetches overnight Slack activity, triages it with OpenAI, writes a Google Doc summary, and files Todoist tasks for every action item — with intelligent due-date inference and Slack permalinks.

## What it does, each morning at 6:30

1. **Pulls Slack** from every channel + DM + group DM you're in, since the last successful run (defaults to the past 16 hours on first run). Includes thread replies for threads with new top-level messages.
2. **Triages** via OpenAI structured outputs into three buckets:
   - **Action items** — things you need to do
   - **Worth your read** — important non-action threads
   - **Channel summaries** — terse bullets of everything else
3. **Writes a Google Doc** to a `Slack Briefings` folder in your Drive, dated by day.
4. **Creates Todoist tasks** for each action item with: title, context, Slack permalink, due date (inferred from message), priority, and labels.

State is persisted in `state/last_run.json` so each run picks up where the last one left off.

## One-time setup

### 1. Drop your tokens

Three secrets, two locations:

```bash
cp .env.example .env
# Edit .env and paste in:
#   SLACK_USER_TOKEN=xoxp-…
#   OPENAI_API_KEY=sk-…
#   TODOIST_API_TOKEN=…
```

Place `credentials.json` (from Google Cloud Console) at `secrets/credentials.json`.

### 2. Create your config

```bash
cp config.example.yaml config.yaml
# Edit as needed — the defaults are sensible.
```

### 3. Install

```bash
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
```

Requires Python 3.11+ (uses `zoneinfo` and `X | None` type syntax).

### 4. First run — dry-run mode

The first invocation will pop a browser tab for the Google OAuth consent flow. Approve it; a `secrets/token.json` is cached for future runs.

```bash
./venv/bin/python briefing.py --dry-run
```

`--dry-run` prints the triage output to stdout without writing to Drive or Todoist — perfect for calibrating the triage prompt before you let it loose. If priorities or due-date inference feel off, edit `triage.py` and re-run.

You can also point at a specific window:

```bash
./venv/bin/python briefing.py --dry-run --since 2026-05-18T20:00:00-07:00
```

### 5. First real run

```bash
./venv/bin/python briefing.py
```

Should produce a Google Doc in your Drive and tasks in Todoist.

### 6. Schedule it with launchd

```bash
# Replace /Users/brandon/morning-briefing in the plist with your actual path
# (and adjust the Label if you want a different name)
sed -i '' "s|/Users/brandon/morning-briefing|$(pwd)|g" com.brandon.slack-briefing.plist

cp com.brandon.slack-briefing.plist ~/Library/LaunchAgents/
launchctl load ~/Library/LaunchAgents/com.brandon.slack-briefing.plist
```

Test it fires correctly right now:

```bash
launchctl start com.brandon.slack-briefing
tail -f logs/run.log
```

**About sleep:** `StartCalendarInterval` defers to the next wake. If your Mac is asleep at 6:30am, the job runs as soon as you open the lid (or wake by any other means). No `pmset` wake needed.

## Tuning the triage

The triage system prompt lives in `triage.py` (`_build_system_prompt`). The most useful things to tweak there:

- **Project list in user context** (`config.yaml` → `user.context`) — helps the model recognize what's salient. Add/remove projects as your work shifts.
- **Due-date rules** — currently maps "ASAP/EOD/today" → today, "this week" → Friday, "next week" → Monday. Adjust if your conventions differ.
- **Priority calibration** — if the model over-promotes things to high priority, add a clarifying line about what *doesn't* count as high.

For a quality bump, swap `openai.model` from `gpt-4o-mini` to `gpt-4o` or `gpt-4.1` in `config.yaml`. Cost stays small — a typical run is a few cents either way.

## Files

```
morning-briefing/
├── briefing.py              entry point
├── slack_fetcher.py         Slack ingestion (xoxp user token)
├── triage.py                OpenAI structured-output triage
├── drive_writer.py          Google Doc writer (drive.file scope)
├── todoist_creator.py       Todoist task creation
├── state.py                 last_run persistence
├── config.example.yaml
├── .env.example
├── requirements.txt
├── com.brandon.slack-briefing.plist     launchd schedule
└── README.md                this
```

## Troubleshooting

**`SLACK_USER_TOKEN` errors**
The token must start with `xoxp-` (user token), not `xoxb-` (bot token). Bots can't see your DMs.

**`drive.file` can't find folders**
Expected — `drive.file` only sees files this app created. Let the script create the `Slack Briefings` folder on first run; don't pre-make one in the Drive UI.

**Tokens expired**
Delete `secrets/token.json` and re-run; OAuth flow runs again.

**Mac was asleep at 6:30 and the job didn't fire**
Check `logs/launchd.err`. launchd should fire on next wake, but if you've kept the lid closed for >24h, the deferred event coalesces — manually run `launchctl start com.brandon.slack-briefing` to catch up.

**Wrong messages getting picked up as action items**
Run with `--dry-run` to see what's being flagged without writing anywhere, then edit the triage prompt in `triage.py`.

**Run failed mid-pipeline**
`state.last_run` is only updated on success. Next run picks up from where this one would have started. Worst case: re-fetch and re-triage the same messages → possible duplicates in Todoist. Delete them manually.
