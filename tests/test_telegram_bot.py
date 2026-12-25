"""Tests for Module 4 (Telegram): HTML sanitizer, admin middleware, and HITL formatting."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram import Bot
from aiogram.types import CallbackQuery, Message, Update

from app.config import Settings
from app.models import Advertiser, OutreachEmail
from app.services.telegram_bot import (
    AdminOnlyMiddleware,
    ModerationCallback,
    build_moderation_keyboard,
    email_html_to_telegram_html,
    format_moderation_card,
)


def test_email_html_to_telegram_html_strips_unsupported_tags() -> None:
    raw = (
        "<p>Привет, команда <strong>Acme</strong>!</p>"
        "<ul><li>Просмотры: 15,000 &lt;avg&gt;</li></ul>"
        '<p>Кейс: <a href="https://youtube.com/watch?v=1">видео</a></p>'
    )
    rendered = email_html_to_telegram_html(raw)
    assert "<p>" not in rendered
    assert "<ul>" not in rendered
    assert "<b>Acme</b>" in rendered
    assert "• Просмотры: 15,000 &lt;avg&gt;" in rendered
    assert '<a href="https://youtube.com/watch?v=1">видео</a>' in rendered


def test_email_html_to_telegram_html_truncates_safely() -> None:
    raw = "<p><b>" + ("A" * 500) + "</b></p>"
    rendered = email_html_to_telegram_html(raw, max_len=100)
    assert len(rendered) <= 100
    assert rendered.endswith("…")
    assert "<b>" not in rendered


def test_build_moderation_keyboard_has_four_hitl_buttons() -> None:
    kb = build_moderation_keyboard(42)
    buttons = [btn for row in kb.inline_keyboard for btn in row]
    assert len(buttons) == 4
    texts = [b.text for b in buttons]
    assert texts == [
        "✅ Отправить",
        "📝 В черновики",
        "🔄 Перегенерировать",
        "❌ Отклонить",
    ]
    parsed = ModerationCallback.unpack(buttons[0].callback_data)
    assert parsed.action == "send"
    assert parsed.email_id == 42


def test_format_moderation_card_contains_key_fields() -> None:
    adv = Advertiser(
        id=7,
        brand_name="CloudHost",
        domain="cloudhost.dev",
        contact_email="ads@cloudhost.dev",
        relevance_score=9,
    )
    email = OutreachEmail(
        id=15,
        advertiser_id=7,
        step=1,
        subject="Нативная интеграция на DevTech Lab",
        body_html="<p>Здравствуйте! Предлагаем интеграцию.</p>",
        matched_video_url="https://www.youtube.com/watch?v=abc",
        reasoning="Высокое пересечение аудитории.",
    )
    card = format_moderation_card(email, adv)
    assert "CloudHost" in card
    assert "cloudhost.dev" in card
    assert "ads@cloudhost.dev" in card
    assert "9/10" in card
    assert "Нативная интеграция" in card
    assert "Высокое пересечение аудитории" in card


@pytest.mark.asyncio
async def test_admin_only_middleware_blocks_strangers(test_settings: Settings) -> None:
    middleware = AdminOnlyMiddleware(test_settings.telegram_admin_id)
    inner_handler = AsyncMock(return_value="ok")

    stranger_msg = MagicMock(spec=Message)
    stranger_msg.from_user = SimpleNamespace(id=111222333)
    stranger_msg.answer = AsyncMock()
    res_blocked = await middleware(inner_handler, stranger_msg, {})
    assert res_blocked is None
    inner_handler.assert_not_awaited()
    stranger_msg.answer.assert_awaited_once()

    stranger_cb = MagicMock(spec=CallbackQuery)
    stranger_cb.from_user = SimpleNamespace(id=111222333)
    stranger_cb.answer = AsyncMock()
    res_cb_blocked = await middleware(inner_handler, stranger_cb, {})
    assert res_cb_blocked is None
    stranger_cb.answer.assert_awaited_once_with("Доступ запрещён.", show_alert=True)

    admin_event = MagicMock(spec=Message)
    admin_event.from_user = SimpleNamespace(id=test_settings.telegram_admin_id)
    admin_event.answer = AsyncMock()
    res_allowed = await middleware(inner_handler, admin_event, {})
    assert res_allowed == "ok"
    inner_handler.assert_awaited_once()


@pytest.mark.asyncio
async def test_dispatcher_moderation_callbacks_and_fsm_regen(
    test_settings: Settings,
) -> None:
    from app.main import build_scheduler
    from app.services.pipeline import ActionResult
    from app.services.telegram_bot import create_dispatcher

    pipeline = MagicMock()
    pipeline.approve_email = AsyncMock(return_value=ActionResult(outcome="sent", advertiser_id=1))
    pipeline.draft_email = AsyncMock(return_value=ActionResult(outcome="drafted", advertiser_id=1))
    pipeline.reject_email = AsyncMock(return_value=True)
    pipeline.get_pending_email = AsyncMock(
        return_value=(
            OutreachEmail(id=10, advertiser_id=1, step=1, subject="Sub", body_html="<p>Hi</p>"),
            Advertiser(id=1, brand_name="Acme", domain="acme.io", contact_email="pr@acme.io"),
        )
    )
    pipeline.regenerate_email = AsyncMock(
        return_value=(
            OutreachEmail(
                id=10,
                advertiser_id=1,
                step=1,
                subject="New Sub",
                body_html="<p>Updated</p>",
                reasoning="Shortened per feedback",
            ),
            Advertiser(id=1, brand_name="Acme", domain="acme.io", contact_email="pr@acme.io"),
        )
    )
    pipeline.save_telegram_message_id = AsyncMock()
    pipeline.get_mediakit_url_for_advertiser = AsyncMock(return_value=None)

    # Verify build_scheduler wires all 5 jobs cleanly
    scheduler = build_scheduler(pipeline, test_settings)
    assert len(scheduler.get_jobs()) == 5

    dp = create_dispatcher(pipeline, test_settings)
    bot = AsyncMock(spec=Bot)
    bot.id = 123456
    bot.return_value = True
    bot.send_message = AsyncMock(return_value=SimpleNamespace(message_id=900))

    # 1. Test "send" callback
    cb_data = ModerationCallback(action="send", email_id=10).pack()
    update_send = Update.model_validate(
        {
            "update_id": 1,
            "callback_query": {
                "id": "cb1",
                "from": {"id": test_settings.telegram_admin_id, "is_bot": False, "first_name": "Admin"},
                "chat_instance": "ci1",
                "data": cb_data,
                "message": {
                    "message_id": 50,
                    "date": 1765700000,
                    "chat": {"id": test_settings.telegram_admin_id, "type": "private"},
                    "text": "Original card",
                },
            },
        }
    )
    await dp.feed_update(bot, update_send)
    pipeline.approve_email.assert_awaited_once_with(10)

    # 2. Test "regen" callback -> enters FSM -> user sends feedback -> regenerates & sends card
    regen_data = ModerationCallback(action="regen", email_id=10).pack()
    update_regen = Update.model_validate(
        {
            "update_id": 2,
            "callback_query": {
                "id": "cb2",
                "from": {"id": test_settings.telegram_admin_id, "is_bot": False, "first_name": "Admin"},
                "chat_instance": "ci1",
                "data": regen_data,
                "message": {
                    "message_id": 51,
                    "date": 1765700001,
                    "chat": {"id": test_settings.telegram_admin_id, "type": "private"},
                    "text": "Original card",
                },
            },
        }
    )
    await dp.feed_update(bot, update_regen)

    update_feedback = Update.model_validate(
        {
            "update_id": 3,
            "message": {
                "message_id": 52,
                "date": 1765700002,
                "chat": {"id": test_settings.telegram_admin_id, "type": "private"},
                "from": {"id": test_settings.telegram_admin_id, "is_bot": False, "first_name": "Admin"},
                "text": "Сделай короче и упомяни Mid-roll",
            },
        }
    )
    await dp.feed_update(bot, update_feedback)
    pipeline.regenerate_email.assert_awaited_once_with(
        email_id=10,
        feedback="Сделай короче и упомяни Mid-roll",
    )
    pipeline.save_telegram_message_id.assert_awaited_once_with(10, 900)


@pytest.mark.asyncio
async def test_dispatcher_web_research_and_mediakit_commands(
    test_settings: Settings,
) -> None:
    from datetime import datetime, timedelta, timezone

    from app.models import MediaKitAccessToken
    from app.services.telegram_bot import create_dispatcher

    tok_row = MediaKitAccessToken(
        id=5,
        token="tok_abc",
        label="Acme",
        allowed_sections=["overview", "pricing"],
        expires_at=datetime.now(timezone.utc) + timedelta(days=14),
        view_count=3,
    )

    pipeline = MagicMock()
    pipeline.run_web_research_and_outreach = AsyncMock(
        return_value={"scraped": 2, "qualified": 1, "rejected": 1, "pitches_created": 1}
    )
    pipeline.create_mediakit_link = AsyncMock(
        return_value=(tok_row, "https://stats.example.com/kit/tok_abc")
    )
    pipeline.list_mediakit_links = AsyncMock(return_value=[tok_row])
    pipeline.revoke_mediakit_link = AsyncMock(return_value=True)

    dp = create_dispatcher(pipeline, test_settings)
    bot = AsyncMock(spec=Bot)
    bot.id = 123456
    bot.return_value = True

    def _msg_update(uid: int, text: str) -> Update:
        return Update.model_validate(
            {
                "update_id": uid,
                "message": {
                    "message_id": uid + 100,
                    "date": 1765700000 + uid,
                    "chat": {"id": test_settings.telegram_admin_id, "type": "private"},
                    "from": {"id": test_settings.telegram_admin_id, "is_bot": False, "first_name": "Admin"},
                    "text": text,
                },
            }
        )

    await dp.feed_update(bot, _msg_update(10, "/run_web_research AI DevTools"))
    pipeline.run_web_research_and_outreach.assert_awaited_once_with(custom_query="AI DevTools")

    await dp.feed_update(bot, _msg_update(11, "/share_stats 12 overview,pricing 14"))
    pipeline.create_mediakit_link.assert_awaited_once_with(
        target="12",
        sections=["overview", "pricing"],
        ttl_days=14,
    )

    await dp.feed_update(bot, _msg_update(12, "/stats_links"))
    pipeline.list_mediakit_links.assert_awaited_once()

    await dp.feed_update(bot, _msg_update(13, "/revoke_stats 5"))
    pipeline.revoke_mediakit_link.assert_awaited_once_with(5)


