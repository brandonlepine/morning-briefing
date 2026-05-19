"""Create Todoist tasks: action tasks (with due dates) and read tasks."""
from __future__ import annotations
import logging

import requests

log = logging.getLogger(__name__)


class TodoistCreator:
    BASE_CANDIDATES = (
        "https://api.todoist.com/api/v1",
        "https://api.todoist.com/rest/v1",
        "https://api.todoist.com/rest/v2",
    )
    # Todoist priorities: 4 = p1 (red, highest) … 1 = p4 (no flag)
    PRIORITY_MAP = {"high": 4, "medium": 3, "low": 2}

    def __init__(
        self,
        api_token: str,
        project_name: str | None = None,
        read_task_priority: str = "medium",
        read_task_label: str = "read",
    ):
        self.headers = {
            "Authorization": f"Bearer {api_token}",
            "Content-Type": "application/json",
        }
        self.base = self.BASE_CANDIDATES[0]
        self.project_id = self._resolve_project(project_name) if project_name else None
        self.read_task_priority = read_task_priority
        self.read_task_label = read_task_label

    def _request_with_base_fallback(self, method: str, path: str, **kwargs) -> requests.Response:
        """Try Todoist API base URL variants; some accounts are migrated."""
        errors: list[requests.HTTPError] = []
        tried: list[str] = []

        candidates = [self.base] + [b for b in self.BASE_CANDIDATES if b != self.base]
        for base in candidates:
            tried.append(base)
            resp = requests.request(
                method,
                f"{base}{path}",
                headers=self.headers,
                timeout=15,
                **kwargs,
            )
            if resp.status_code == 410:
                continue
            try:
                resp.raise_for_status()
                if base != self.base:
                    log.info("Todoist endpoint selected: %s", base)
                self.base = base
                return resp
            except requests.HTTPError as exc:
                errors.append(exc)
                break

        if errors:
            raise errors[-1]
        raise requests.HTTPError(f"Todoist endpoint unavailable across: {', '.join(tried)}")

    def _resolve_project(self, name: str) -> str | None:
        resp = self._request_with_base_fallback("GET", "/projects")
        payload = resp.json()
        projects = payload if isinstance(payload, list) else payload.get("results", [])
        for p in projects:
            if p["name"].lower() == name.lower():
                return p["id"]
        log.warning("Todoist project %r not found; tasks will land in Inbox", name)
        return None

    def create_action_task(self, item) -> str:
        description = "\n".join(p for p in [
            item.context,
            "",
            f"Why assigned: {item.evidence}" if getattr(item, "evidence", "") else "",
            (f"Assignment confidence: {float(item.confidence):.2f}"
             if getattr(item, "confidence", None) is not None else ""),
            f"🔗 {item.slack_permalink}" if item.slack_permalink else "",
            f"📅 Due inference: {item.due_reasoning}" if item.due_reasoning else "",
        ] if p is not None)
        body = {
            "content": item.title,
            "description": description,
            "priority": self.PRIORITY_MAP.get(item.priority, 3),
            "labels": list(item.topics),
        }
        if item.due_date:
            body["due_date"] = item.due_date
        if self.project_id:
            body["project_id"] = self.project_id
        return self._post(body)

    def create_read_task(self, item, today: str) -> str:
        labels = list(item.topics) + [self.read_task_label]
        description = "\n".join(p for p in [
            item.summary,
            f"Why: {item.reason}" if item.reason else "",
            "",
            f"🔗 {item.slack_permalink}" if item.slack_permalink else "",
        ] if p is not None)
        body = {
            "content": f"Read: {item.title}",
            "description": description,
            "priority": self.PRIORITY_MAP.get(self.read_task_priority, 3),
            "labels": labels,
            "due_date": today,
        }
        if self.project_id:
            body["project_id"] = self.project_id
        return self._post(body)

    def _post(self, body: dict) -> str:
        resp = self._request_with_base_fallback("POST", "/tasks", json=body)
        payload = resp.json()
        if isinstance(payload, dict):
            if "url" in payload:
                return payload.get("url", "")
            if isinstance(payload.get("result"), dict):
                return payload["result"].get("url", "")
        return ""