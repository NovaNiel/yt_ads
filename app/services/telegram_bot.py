"""Module 4 (Telegram): Human-in-the-Loop Moderation Bot & Notifications."""

from __future__ import annotations

import html
import logging
from typing import TYPE_CHECKING, Any, Awaitable, Callable

from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandObject
from aiogram.filters.callback_data import CallbackData
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    TelegramObject,
)
from bs4 import BeautifulSoup, NavigableString, Tag

from app.config import Settings
from app.models import (
    Advertiser,
    DiscoverySource,
    MediaKitAccessToken,
    OutreachEmail,
)
from app.schemas import ThreadReplyStatus

if TYPE_CHECKING:
    from app.services.pipeline import PipelineService

logger = logging.getLogger(__name__)


class ModerationCallback(CallbackData, prefix="mod"):
    """Inline button callback payload for pitch approval workflow."""

    action: str
    email_id: int


class RegenerationState(StatesGroup):
    """FSM state for collecting owner feedback before regenerating a pitch."""

    waiting_for_feedback = State()


class AdminOnlyMiddleware(BaseMiddleware):
    """Restricts all Telegram interactions exclusively to TELEGRAM_ADMIN_ID."""

    def __init__(self, admin_id: int) -> None:
        self.admin_id = admin_id

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        user = getattr(event, "from_user", None)
        if user is None or self.admin_id <= 0 or user.id != self.admin_id:
            if isinstance(event, CallbackQuery):
                await event.answer("Доступ запрещён.", show_alert=True)
            elif isinstance(event, Message):
                await event.answer("⛔ Доступ разрешён только владельцу канала.")
            return None
        return await handler(event, data)


def _render_node_to_telegram_html(node: Any) -> str:
    if isinstance(node, NavigableString):
        return html.escape(str(node), quote=False)
    if not isinstance(node, Tag):
        return ""

    name = node.name.lower()
    if name in ("script", "style", "head"):
        return ""
    if name == "br":
        return "\n"

    inner = "".join(_render_node_to_telegram_html(child) for child in node.children)

    if name in ("b", "strong"):
        return f"<b>{inner}</b>"
    if name in ("i", "em"):
        return f"<i>{inner}</i>"
    if name in ("u", "ins"):
        return f"<u>{inner}</u>"
    if name in ("s", "strike", "del"):
        return f"<s>{inner}</s>"
    if name == "code":
        return f"<code>{inner}</code>"
    if name == "a":
        href = str(node.get("href") or "").strip()
        if href.startswith(("http://", "https://", "mailto:")):
            safe_href = html.escape(href, quote=True)
            return f'<a href="{safe_href}">{inner or safe_href}</a>'
        return inner
    if name == "li":
        cleaned = inner.strip()
        return f"• {cleaned}\n" if cleaned else ""
    if name in ("ul", "ol"):
        return f"\n{inner.strip()}\n" if inner.strip() else ""
    if name in ("p", "div", "h1", "h2", "h3", "h4", "h5", "h6"):
        cleaned = inner.strip()
        return f"{cleaned}\n\n" if cleaned else ""
    return inner


def email_html_to_telegram_html(raw_html: str, max_len: int = 2400) -> str:
    """Convert email HTML into safe Telegram HTML without dangling tags."""
    soup = BeautifulSoup(raw_html or "", "html.parser")
    rendered = _render_node_to_telegram_html(soup).strip()
    while "\n\n\n" in rendered:
        rendered = rendered.replace("\n\n\n", "\n\n")

    if len(rendered) <= max_len:
        return rendered

    # Safe truncation: strip HTML tags and escape plain text so tags can never break
    plain = soup.get_text("\n", strip=True)
    if len(plain) > max_len - 20:
        plain = plain[: max_len - 20].rstrip() + "…"
    return html.escape(plain, quote=False)


def build_moderation_keyboard(email_id: int) -> InlineKeyboardMarkup:
    """Build HITL inline keyboard for pitch review."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✅ Отправить",
                    callback_data=ModerationCallback(action="send", email_id=email_id).pack(),
                ),
                InlineKeyboardButton(
                    text="📝 В черновики",
                    callback_data=ModerationCallback(action="draft", email_id=email_id).pack(),
                ),
            ],
            [
                InlineKeyboardButton(
                    text="🔄 Перегенерировать",
                    callback_data=ModerationCallback(action="regen", email_id=email_id).pack(),
                ),
                InlineKeyboardButton(
                    text="❌ Отклонить",
                    callback_data=ModerationCallback(action="reject", email_id=email_id).pack(),
                ),
            ],
        ]
    )


def format_moderation_card(
    email: OutreachEmail,
    advertiser: Advertiser,
    mediakit_url: str | None = None,
) -> str:
    """Format pitch or follow-up details as a Telegram HTML moderation card."""
    header = (
        f"🔁 <b>Follow-up письмо #{email.id}</b>"
        if email.step > 1
        else f"🆕 <b>Черновик питча #{email.id}</b>"
    )
    email_display = (
        f"<code>{html.escape(advertiser.contact_email)}</code>"
        if advertiser.contact_email
        else f"⚠️ <i>не найден</i> (задайте: <code>/set_email {advertiser.id} email@domain.com</code>)"
    )
    score_display = (
        f"{advertiser.relevance_score}/10"
        if advertiser.relevance_score is not None
        else "—"
    )
    source_badge = (
        "🌐 Веб-поиск (OSINT)"
        if getattr(advertiser, "discovery_source", None) == DiscoverySource.WEB_RESEARCH.value
        else "📺 Конкурент YouTube"
    )
    body_preview = email_html_to_telegram_html(email.body_html, max_len=2100)
    matched_line = (
        f"🎬 <b>Кейс:</b> {html.escape(email.matched_video_url)}\n"
        if email.matched_video_url
        else ""
    )
    kit_line = (
        f"📊 <b>Live Media Kit:</b> {html.escape(mediakit_url)}\n"
        if mediakit_url
        else ""
    )
    evidence_line = (
        f"🔎 <b>Сигнал:</b> {html.escape(advertiser.research_evidence)}\n"
        if getattr(advertiser, "research_evidence", None)
        else ""
    )
    reasoning_line = (
        f"\n💡 <b>Почему этот оффер:</b> {html.escape(email.reasoning)}"
        if email.reasoning
        else ""
    )

    return (
        f"{header}\n\n"
        f"🏢 <b>Бренд:</b> {html.escape(advertiser.brand_name)} (ID: {advertiser.id})\n"
        f"🧭 <b>Источник:</b> {source_badge}\n"
        f"{evidence_line}"
        f"🌐 <b>Домен:</b> {html.escape(advertiser.domain)}\n"
        f"📧 <b>Email:</b> {email_display}\n"
        f"⭐ <b>Релевантность:</b> {score_display}\n"
        f"{matched_line}"
        f"{kit_line}"
        f"✉️ <b>Тема:</b> {html.escape(email.subject)}\n\n"
        f"<b>Текст письма:</b>\n"
        f"<blockquote>{body_preview}</blockquote>"
        f"{reasoning_line}"
    )


def create_bot(settings: Settings) -> Bot:
    """Create configured aiogram Bot instance."""
    return Bot(
        token=settings.telegram_bot_token,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )


async def send_pitch_for_approval(
    bot: Bot,
    admin_chat_id: int,
    email: OutreachEmail,
    advertiser: Advertiser,
    mediakit_url: str | None = None,
) -> int:
    """Send pitch card with HITL inline keyboard to channel owner and return message_id."""
    text = format_moderation_card(email, advertiser, mediakit_url=mediakit_url)
    msg = await bot.send_message(
        chat_id=admin_chat_id,
        text=text,
        reply_markup=build_moderation_keyboard(email.id),
        disable_web_page_preview=True,
    )
    return msg.message_id


async def notify_mediakit_viewed(
    bot: Bot,
    admin_chat_id: int,
    token_row: MediaKitAccessToken,
) -> None:
    """Notify admin in Telegram when an advertiser opens their scoped Live Media Kit."""
    scopes = ", ".join(token_row.allowed_sections or [])
    text = (
        f"👀 <b>Рекламодатель открыл Live Media Kit!</b>\n\n"
        f"🏢 <b>Получатель:</b> {html.escape(token_row.label)}\n"
        f"🔑 <b>Токен ID:</b> {token_row.id} • <b>Просмотров:</b> {token_row.view_count}\n"
        f"🛡 <b>Доступные разделы:</b> {html.escape(scopes)}"
    )
    await bot.send_message(chat_id=admin_chat_id, text=text, disable_web_page_preview=True)


async def notify_reply_received(
    bot: Bot,
    admin_chat_id: int,
    advertiser: Advertiser,
    email: OutreachEmail,
    reply: ThreadReplyStatus,
) -> None:
    """Notify admin in Telegram when an advertiser replies in Gmail."""
    text = (
        f"🎉 <b>Получен ответ от рекламодателя!</b>\n\n"
        f"🏢 <b>Бренд:</b> {html.escape(advertiser.brand_name)} ({html.escape(advertiser.domain)})\n"
        f"👤 <b>От:</b> {html.escape(reply.reply_from or advertiser.contact_email or 'unknown')}\n"
        f"✉️ <b>Тема:</b> {html.escape(email.subject)}\n"
        f"💬 <b>Фрагмент:</b> {html.escape(reply.reply_snippet or '—')}\n\n"
        f"<i>Follow-up напоминания автоматически отменены.</i>"
    )
    await bot.send_message(chat_id=admin_chat_id, text=text, disable_web_page_preview=True)


async def notify_email_sent(
    bot: Bot,
    admin_chat_id: int,
    advertiser: Advertiser,
    email: OutreachEmail,
) -> None:
    """Notify admin when a queued email has been dispatched via Gmail."""
    text = (
        f"📤 <b>Письмо из очереди отправлено</b>\n\n"
        f"🏢 <b>Бренд:</b> {html.escape(advertiser.brand_name)}\n"
        f"📧 <b>Кому:</b> <code>{html.escape(advertiser.contact_email or '')}</code>\n"
        f"✉️ <b>Тема:</b> {html.escape(email.subject)}"
    )
    await bot.send_message(chat_id=admin_chat_id, text=text, disable_web_page_preview=True)


async def notify_bounce(
    bot: Bot,
    admin_chat_id: int,
    advertiser: Advertiser,
    email: OutreachEmail,
) -> None:
    """Notify admin about a bounced/undelivered email."""
    text = (
        f"⚠️ <b>Письмо не доставлено (Bounce)</b>\n\n"
        f"🏢 <b>Бренд:</b> {html.escape(advertiser.brand_name)} (ID: {advertiser.id})\n"
        f"📧 <b>Адрес:</b> <code>{html.escape(advertiser.contact_email or '')}</code>\n"
        f"✉️ <b>Тема:</b> {html.escape(email.subject)}\n\n"
        f"<i>Автоматические follow-up для этого бренда остановлены. "
        f"Вы можете задать другой email: /set_email {advertiser.id} new@domain.com</i>"
    )
    await bot.send_message(chat_id=admin_chat_id, text=text, disable_web_page_preview=True)


def create_dispatcher(
    pipeline: PipelineService,
    settings: Settings,
) -> Dispatcher:
    """Build aiogram Dispatcher with admin middleware, HITL callbacks, and management commands."""
    dp = Dispatcher(storage=MemoryStorage())
    router = Router()

    middleware = AdminOnlyMiddleware(settings.telegram_admin_id)
    router.message.middleware(middleware)
    router.callback_query.middleware(middleware)

    @router.message(Command("start", "help"))
    async def cmd_help(message: Message) -> None:
        await message.answer(
            "🤖 <b>YouTube Ads Agent — Панель управления</b>\n\n"
            "Доступные команды:\n"
            "• /status — текущая статистика воронки, очереди и ссылок\n"
            "• /stats — последний снимок аналитики YouTube-канала\n"
            "• /competitors — список отслеживаемых конкурентов\n"
            "• /add_competitor @handle — добавить канал конкурента\n"
            "• /set_email &lt;adv_id&gt; &lt;email&gt; — указать/обновить email бренда\n"
            "• /run_stats — обновить аналитику канала сейчас\n"
            "• /run_leads — поиск спонсоров у конкурентов и генерация питчей\n"
            "• /run_web_research [запрос] — AI-поиск брендов по открытому интернету\n"
            "• /share_stats &lt;id_или_бренд&gt; [разделы] [дни] — выдать доступ к Live Media Kit\n"
            "• /stats_links — активные ссылки доступа к статистике и просмотры\n"
            "• /revoke_stats &lt;token_id&gt; — отозвать доступ по токену\n"
            "• /run_replies — проверить ответы в Gmail и follow-up"
        )

    @router.message(Command("status"))
    async def cmd_status(message: Message) -> None:
        summary = await pipeline.get_status_summary()
        await message.answer(
            "📊 <b>Статус пайплайна</b>\n\n"
            f"🏢 Рекламодателей всего: <b>{summary['total_advertisers']}</b> "
            f"(🌐 из веба: {summary.get('web_research_advertisers', 0)})\n"
            f"  • Новые / Квалифицированы: {summary['new_advertisers']} / {summary['qualified_advertisers']}\n"
            f"  • В работе / Ответили: {summary['in_progress_advertisers']} / {summary['replied_advertisers']}\n"
            f"  • Отклонены: {summary['rejected_advertisers']}\n\n"
            f"✉️ Письма:\n"
            f"  • На модерации: <b>{summary['pending_approval']}</b>\n"
            f"  • В очереди отправки: <b>{summary['queued_emails']}</b>\n"
            f"  • Отправлено сегодня: <b>{summary['sent_today']}/{summary['max_daily_emails']}</b>\n"
            f"  • Отправлено всего: {summary['sent_total']}\n"
            f"  • В черновиках Gmail: {summary['drafted_total']}\n\n"
            f"📊 Live Media Kit:\n"
            f"  • Активных ссылок: <b>{summary.get('active_mediakit_links', 0)}</b> "
            f"(просмотров: {summary.get('total_mediakit_views', 0)})"
        )

    @router.message(Command("stats"))
    async def cmd_stats(message: Message) -> None:
        snap = await pipeline.get_latest_snapshot()
        if snap is None:
            await message.answer("Снимков аналитики пока нет. Запустите /run_stats.")
            return
        p28 = snap.demographics_json.get("period_28d", {})
        countries = p28.get("top_countries", [])
        countries_str = ", ".join(
            f"{c.get('country')} ({c.get('share_percent', 0)}%)" for c in countries[:5]
        ) or "нет данных"
        await message.answer(
            "📈 <b>Последняя аналитика канала</b>\n\n"
            f"👥 Подписчики: <b>{snap.subscribers:,}</b>\n"
            f"🎬 Средние просмотры (10 длинных видео): <b>{snap.avg_views_10:,}</b>\n"
            f"📅 Просмотры за 28 дней: <b>{p28.get('views', 0):,}</b>\n"
            f"⏱ Среднее удержание (28 дн.): <b>{p28.get('average_view_percentage', 0)}%</b>\n"
            f"🌍 Топ-5 стран: {html.escape(countries_str)}"
        )

    @router.message(Command("competitors"))
    async def cmd_competitors(message: Message) -> None:
        competitors = await pipeline.list_competitors()
        if not competitors:
            await message.answer("Список конкурентов пуст. Добавьте через /add_competitor @handle.")
            return
        lines = [
            f"• <code>{html.escape(c.identifier)}</code> — {html.escape(c.title or 'не определён')} "
            f"({'активен' if c.is_active else 'выкл'})"
            for c in competitors
        ]
        await message.answer("🎯 <b>Каналы-конкуренты:</b>\n\n" + "\n".join(lines))

    @router.message(Command("add_competitor"))
    async def cmd_add_competitor(message: Message, command: CommandObject) -> None:
        arg = (command.args or "").strip()
        if not arg:
            await message.answer("Использование: <code>/add_competitor @channel_handle</code>")
            return
        comp = await pipeline.add_competitor(arg)
        await message.answer(
            f"✅ Канал <code>{html.escape(comp.identifier)}</code> добавлен в мониторинг."
        )

    @router.message(Command("set_email"))
    async def cmd_set_email(message: Message, command: CommandObject) -> None:
        parts = (command.args or "").split()
        if len(parts) != 2 or not parts[0].isdigit() or "@" not in parts[1]:
            await message.answer("Использование: <code>/set_email &lt;advertiser_id&gt; &lt;email&gt;</code>")
            return
        adv_id = int(parts[0])
        new_email = parts[1].strip().lower()
        updated = await pipeline.update_advertiser_email(adv_id, new_email)
        if not updated:
            await message.answer(f"❌ Рекламодатель с ID {adv_id} не найден.")
            return
        await message.answer(
            f"✅ Email для <b>{html.escape(updated.brand_name)}</b> обновлён: "
            f"<code>{html.escape(new_email)}</code>"
        )

    @router.message(Command("run_stats"))
    async def cmd_run_stats(message: Message) -> None:
        await message.answer("⏳ Собираю актуальную аналитику YouTube-канала...")
        try:
            snap = await pipeline.run_stats_collection()
            await message.answer(
                f"✅ Снимок аналитики обновлён (ID {snap.id}): "
                f"подписчики {snap.subscribers:,}, средние просмотры {snap.avg_views_10:,}."
            )
        except Exception as exc:
            logger.exception("Manual /run_stats failed: %s", exc)
            await message.answer(f"❌ Ошибка сбора аналитики: {html.escape(str(exc))}")

    @router.message(Command("run_leads"))
    async def cmd_run_leads(message: Message) -> None:
        await message.answer("⏳ Запускаю поиск спонсоров у конкурентов и генерацию питчей...")
        try:
            res = await pipeline.run_lead_discovery_and_outreach()
            await message.answer(
                "✅ Поиск лидов завершён:\n"
                f"• Найдено новых брендов: {res['scraped']}\n"
                f"• Прошли квалификацию: {res['qualified']}\n"
                f"• Отклонено AI: {res['rejected']}\n"
                f"• Отправлено на модерацию: {res['pitches_created']}"
            )
        except Exception as exc:
            logger.exception("Manual /run_leads failed: %s", exc)
            await message.answer(f"❌ Ошибка поиска лидов: {html.escape(str(exc))}")

    @router.message(Command("run_web_research"))
    async def cmd_run_web_research(message: Message, command: CommandObject) -> None:
        custom_query = (command.args or "").strip() or None
        await message.answer(
            "🌐 Запускаю AI-агента поиска рекламодателей по открытому интернету..."
        )
        try:
            res = await pipeline.run_web_research_and_outreach(custom_query=custom_query)
            await message.answer(
                "✅ Открытый веб-поиск завершён:\n"
                f"• Найдено новых брендов: {res['scraped']}\n"
                f"• Прошли квалификацию: {res['qualified']}\n"
                f"• Отклонено AI: {res['rejected']}\n"
                f"• Отправлено на модерацию: {res['pitches_created']}"
            )
        except Exception as exc:
            logger.exception("Manual /run_web_research failed: %s", exc)
            await message.answer(f"❌ Ошибка веб-поиска: {html.escape(str(exc))}")

    @router.message(Command("share_stats"))
    async def cmd_share_stats(message: Message, command: CommandObject) -> None:
        parts = (command.args or "").split()
        if not parts:
            await message.answer(
                "Использование: <code>/share_stats &lt;adv_id_или_бренд&gt; [разделы] [дни]</code>\n\n"
                "Доступные разделы: <code>overview,geography,demographics,case_studies,pricing,calculator,ai_assistant</code>\n"
                "Пример: <code>/share_stats 12 overview,geography,pricing 14</code>"
            )
            return

        target = parts[0]
        sections: list[str] | None = None
        ttl_days: int | None = None
        if len(parts) >= 2:
            if parts[1].isdigit():
                ttl_days = int(parts[1])
            else:
                sections = [s.strip() for s in parts[1].split(",") if s.strip()]
        if len(parts) >= 3 and parts[2].isdigit():
            ttl_days = int(parts[2])

        try:
            tok_row, url = await pipeline.create_mediakit_link(
                target=target,
                sections=sections,
                ttl_days=ttl_days,
            )
        except Exception as exc:
            await message.answer(f"❌ Не удалось создать ссылку: {html.escape(str(exc))}")
            return

        scopes_str = ", ".join(tok_row.allowed_sections or [])
        exp_str = tok_row.expires_at.strftime("%Y-%m-%d")
        link_display = (
            html.escape(url)
            if url
            else f"<code>/kit/{html.escape(tok_row.token)}</code> (задайте PORTAL_PUBLIC_BASE_URL в .env)"
        )
        await message.answer(
            "🔗 <b>Доступ к Live Media Kit создан</b>\n\n"
            f"🆔 <b>ID токена:</b> {tok_row.id}\n"
            f"🏢 <b>Получатель:</b> {html.escape(tok_row.label)}\n"
            f"🛡 <b>Разделы:</b> {html.escape(scopes_str)}\n"
            f"⏳ <b>Действует до:</b> {exp_str}\n"
            f"🌐 <b>Ссылка:</b> {link_display}",
            disable_web_page_preview=True,
        )

    @router.message(Command("stats_links"))
    async def cmd_stats_links(message: Message) -> None:
        tokens = await pipeline.list_mediakit_links()
        if not tokens:
            await message.answer(
                "Активных ссылок Live Media Kit нет. Создайте через /share_stats."
            )
            return
        lines = [
            f"• <b>#{t.id}</b> — {html.escape(t.label)} | 👁 {t.view_count} | "
            f"до {t.expires_at.strftime('%Y-%m-%d')} | "
            f"<code>{html.escape(','.join(t.allowed_sections or []))}</code>"
            for t in tokens
        ]
        await message.answer(
            "🔗 <b>Активные ссылки Live Media Kit:</b>\n\n"
            + "\n".join(lines)
            + "\n\nДля отзыва используйте: <code>/revoke_stats &lt;id&gt;</code>"
        )

    @router.message(Command("revoke_stats"))
    async def cmd_revoke_stats(message: Message, command: CommandObject) -> None:
        arg = (command.args or "").strip()
        if not arg.isdigit():
            await message.answer("Использование: <code>/revoke_stats &lt;token_id&gt;</code>")
            return
        ok = await pipeline.revoke_mediakit_link(int(arg))
        if not ok:
            await message.answer(f"❌ Токен #{arg} не найден.")
            return
        await message.answer(f"🔒 Доступ по токену #{arg} отозван.")

    @router.message(Command("run_replies"))
    async def cmd_run_replies(message: Message) -> None:
        await message.answer("⏳ Проверяю ответы в Gmail и просроченные follow-up...")
        try:
            res = await pipeline.run_reply_check_and_followups()
            await message.answer(
                "✅ Проверка завершена:\n"
                f"• Проверено тредов: {res['threads_checked']}\n"
                f"• Новых ответов: {res['replies_found']}\n"
                f"• Подготовлено follow-up: {res['followups_created']}"
            )
        except Exception as exc:
            logger.exception("Manual /run_replies failed: %s", exc)
            await message.answer(f"❌ Ошибка проверки ответов: {html.escape(str(exc))}")

    @router.callback_query(ModerationCallback.filter())
    async def handle_moderation_callback(
        callback: CallbackQuery,
        callback_data: ModerationCallback,
        state: FSMContext,
    ) -> None:
        action = callback_data.action
        email_id = callback_data.email_id

        if action == "send":
            result = await pipeline.approve_email(email_id)
            if result.outcome == "missing_email":
                await callback.answer(
                    f"У бренда нет email. Задайте его командой /set_email {result.advertiser_id} email@domain.com",
                    show_alert=True,
                )
                return
            if result.outcome in ("not_found", "already_processed"):
                await callback.answer(result.detail or "Заявка уже обработана.", show_alert=True)
                if callback.message:
                    await callback.message.edit_reply_markup(reply_markup=None)
                return

            if result.outcome == "sent":
                status_line = "\n\n✅ <b>Одобрено и отправлено через Gmail!</b>"
                toast = "Письмо отправлено!"
            else:
                when_str = (
                    result.scheduled_send_at.strftime("%Y-%m-%d %H:%M UTC")
                    if result.scheduled_send_at
                    else "по расписанию"
                )
                status_line = f"\n\n⏳ <b>Одобрено и поставлено в очередь</b> ({when_str})"
                toast = "Поставлено в очередь отправки!"

            await callback.answer(toast)
            if callback.message:
                base_text = callback.message.html_text or callback.message.text or ""
                await callback.message.edit_text(
                    base_text + status_line,
                    reply_markup=None,
                    disable_web_page_preview=True,
                )
            return

        if action == "draft":
            result = await pipeline.draft_email(email_id)
            if result.outcome == "missing_email":
                await callback.answer(
                    f"У бренда нет email. Задайте его командой /set_email {result.advertiser_id} email@domain.com",
                    show_alert=True,
                )
                return
            if result.outcome in ("not_found", "already_processed"):
                await callback.answer(result.detail or "Заявка уже обработана.", show_alert=True)
                if callback.message:
                    await callback.message.edit_reply_markup(reply_markup=None)
                return

            await callback.answer("Сохранено в черновики Gmail!")
            if callback.message:
                base_text = callback.message.html_text or callback.message.text or ""
                await callback.message.edit_text(
                    base_text + "\n\n📝 <b>Сохранено в черновики Gmail.</b>",
                    reply_markup=None,
                    disable_web_page_preview=True,
                )
            return

        if action == "reject":
            ok = await pipeline.reject_email(email_id)
            if not ok:
                await callback.answer("Заявка уже обработана или не найдена.", show_alert=True)
                if callback.message:
                    await callback.message.edit_reply_markup(reply_markup=None)
                return
            await callback.answer("Отклонено.")
            if callback.message:
                base_text = callback.message.html_text or callback.message.text or ""
                await callback.message.edit_text(
                    base_text + "\n\n❌ <b>Отклонено владельцем.</b>",
                    reply_markup=None,
                    disable_web_page_preview=True,
                )
            return

        if action == "regen":
            pair = await pipeline.get_pending_email(email_id)
            if pair is None:
                await callback.answer("Черновик уже обработан или не найден.", show_alert=True)
                if callback.message:
                    await callback.message.edit_reply_markup(reply_markup=None)
                return
            await state.set_state(RegenerationState.waiting_for_feedback)
            await state.update_data(email_id=email_id)
            await callback.answer()
            if callback.message:
                await callback.message.answer(
                    f"🔄 Введите замечания для перегенерации письма #{email_id} "
                    f"(например: <i>сделай короче, добавь акцент на Mid-roll</i>).\n"
                    f"Отправьте <code>-</code> для перегенерации без комментариев или /cancel для отмены."
                )

    @router.message(RegenerationState.waiting_for_feedback, F.text)
    async def handle_regeneration_feedback(
        message: Message,
        state: FSMContext,
    ) -> None:
        raw_text = (message.text or "").strip()
        if raw_text.lower() == "/cancel":
            await state.clear()
            await message.answer("Отменено.")
            return

        data = await state.get_data()
        email_id = data.get("email_id")
        await state.clear()

        if not email_id:
            await message.answer("Не найден ID письма для перегенерации.")
            return

        feedback = None if raw_text in {"-", "/skip"} else raw_text
        await message.answer("⏳ Перегенерирую письмо с помощью Gemini...")

        try:
            updated_email, advertiser = await pipeline.regenerate_email(
                email_id=int(email_id),
                feedback=feedback,
            )
        except Exception as exc:
            logger.exception("Pitch regeneration failed for email %s: %s", email_id, exc)
            await message.answer(f"❌ Не удалось перегенерировать письмо: {html.escape(str(exc))}")
            return

        bot_instance = message.bot
        if bot_instance is not None:
            raw_kit_url = None
            if hasattr(pipeline, "get_mediakit_url_for_advertiser"):
                candidate = await pipeline.get_mediakit_url_for_advertiser(advertiser.id)
                if isinstance(candidate, str) and candidate:
                    raw_kit_url = candidate
            tg_msg_id = await send_pitch_for_approval(
                bot=bot_instance,
                admin_chat_id=settings.telegram_admin_id,
                email=updated_email,
                advertiser=advertiser,
                mediakit_url=raw_kit_url,
            )
            await pipeline.save_telegram_message_id(updated_email.id, tg_msg_id)

    dp.include_router(router)
    return dp
