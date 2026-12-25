"""Module 4 (Gmail): Sending, Drafting, Threading & Reply Detection."""

from __future__ import annotations

import asyncio
import base64
import email.utils
import logging
from collections.abc import Callable
from datetime import datetime, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from typing import Any

from bs4 import BeautifulSoup
from googleapiclient.discovery import build

from app.schemas import DraftEmailResult, SentEmailResult, ThreadReplyStatus
from app.services.google_auth import GoogleAuthManager

logger = logging.getLogger(__name__)

_BOUNCE_SENDERS = (
    "mailer-daemon@",
    "postmaster@",
    "mail-daemon@",
)


def html_to_plain_text(html: str) -> str:
    """Convert HTML email body into readable plain text for multipart/alternative."""
    soup = BeautifulSoup(html or "", "html.parser")
    for br in soup.find_all("br"):
        br.replace_with("\n")
    for li in soup.find_all("li"):
        li.insert_before("• ")
        li.append("\n")
    for p in soup.find_all(["p", "div"]):
        p.append("\n\n")
    text = soup.get_text()
    lines = [line.rstrip() for line in text.splitlines()]
    collapsed = "\n".join(lines)
    while "\n\n\n" in collapsed:
        collapsed = collapsed.replace("\n\n\n", "\n\n")
    return collapsed.strip()


def build_raw_mime_message(
    to_email: str,
    subject: str,
    body_html: str,
    from_header: str | None = None,
    in_reply_to: str | None = None,
    references: str | None = None,
) -> str:
    """Construct base64url-encoded MIME multipart/alternative email for Gmail API."""
    msg = MIMEMultipart("alternative")
    msg["To"] = to_email
    msg["Subject"] = subject
    if from_header:
        msg["From"] = from_header
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
        msg["References"] = references or in_reply_to

    plain_text = html_to_plain_text(body_html)
    msg.attach(MIMEText(plain_text, "plain", "utf-8"))
    msg.attach(MIMEText(body_html, "html", "utf-8"))

    raw_bytes = base64.urlsafe_b64encode(msg.as_bytes())
    return raw_bytes.decode("ascii")


def _extract_header(headers: list[dict[str, str]], name: str) -> str | None:
    target = name.lower()
    for header in headers:
        if header.get("name", "").lower() == target:
            return header.get("value")
    return None


class GmailSenderService:
    """Wraps Gmail API v1 for sending pitches, creating drafts, and checking thread replies."""

    def __init__(
        self,
        auth_manager: GoogleAuthManager,
        sender_name: str = "",
        service_factory: Callable[[str, str, Any], Any] | None = None,
    ) -> None:
        self.auth_manager = auth_manager
        self.sender_name = sender_name
        self._service_factory = service_factory or self._default_build_service
        self._cached_sender_email: str | None = None

    @staticmethod
    def _default_build_service(api_name: str, version: str, credentials: Any) -> Any:
        return build(api_name, version, credentials=credentials, cache_discovery=False)

    async def get_sender_email(self) -> str:
        """Fetch and cache the authenticated Gmail account address."""
        if self._cached_sender_email:
            return self._cached_sender_email
        email_addr = await asyncio.to_thread(self._get_sender_email_sync)
        self._cached_sender_email = email_addr
        return email_addr

    def _get_sender_email_sync(self) -> str:
        creds = self.auth_manager.get_credentials()
        gmail = self._service_factory("gmail", "v1", creds)
        profile = gmail.users().getProfile(userId="me").execute()
        addr = str(profile.get("emailAddress", "")).strip().lower()
        if not addr:
            raise RuntimeError("Unable to retrieve authenticated Gmail address.")
        return addr

    def _format_from_header(self, sender_email: str) -> str:
        if self.sender_name:
            return email.utils.formataddr((self.sender_name, sender_email))
        return sender_email

    async def send_email(
        self,
        to_email: str,
        subject: str,
        body_html: str,
        thread_id: str | None = None,
        in_reply_to: str | None = None,
    ) -> SentEmailResult:
        """Send an email via Gmail API (optionally inside an existing thread)."""
        sender_email = await self.get_sender_email()
        from_header = self._format_from_header(sender_email)
        return await asyncio.to_thread(
            self._send_email_sync,
            to_email,
            subject,
            body_html,
            from_header,
            thread_id,
            in_reply_to,
        )

    def _send_email_sync(
        self,
        to_email: str,
        subject: str,
        body_html: str,
        from_header: str,
        thread_id: str | None,
        in_reply_to: str | None,
    ) -> SentEmailResult:
        creds = self.auth_manager.get_credentials()
        gmail = self._service_factory("gmail", "v1", creds)

        raw = build_raw_mime_message(
            to_email=to_email,
            subject=subject,
            body_html=body_html,
            from_header=from_header,
            in_reply_to=in_reply_to,
            references=in_reply_to,
        )
        body: dict[str, Any] = {"raw": raw}
        if thread_id:
            body["threadId"] = thread_id

        sent = gmail.users().messages().send(userId="me", body=body).execute()
        gmail_message_id = sent["id"]
        gmail_thread_id = sent.get("threadId", thread_id or "")

        rfc_message_id: str | None = None
        try:
            meta = (
                gmail.users()
                .messages()
                .get(
                    userId="me",
                    id=gmail_message_id,
                    format="metadata",
                    metadataHeaders=["Message-ID"],
                )
                .execute()
            )
            headers = meta.get("payload", {}).get("headers", [])
            rfc_message_id = _extract_header(headers, "Message-ID")
        except Exception as exc:
            logger.debug("Failed reading Message-ID for sent message %s: %s", gmail_message_id, exc)

        return SentEmailResult(
            gmail_message_id=gmail_message_id,
            gmail_thread_id=gmail_thread_id,
            rfc_message_id=rfc_message_id,
        )

    async def create_draft(
        self,
        to_email: str,
        subject: str,
        body_html: str,
        thread_id: str | None = None,
        in_reply_to: str | None = None,
    ) -> DraftEmailResult:
        """Save an email as a Gmail draft without sending."""
        sender_email = await self.get_sender_email()
        from_header = self._format_from_header(sender_email)
        return await asyncio.to_thread(
            self._create_draft_sync,
            to_email,
            subject,
            body_html,
            from_header,
            thread_id,
            in_reply_to,
        )

    def _create_draft_sync(
        self,
        to_email: str,
        subject: str,
        body_html: str,
        from_header: str,
        thread_id: str | None,
        in_reply_to: str | None,
    ) -> DraftEmailResult:
        creds = self.auth_manager.get_credentials()
        gmail = self._service_factory("gmail", "v1", creds)

        raw = build_raw_mime_message(
            to_email=to_email,
            subject=subject,
            body_html=body_html,
            from_header=from_header,
            in_reply_to=in_reply_to,
            references=in_reply_to,
        )
        message_payload: dict[str, Any] = {"raw": raw}
        if thread_id:
            message_payload["threadId"] = thread_id

        draft = (
            gmail.users()
            .drafts()
            .create(userId="me", body={"message": message_payload})
            .execute()
        )
        msg = draft.get("message", {})
        return DraftEmailResult(
            gmail_draft_id=draft["id"],
            gmail_message_id=msg.get("id"),
            gmail_thread_id=msg.get("threadId"),
        )

    async def check_thread_reply(self, thread_id: str) -> ThreadReplyStatus:
        """Inspect a Gmail thread to detect external replies or delivery bounces."""
        my_email = await self.get_sender_email()
        return await asyncio.to_thread(
            self._check_thread_reply_sync,
            thread_id,
            my_email,
        )

    def _check_thread_reply_sync(
        self,
        thread_id: str,
        my_email: str,
    ) -> ThreadReplyStatus:
        creds = self.auth_manager.get_credentials()
        gmail = self._service_factory("gmail", "v1", creds)

        thread = (
            gmail.users()
            .threads()
            .get(
                userId="me",
                id=thread_id,
                format="metadata",
                metadataHeaders=["From", "Subject", "Date"],
            )
            .execute()
        )
        messages = thread.get("messages", [])
        my_addr = my_email.lower()

        is_bounce = False
        for msg in messages:
            headers = msg.get("payload", {}).get("headers", [])
            from_raw = _extract_header(headers, "From") or ""
            _, parsed_addr = email.utils.parseaddr(from_raw)
            sender_addr = parsed_addr.lower().strip()
            if not sender_addr or sender_addr == my_addr:
                continue

            if any(sender_addr.startswith(prefix) for prefix in _BOUNCE_SENDERS):
                is_bounce = True
                continue

            internal_ms = msg.get("internalDate")
            reply_dt: datetime | None = None
            if internal_ms:
                try:
                    reply_dt = datetime.fromtimestamp(int(internal_ms) / 1000.0, tz=timezone.utc)
                except (TypeError, ValueError):
                    reply_dt = None

            return ThreadReplyStatus(
                thread_id=thread_id,
                has_reply=True,
                is_bounce=False,
                reply_from=from_raw,
                reply_snippet=msg.get("snippet", ""),
                reply_date=reply_dt,
                message_count=len(messages),
            )

        return ThreadReplyStatus(
            thread_id=thread_id,
            has_reply=False,
            is_bounce=is_bounce,
            message_count=len(messages),
        )
