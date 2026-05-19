"""Fetch Slack messages from channels, DMs, group DMs, and threads."""
from __future__ import annotations
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal
 
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError
 
log = logging.getLogger(__name__)
 
ConvType = Literal["channel", "private_channel", "im", "mpim"]
 
# Slack encodes mentions and links in a `<...>` syntax that's opaque to LLMs.
# We resolve these to human-readable form before triage, and crucially we
# distinguish the current user's own mentions as `@YOU` so attribution is
# unambiguous.
MENTION_RE = re.compile(r"<@([UW][A-Z0-9]+)(?:\|([^>]+))?>")
CHANNEL_RE = re.compile(r"<#([CG][A-Z0-9]+)(?:\|([^>]+))?>")
LINK_LABELED_RE = re.compile(r"<(https?://[^|>\s]+)\|([^>]+)>")
LINK_PLAIN_RE = re.compile(r"<(https?://[^>\s]+)>")
SPECIAL_RE = re.compile(r"<!(here|channel|everyone)>")
 
 
@dataclass
class SlackMessage:
    ts: str
    user_id: str
    user_name: str
    text: str
    permalink: str
    thread_ts: str | None = None
    reply_count: int = 0
 
 
@dataclass
class Conversation:
    id: str
    type: ConvType
    name: str
    messages: list[SlackMessage] = field(default_factory=list)
 
 
class SlackFetcher:
    """Pulls recent messages from all conversations the user is a member of.
 
    Caveats:
      * Uses user token (xoxp), so it sees what the user sees.
      * conversations.history only returns top-level messages within the time
        window — we additionally fetch replies for threads whose parent is
        within the window. Replies on older threads are not detected.
    """
 
    def __init__(self, token: str):
        self.client = WebClient(token=token)
        auth = self.client.auth_test()
        self.my_user_id: str = auth["user_id"]
        self._user_cache: dict[str, str] = {}
        log.info("Authenticated as user_id=%s", self.my_user_id)
 
    def fetch_since(self, since: datetime, scope: str) -> list[Conversation]:
        oldest = str(since.timestamp())
        types = self._scope_to_types(scope)
        conversations: list[Conversation] = []
 
        cursor = None
        while True:
            resp = self._call(self.client.users_conversations,
                              types=types, limit=200, cursor=cursor,
                              exclude_archived=True)
            for raw in resp["channels"]:
                conv = self._build_conversation(raw, oldest, scope)
                if conv and conv.messages:
                    conversations.append(conv)
            cursor = resp.get("response_metadata", {}).get("next_cursor")
            if not cursor:
                break
 
        return conversations
 
    def _scope_to_types(self, scope: str) -> str:
        if scope == "dms_only":
            return "im,mpim"
        # all, dms_and_mentions, specific_channels — fetch everything, filter later
        return "public_channel,private_channel,im,mpim"
 
    def _build_conversation(self, raw: dict, oldest: str, scope: str) -> Conversation | None:
        conv_id = raw["id"]
        conv_type = self._conv_type(raw)
        name = self._conv_name(raw)
 
        messages = self._fetch_history(conv_id, oldest)
        # Drop my own messages
        messages = [m for m in messages if m.user_id != self.my_user_id]
        if not messages:
            return None
 
        # For dms_and_mentions scope, restrict channels to messages that @-mention me
        if scope == "dms_and_mentions" and conv_type in ("channel", "private_channel"):
            mention = f"<@{self.my_user_id}>"
            messages = [m for m in messages if mention in m.text]
            if not messages:
                return None
 
        return Conversation(id=conv_id, type=conv_type, name=name, messages=messages)
 
    def _fetch_history(self, channel_id: str, oldest: str) -> list[SlackMessage]:
        messages: list[SlackMessage] = []
        cursor = None
        while True:
            try:
                resp = self._call(self.client.conversations_history,
                                  channel=channel_id, oldest=oldest,
                                  limit=200, cursor=cursor)
            except SlackApiError as e:
                err = e.response.get("error")
                if err in ("not_in_channel", "channel_not_found", "access_denied"):
                    return []
                log.warning("conversations_history error on %s: %s", channel_id, err)
                return []
 
            for m in resp.get("messages", []):
                msg = self._parse_message(m, channel_id)
                if msg:
                    messages.append(msg)
            cursor = resp.get("response_metadata", {}).get("next_cursor")
            if not cursor:
                break
 
        # For each message with replies, fetch the thread (replies within window)
        thread_parents = [m for m in messages if m.reply_count > 0]
        for parent in thread_parents:
            replies = self._fetch_replies(channel_id, parent.ts, oldest)
            # conversations.replies returns the parent too — dedupe by ts
            for r in replies:
                if r.ts != parent.ts:
                    messages.append(r)
 
        messages.sort(key=lambda m: float(m.ts))
        return messages
 
    def _fetch_replies(self, channel_id: str, parent_ts: str, oldest: str) -> list[SlackMessage]:
        out: list[SlackMessage] = []
        cursor = None
        while True:
            try:
                resp = self._call(self.client.conversations_replies,
                                  channel=channel_id, ts=parent_ts,
                                  oldest=oldest, limit=200, cursor=cursor)
            except SlackApiError as e:
                log.warning("replies error on %s/%s: %s", channel_id, parent_ts, e.response.get("error"))
                return out
            for m in resp.get("messages", []):
                msg = self._parse_message(m, channel_id)
                if msg:
                    out.append(msg)
            cursor = resp.get("response_metadata", {}).get("next_cursor")
            if not cursor:
                break
        return out
 
    def _parse_message(self, m: dict, channel_id: str) -> SlackMessage | None:
        if m.get("subtype") in ("channel_join", "channel_leave", "bot_message", "channel_topic", "channel_purpose"):
            return None
        if not (m.get("text") or m.get("attachments") or m.get("files")):
            return None
        user_id = m.get("user", "")
        if not user_id:
            return None
        text = m.get("text", "")
        # Light enrichment: append attachment fallback text and file names
        for a in m.get("attachments", []) or []:
            if a.get("fallback"):
                text += f"\n[attachment: {a['fallback']}]"
        for f in m.get("files", []) or []:
            text += f"\n[file: {f.get('name', 'unnamed')}]"
        text = self._format_text(text)
        return SlackMessage(
            ts=m["ts"],
            user_id=user_id,
            user_name=self._resolve_user(user_id),
            text=text,
            permalink=self._permalink(channel_id, m["ts"]),
            thread_ts=m.get("thread_ts"),
            reply_count=m.get("reply_count", 0),
        )
 
    def _permalink(self, channel_id: str, ts: str) -> str:
        try:
            resp = self._call(self.client.chat_getPermalink, channel=channel_id, message_ts=ts)
            return resp.get("permalink", "")
        except SlackApiError:
            return ""
 
    def _format_text(self, text: str) -> str:
        """Replace Slack-encoded mentions, channels, and links with readable strings.
 
        Critically: the current user's @-mentions become `@YOU` so the LLM can
        unambiguously distinguish "ask directed at me" from "ask directed at
        someone else who happens to be in the same channel."
        """
        def repl_user(m: re.Match) -> str:
            uid = m.group(1)
            if uid == self.my_user_id:
                return "@YOU"
            # Slack sometimes embeds a label in the mention (e.g. <@U123|jangmin>)
            label = m.group(2)
            if label:
                return f"@{label}"
            return f"@{self._resolve_user(uid)}"
 
        def repl_channel(m: re.Match) -> str:
            return f"#{m.group(2) or m.group(1)}"
 
        text = MENTION_RE.sub(repl_user, text)
        text = CHANNEL_RE.sub(repl_channel, text)
        text = LINK_LABELED_RE.sub(lambda m: f"{m.group(2)} ({m.group(1)})", text)
        text = LINK_PLAIN_RE.sub(lambda m: m.group(1), text)
        text = SPECIAL_RE.sub(lambda m: f"@{m.group(1)}", text)
        # Decode Slack's HTML entities
        text = text.replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")
        return text
 
    def _resolve_user(self, user_id: str) -> str:
        if user_id in self._user_cache:
            return self._user_cache[user_id]
        try:
            resp = self._call(self.client.users_info, user=user_id)
            profile = resp["user"]["profile"]
            name = profile.get("display_name") or profile.get("real_name") or user_id
        except SlackApiError:
            name = user_id
        self._user_cache[user_id] = name
        return name
 
    def _conv_name(self, raw: dict) -> str:
        if raw.get("is_im"):
            return f"DM: {self._resolve_user(raw['user'])}"
        if raw.get("is_mpim"):
            return f"Group DM: {raw.get('name', raw['id'])}"
        return f"#{raw.get('name', raw['id'])}"
 
    def _conv_type(self, raw: dict) -> ConvType:
        if raw.get("is_im"):
            return "im"
        if raw.get("is_mpim"):
            return "mpim"
        if raw.get("is_private"):
            return "private_channel"
        return "channel"
 
    def _call(self, method, **kwargs):
        """Call a Slack method with rate-limit handling."""
        for attempt in range(5):
            try:
                return method(**kwargs)
            except SlackApiError as e:
                if e.response.get("error") == "ratelimited":
                    delay = int(e.response.headers.get("Retry-After", "1"))
                    log.warning("Slack rate-limited, sleeping %ds", delay)
                    time.sleep(delay)
                    continue
                raise
        raise RuntimeError(f"Slack call exhausted retries: {method.__name__}")