"""Create Todoist tasks from triaged action items."""
from __future__ import annotations
import logging

import requests

log = logging.getLogger(__name__)

# Todoist priority: 4 = p1 (red, highest), 1 = p4 (no flag)
PRIORITY_MAP = {"high": 4, "medium": 3, "low": 2}


class TodoistCreator:
    BASE = "https://api.todoist.com/rest/v2"

    def __init__(self, api_token: str, project_name: str | None = None):
        self.headers = {
            "Authorization": f"Bearer {api_token}",
            "Content-Type": "application/json",
        }
        self.project_id = self._resolve_project(project_name) if project_name else None

    def _resolve_project(self, name: str) -> str | None:
        resp = requests.get(f"{self.BASE}/projects", headers=self.headers, timeout=15)
        resp.raise_for_status()
        for p in resp.json():
            if p["name"].lower() == name.lower():
                return p["id"]
        log.warning("Todoist project %r not found; tasks will land in Inbox", name)
        return None

    def create_task(self, item) -> str:
        description_parts = [
            item.context,
            "",
            f"🔗 {item.slack_permalink}" if item.slack_permalink else "",
            f"📅 Due inference: {item.due_reasoning}" if item.due_reasoning else "",
        ]
        body = {
            "content": item.title,
            "description": "\n".join(p for p in description_parts if p),
            "priority": PRIORITY_MAP.get(item.priority, 3),
            "labels": item.labels,
        }
        if item.due_date:
            body["due_date"] = item.due_date
        if self.project_id:
            body["project_id"] = self.project_id

        resp = requests.post(f"{self.BASE}/tasks", json=body,
                             headers=self.headers, timeout=15)
        resp.raise_for_status()
        return resp.json().get("url", "")
