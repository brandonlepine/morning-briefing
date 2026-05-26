# Morning Slack Briefing

Automates a daily Slack digest:

- fetches recent Slack conversations
- triages messages into actionable buckets with LLMs
- writes a Google Doc briefing
- creates Todoist tasks for important follow-up
- stores local history for better relevance over time

## What Is Safe To Share

This repository is structured so teammates can configure their own copy without sharing your credentials or personal context.

- Shared templates: `.env.example`, `config.example.yaml`, `com.example.morning-briefing.plist`
- Local/private files (gitignored): `.env`, `config.yaml`, `secrets/`, `state/`, `logs/`

## Canonical Customization Entry Points

Customize only these files in your local clone:

- `.env` (from `.env.example`) for API tokens
- `config.yaml` (from `config.example.yaml`) for user context, scope, model settings, and task thresholds
- `secrets/credentials.json` for Google OAuth credentials
- `~/Library/LaunchAgents/com.example.morning-briefing.plist` for schedule/label

## Repository Layout

```text
morning-briefing/
├── briefing.py                        # Entry point
├── slack_fetcher.py                   # Slack ingestion + mention resolution
├── partitioner.py                     # Token-budgeted chunking
├── triage.py                          # Worker + orchestrator prompts/schema
├── drive_writer.py                    # Google Doc writer
├── todoist_creator.py                 # Todoist API integration
├── db.py                              # SQLite history
├── state.py                           # Last-run state cursor
├── install.sh                         # One-command local setup
├── config.example.yaml                # Config template (shared)
├── .env.example                       # Environment template (shared)
├── com.example.morning-briefing.plist # launchd template (shared)
└── README.md
```

## Prerequisites

- Python 3.11+
- macOS (for `launchd` scheduling)
- Slack workspace access (user token)
- Google account + Google Cloud project
- Todoist account + API token
- OpenAI API key

## 1) Install

Quick start (recommended):

```bash
./install.sh
```

Quick start + launchd setup:

```bash
./install.sh --install-launchd
```

Manual setup:

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

## 2) Configure Environment Variables

```bash
cp .env.example .env
```

Set values in `.env`:

- `SLACK_USER_TOKEN` (must be `xoxp-...`, user token, not bot token)
- `OPENAI_API_KEY`
- `TODOIST_API_TOKEN`

## 3) Configure App Behavior

```bash
cp config.example.yaml config.yaml
```

Edit `config.yaml`:

- `user.name`, `user.timezone`, `user.context`
- `slack.scope` (`all`, `dms_and_mentions`, or `dms_only`)
- `triage.*` model and chunking settings
- `todoist.min_action_confidence` and `todoist.require_evidence_marker`

## 4) Slack Setup (Step-by-Step)

1. Create a Slack app in your workspace from [Slack API Apps](https://api.slack.com/apps).
2. Under OAuth scopes, add user-token read scopes:
   - `channels:history`, `groups:history`, `im:history`, `mpim:history`
   - `channels:read`, `groups:read`, `im:read`, `mpim:read`
   - `users:read`
3. Install/reinstall app to workspace.
4. Copy the user OAuth token (`xoxp-...`) into `.env` as `SLACK_USER_TOKEN`.
5. Validate with:

```bash
.venv/bin/python briefing.py --dry-run
```

## 5) Google Drive Setup (Step-by-Step)

1. In Google Cloud Console, create/select a project.
2. Enable Google Drive API.
3. Configure OAuth consent screen.
4. Create OAuth Client ID credentials for a desktop app.
5. Download the credentials JSON.
6. Save locally as `secrets/credentials.json`.
7. On first real run, complete browser OAuth to generate `secrets/token.json`.

In `config.yaml`, verify:

- `google.credentials_path: ./secrets/credentials.json`
- `google.token_path: ./secrets/token.json`
- `google.folder_name: Slack Briefings` (or preferred folder)

## 6) First Test Runs

Dry run (no writes):

```bash
.venv/bin/python briefing.py --dry-run
```

Real run (writes Drive/Todoist/history):

```bash
.venv/bin/python briefing.py
```

Backfill test window:

```bash
.venv/bin/python briefing.py --since "2026-05-20T00:00:00-07:00"
```

## 7) Schedule Automatically with launchd (macOS)

Copy template and load:

```bash
cp com.example.morning-briefing.plist ~/Library/LaunchAgents/
launchctl load ~/Library/LaunchAgents/com.example.morning-briefing.plist
```

Optional: if repo path differs, set:

```bash
launchctl setenv MORNING_BRIEFING_DIR "$(pwd)"
```

Manual trigger + logs:

```bash
launchctl start com.example.morning-briefing
tail -f logs/run.log
```

## Operational Notes

- If there are no new Slack messages since `last_run`, the script exits without triage/tasks.
- Drive write is retried and best-effort; Todoist/history/state can still continue.
- Action task creation is intentionally strict:
  - channel assignment guardrail
  - confidence threshold
  - explicit assignment evidence requirement

## Troubleshooting

- No Todoist tasks created: check if run had `0 action` or only low-confidence actions in `logs/run.log`.
- Google OAuth issues: delete `secrets/token.json` and rerun.
- Slack auth issues: verify token is `xoxp-...` and scopes include required reads.
- Schedule appears inactive:

```bash
launchctl list | awk '/com\.example\.morning-briefing/{print}'
```
