import base64
import re
from contextlib import contextmanager
from email.message import Message as MIMEMessage
from html.parser import HTMLParser
from typing import Literal

import requests
from google.auth.exceptions import GoogleAuthError
from google.auth.transport.requests import AuthorizedSession, Request
from pydantic import BaseModel

from .auth import ConnectorError, credentials

MESSAGES_URL = "https://gmail.googleapis.com/gmail/v1/users/me/messages"
MESSAGE_ID_PATTERN = r"^[A-Za-z0-9_-]{1,128}$"
SUMMARY_FIELDS = "id,threadId,labelIds,payload(headers)"


class MessageSummary(BaseModel):
    id: str
    thread_id: str
    sender: str
    subject: str
    date: str
    unread: bool


class Message(MessageSummary):
    body: str
    body_format: Literal["plain", "html_as_text", "unavailable"]
    truncated: bool


class SearchResult(BaseModel):
    messages: list[MessageSummary]
    has_more: bool


class _MessageMissing(ConnectorError):
    pass


@contextmanager
def _gmail_session():
    with requests.Session() as token_transport:
        token_transport.trust_env = False
        with AuthorizedSession(
            credentials(),
            auth_request=Request(session=token_transport),
            refresh_timeout=10,
        ) as session:
            session.trust_env = False
            yield session


def _get(session: AuthorizedSession, url: str, **params) -> dict:
    try:
        with session.get(url, params=params, allow_redirects=False, timeout=10) as response:
            if response.status_code == 404:
                raise _MessageMissing("That message is no longer available.")
            if response.status_code == 401:
                raise ConnectorError("Google login expired. Run gmail-mcp-local login again.")
            if response.status_code == 403:
                raise ConnectorError("Gmail access denied. Check API activation and account permissions.")
            if response.status_code == 429:
                raise ConnectorError("Gmail rate limit reached. Retry shortly.")
            if response.status_code != 200:
                raise ConnectorError(f"Gmail returned HTTP {response.status_code}.")
            return response.json()
    except GoogleAuthError:
        raise ConnectorError("Could not refresh Google access. Check your connection or log in again.") from None
    except (requests.RequestException, ValueError):
        raise ConnectorError("Could not read a Gmail response. Check your connection and retry.") from None


def _headers(part: dict) -> dict[str, str]:
    return {item["name"].lower(): item["value"] for item in part.get("headers", [])}


def _summary(data: dict) -> MessageSummary:
    headers = _headers(data.get("payload", {}))
    return MessageSummary(
        id=data["id"],
        thread_id=data.get("threadId", ""),
        sender=headers.get("from", ""),
        subject=headers.get("subject", ""),
        date=headers.get("date", ""),
        unread="UNREAD" in data.get("labelIds", []),
    )


class _HTMLText(HTMLParser):
    _INVISIBLE = {"head", "script", "style", "template", "noscript"}
    _BREAKS = {"br", "div", "p", "li", "tr", "blockquote", "table", "section", "h1", "h2", "h3"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.fragments: list[str] = []
        self._hidden: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag in self._INVISIBLE:
            self._hidden.append(tag)
        elif tag in self._BREAKS and not self._hidden:
            self.fragments.append("\n")

    def handle_endtag(self, tag):
        if self._hidden and tag == self._hidden[-1]:
            self._hidden.pop()
        elif tag in self._BREAKS and not self._hidden:
            self.fragments.append("\n")

    def handle_data(self, data):
        if not self._hidden:
            self.fragments.append(re.sub(r"\s+", " ", data))


def _text_parts(part: dict):
    headers = _headers(part)
    if part.get("filename") or headers.get("content-disposition", "").lower().startswith("attachment"):
        return

    mime_type = part.get("mimeType", "").lower()
    encoded = part.get("body", {}).get("data")
    if encoded and mime_type in {"text/plain", "text/html"}:
        try:
            data = base64.b64decode(encoded + "=" * (-len(encoded) % 4), altchars=b"-_", validate=True)
        except ValueError:
            return
        mime_message = MIMEMessage()
        mime_message["Content-Type"] = headers.get("content-type", mime_type)
        charset = mime_message.get_content_charset("utf-8")
        try:
            value = data.decode(charset, errors="replace")
        except (LookupError, UnicodeError):
            value = data.decode("utf-8", errors="replace")
        if mime_type == "text/html":
            parser = _HTMLText()
            parser.feed(value)
            parser.close()
            value = "\n".join(line.strip() for line in "".join(parser.fragments).splitlines() if line.strip())
        yield mime_type, value

    for child in part.get("parts", []):
        yield from _text_parts(child)


def _message(data: dict, max_chars: int) -> Message:
    plain = []
    html = []
    for mime_type, text in _text_parts(data.get("payload", {})):
        cleaned = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", text).strip()
        if cleaned:
            (plain if mime_type == "text/plain" else html).append(cleaned)
    body = "\n\n".join(plain or html)
    body_format = "plain" if plain else "html_as_text" if html else "unavailable"
    return Message(
        **_summary(data).model_dump(),
        body=body[:max_chars],
        body_format=body_format,
        truncated=len(body) > max_chars,
    )


class GmailInbox:
    def search(self, query: str, limit: int) -> SearchResult:
        with _gmail_session() as session:
            page = _get(session, MESSAGES_URL, q=query, maxResults=limit, fields="messages(id),nextPageToken")
            summaries = []
            for item in page.get("messages", []):
                try:
                    data = self._get_message(session, item["id"], "metadata", SUMMARY_FIELDS)
                except _MessageMissing:
                    continue
                summaries.append(_summary(data))
        return SearchResult(messages=summaries, has_more=bool(page.get("nextPageToken")))

    def read(self, message_id: str, max_chars: int) -> Message:
        with _gmail_session() as session:
            data = self._get_message(session, message_id, "full", "id,threadId,labelIds,payload")
        return _message(data, max_chars)

    @staticmethod
    def _get_message(session, message_id: str, format: str, fields: str) -> dict:
        if not re.fullmatch(MESSAGE_ID_PATTERN, message_id):
            raise ConnectorError("Use a message ID returned by gmail_search.")
        params = {"format": format, "fields": fields}
        if format == "metadata":
            params["metadataHeaders"] = ["From", "Subject", "Date"]
        return _get(session, f"{MESSAGES_URL}/{message_id}", **params)
