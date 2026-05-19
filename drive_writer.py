"""Write briefings as Google Docs into a dedicated Drive folder."""
from __future__ import annotations
import io
import logging
from datetime import datetime
from html import escape
from pathlib import Path

from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from google.auth.transport.requests import Request
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseUpload

log = logging.getLogger(__name__)

# drive.file gives access ONLY to files this app creates or opens.
SCOPES = ["https://www.googleapis.com/auth/drive.file"]


class DriveWriter:
    def __init__(self, credentials_path: str, token_path: str, folder_name: str):
        self.credentials_path = Path(credentials_path)
        self.token_path = Path(token_path)
        self.folder_name = folder_name
        self.service = self._build_service()
        self.folder_id = self._ensure_folder()

    def _build_service(self):
        creds: Credentials | None = None
        if self.token_path.exists():
            creds = Credentials.from_authorized_user_file(str(self.token_path), SCOPES)
        if not creds or not creds.valid:
            if creds and creds.expired and creds.refresh_token:
                creds.refresh(Request())
            else:
                if not self.credentials_path.exists():
                    raise FileNotFoundError(
                        f"Google credentials.json not found at {self.credentials_path}."
                    )
                flow = InstalledAppFlow.from_client_secrets_file(str(self.credentials_path), SCOPES)
                creds = flow.run_local_server(port=0)
            self.token_path.parent.mkdir(parents=True, exist_ok=True)
            self.token_path.write_text(creds.to_json())
        return build("drive", "v3", credentials=creds, cache_discovery=False)

    def _ensure_folder(self) -> str:
        resp = self.service.files().list(
            q=(f"name='{self.folder_name}' "
               "and mimeType='application/vnd.google-apps.folder' "
               "and trashed=false"),
            spaces="drive",
            fields="files(id, name)",
        ).execute()
        files = resp.get("files", [])
        if files:
            return files[0]["id"]
        folder = self.service.files().create(
            body={"name": self.folder_name,
                  "mimeType": "application/vnd.google-apps.folder"},
            fields="id",
        ).execute()
        log.info("Created Drive folder '%s' (id=%s)", self.folder_name, folder["id"])
        return folder["id"]

    def write_briefing(self, result, date: datetime) -> str:
        html = self._render_html(result, date)
        filename = f"Briefing — {date.strftime('%Y-%m-%d')}"
        media = MediaIoBaseUpload(io.BytesIO(html.encode("utf-8")),
                                  mimetype="text/html", resumable=False)
        file = self.service.files().create(
            body={
                "name": filename,
                "mimeType": "application/vnd.google-apps.document",
                "parents": [self.folder_id],
            },
            media_body=media,
            fields="id, webViewLink",
        ).execute()
        return file["webViewLink"]

    @staticmethod
    def _render_html(result, date: datetime) -> str:
        parts = [f"<h1>Slack Briefing — {date.strftime('%A, %B %d, %Y')}</h1>"]

        # 1. Action items
        if result.action_items:
            parts.append("<h2>Action items</h2><ul>")
            for it in result.action_items:
                due = f" — <em>due {escape(it.due_date)}</em>" if it.due_date else ""
                topics = "".join(f" <code>{escape(t)}</code>" for t in it.topics)
                parts.append(
                    f"<li><strong>[{escape(it.priority.upper())}]</strong> "
                    f"{escape(it.title)}{due}{topics}<br>"
                    f"{escape(it.context)}<br>"
                    f"<em>Why assigned:</em> {escape(it.evidence)}<br>"
                    f"<em>Assignment confidence:</em> {it.confidence:.2f}<br>"
                    f"<em>Due reasoning:</em> {escape(it.due_reasoning)}<br>"
                    f'<a href="{escape(it.slack_permalink)}">Open in Slack</a></li>'
                )
            parts.append("</ul>")
        else:
            parts.append("<h2>Action items</h2><p><em>None.</em></p>")

        # 2. You should read
        if result.you_should_read:
            parts.append("<h2>You should read</h2><ul>")
            for it in result.you_should_read:
                topics = "".join(f" <code>{escape(t)}</code>" for t in it.topics)
                parts.append(
                    f"<li><strong>{escape(it.title)}</strong>{topics}<br>"
                    f"{escape(it.summary)}<br>"
                    f"<em>Why:</em> {escape(it.reason)}<br>"
                    f'<a href="{escape(it.slack_permalink)}">Open in Slack</a></li>'
                )
            parts.append("</ul>")

        # 3. Maybe helpful context
        if result.maybe_helpful_context:
            parts.append("<h2>Maybe helpful context</h2><ul>")
            for it in result.maybe_helpful_context:
                topics = "".join(f" <code>{escape(t)}</code>" for t in it.topics)
                parts.append(
                    f"<li><strong>{escape(it.title)}</strong>{topics}: "
                    f"{escape(it.summary)} "
                    f'<a href="{escape(it.slack_permalink)}">[link]</a></li>'
                )
            parts.append("</ul>")

        # 4. Channel summaries
        if result.summary_by_channel:
            parts.append("<h2>Channel summaries</h2>")
            for c in result.summary_by_channel:
                parts.append(f"<h3>{escape(c.channel)}</h3><ul>")
                for b in c.bullets:
                    parts.append(f"<li>{escape(b)}</li>")
                parts.append("</ul>")

        return "\n".join(parts)