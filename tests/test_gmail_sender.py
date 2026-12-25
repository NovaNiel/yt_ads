"""Tests for Module 4 (Gmail): Sending, Drafting, Threading & Reply Detection."""

from __future__ import annotations

import base64
from email import message_from_bytes
from typing import Any
from unittest.mock import MagicMock

import pytest

from app.services.gmail_sender import GmailSenderService, build_raw_mime_message


def test_build_raw_mime_message_with_threading_headers() -> None:
    raw_b64 = build_raw_mime_message(
        to_email="pr@brand.io",
        subject="Re: Интеграция на канале",
        body_html="<p>Привет!<br>Короткий питч.</p>",
        from_header="Alex <alex@channel.io>",
        in_reply_to="<msg1@mail.gmail.com>",
        references="<msg1@mail.gmail.com>",
    )
    decoded = base64.urlsafe_b64decode(raw_b64.encode("ascii"))
    parsed = message_from_bytes(decoded)

    assert parsed["To"] == "pr@brand.io"
    assert parsed["In-Reply-To"] == "<msg1@mail.gmail.com>"
    assert parsed["References"] == "<msg1@mail.gmail.com>"
    assert parsed.is_multipart()
    parts = parsed.get_payload()
    assert len(parts) == 2
    assert parts[0].get_content_type() == "text/plain"
    assert "Привет!" in parts[0].get_payload(decode=True).decode("utf-8")
    assert parts[1].get_content_type() == "text/html"


@pytest.mark.asyncio
async def test_gmail_send_draft_and_reply_detection() -> None:
    fake_auth = MagicMock()
    fake_auth.get_credentials.return_value = MagicMock()

    fake_gmail = MagicMock()
    users = fake_gmail.users.return_value
    users.getProfile.return_value.execute.return_value = {"emailAddress": "me@channel.io"}
    users.messages.return_value.send.return_value.execute.return_value = {
        "id": "gm_msg_1",
        "threadId": "gm_thread_1",
    }
    users.messages.return_value.get.return_value.execute.return_value = {
        "id": "gm_msg_1",
        "payload": {"headers": [{"name": "Message-ID", "value": "<rfc1@mail.gmail.com>"}]},
    }
    users.drafts.return_value.create.return_value.execute.return_value = {
        "id": "draft_1",
        "message": {"id": "gm_draft_msg", "threadId": "gm_thread_2"},
    }

    sender = GmailSenderService(
        auth_manager=fake_auth,
        sender_name="Alex",
        service_factory=lambda *args: fake_gmail,
    )

    sent = await sender.send_email("pr@brand.io", "Subject", "<p>Body</p>")
    assert sent.gmail_message_id == "gm_msg_1"
    assert sent.gmail_thread_id == "gm_thread_1"
    assert sent.rfc_message_id == "<rfc1@mail.gmail.com>"

    draft = await sender.create_draft("pr@brand.io", "Subject", "<p>Draft</p>")
    assert draft.gmail_draft_id == "draft_1"

    # Case 1: Only my own message in thread -> no reply
    users.threads.return_value.get.return_value.execute.return_value = {
        "messages": [
            {
                "id": "m1",
                "payload": {"headers": [{"name": "From", "value": "Alex <me@channel.io>"}]},
            }
        ]
    }
    status_none = await sender.check_thread_reply("gm_thread_1")
    assert status_none.has_reply is False
    assert status_none.is_bounce is False

    # Case 2: Bounce from mailer-daemon
    users.threads.return_value.get.return_value.execute.return_value = {
        "messages": [
            {"id": "m1", "payload": {"headers": [{"name": "From", "value": "me@channel.io"}]}},
            {
                "id": "m2",
                "payload": {"headers": [{"name": "From", "value": "mailer-daemon@googlemail.com"}]},
            },
        ]
    }
    status_bounce = await sender.check_thread_reply("gm_thread_1")
    assert status_bounce.has_reply is False
    assert status_bounce.is_bounce is True

    # Case 3: Real reply from advertiser
    users.threads.return_value.get.return_value.execute.return_value = {
        "messages": [
            {"id": "m1", "payload": {"headers": [{"name": "From", "value": "me@channel.io"}]}},
            {
                "id": "m2",
                "internalDate": "1765700000000",
                "snippet": "Интересно, пришлите медиакит",
                "payload": {"headers": [{"name": "From", "value": "Maria <pr@brand.io>"}]},
            },
        ]
    }
    status_reply = await sender.check_thread_reply("gm_thread_1")
    assert status_reply.has_reply is True
    assert status_reply.reply_from == "Maria <pr@brand.io>"
    assert "Интересно" in (status_reply.reply_snippet or "")
