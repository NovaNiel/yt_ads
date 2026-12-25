"""Application entry point for scheduler worker and Telegram HITL bot."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import signal
import sys

from aiogram import Bot
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from app.config import Settings, get_settings
from app.database import create_engine_and_sessionmaker
from app.services.gemini_agent import GeminiAgentService
from app.services.gmail_sender import GmailSenderService
from app.services.google_auth import GoogleAuthManager
from app.services.lead_scraper import LeadScraperService
from app.services.mediakit_access import MediaKitAccessService
from app.services.pipeline import PipelineService
from app.services.telegram_bot import create_bot, create_dispatcher
from app.services.web_research_agent import WebResearchAgentService
from app.services.youtube_stats import YouTubeStatsService

logger = logging.getLogger(__name__)


def configure_logging(level_name: str) -> None:
    """Configure application-wide logging and tame noisy third-party loggers."""
    level = getattr(logging, level_name.upper(), logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        stream=sys.stdout,
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("googleapiclient.discovery_cache").setLevel(logging.ERROR)
    logging.getLogger("apscheduler").setLevel(logging.INFO)


def build_scheduler(
    pipeline: PipelineService,
    settings: Settings,
) -> AsyncIOScheduler:
    """Create and configure APScheduler with cron and interval jobs."""
    scheduler = AsyncIOScheduler(timezone=settings.timezone)

    scheduler.add_job(
        pipeline.run_stats_collection,
        trigger=CronTrigger.from_crontab(settings.stats_cron, timezone=settings.timezone),
        id="collect_youtube_stats",
        name="Weekly YouTube Analytics Snapshot",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=3600,
    )

    scheduler.add_job(
        pipeline.run_lead_discovery_and_outreach,
        trigger=CronTrigger.from_crontab(settings.leads_cron, timezone=settings.timezone),
        id="discover_and_pitch_leads",
        name="Competitor Lead Discovery & Pitching",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=3600,
    )

    if settings.web_research_enabled:
        scheduler.add_job(
            pipeline.run_web_research_and_outreach,
            trigger=CronTrigger.from_crontab(settings.web_research_cron, timezone=settings.timezone),
            id="discover_open_web_brands",
            name="Open-Web AI Brand Discovery & Pitching",
            max_instances=1,
            coalesce=True,
            misfire_grace_time=3600,
        )

    scheduler.add_job(
        pipeline.run_reply_check_and_followups,
        trigger=IntervalTrigger(hours=settings.replies_check_interval_hours),
        id="check_replies_and_followups",
        name="Gmail Reply Monitor & Follow-up Generator",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=1800,
    )

    scheduler.add_job(
        pipeline.run_send_queue_dispatch,
        trigger=IntervalTrigger(minutes=settings.send_queue_interval_minutes),
        id="dispatch_send_queue",
        name="Anti-Spam Email Queue Dispatcher",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=60,
    )

    return scheduler


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="YouTube Ads AI Agent Runner")
    parser.add_argument(
        "--mode",
        choices=("all", "worker", "bot"),
        default=None,
        help="Run mode: 'all' (default), 'worker' (scheduler only), or 'bot' (Telegram bot only).",
    )
    return parser.parse_args(argv)


async def run_app(mode: str) -> None:
    """Initialize services and run worker/bot loop until SIGINT or SIGTERM."""
    settings = get_settings()
    configure_logging(settings.log_level)

    logger.info("Starting youtube-ads-agent in mode=%s", mode)

    engine, session_factory = create_engine_and_sessionmaker(settings.database_url)
    auth_manager = GoogleAuthManager(settings.google_token_path)
    youtube_stats = YouTubeStatsService(settings, auth_manager)
    gemini_agent = GeminiAgentService(settings)
    lead_scraper = LeadScraperService(settings, auth_manager, gemini_agent)
    web_research_agent = WebResearchAgentService(settings, gemini_agent, lead_scraper)
    mediakit_access = MediaKitAccessService(settings)
    gmail_sender = GmailSenderService(
        auth_manager=auth_manager,
        sender_name=settings.sender_name,
    )

    bot: Bot | None = None
    if settings.telegram_bot_token:
        bot = create_bot(settings)
    elif mode in ("all", "bot"):
        raise RuntimeError("TELEGRAM_BOT_TOKEN must be configured to run the Telegram bot.")
    else:
        logger.warning("TELEGRAM_BOT_TOKEN is empty; worker notifications are disabled.")

    pipeline = PipelineService(
        settings=settings,
        session_factory=session_factory,
        youtube_stats=youtube_stats,
        lead_scraper=lead_scraper,
        gemini_agent=gemini_agent,
        gmail_sender=gmail_sender,
        bot=bot,
        web_research_agent=web_research_agent,
        mediakit_access=mediakit_access,
    )

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()

    def _signal_handler(sig: signal.Signals) -> None:
        logger.info("Received signal %s, initiating graceful shutdown...", sig.name)
        stop_event.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, _signal_handler, sig)

    scheduler: AsyncIOScheduler | None = None
    bot_task: asyncio.Task[None] | None = None
    dispatcher = None

    try:
        if mode in ("all", "worker"):
            scheduler = build_scheduler(pipeline, settings)
            scheduler.start()
            logger.info("APScheduler started with %d jobs.", len(scheduler.get_jobs()))

        if mode in ("all", "bot"):
            assert bot is not None
            dispatcher = create_dispatcher(pipeline, settings)
            await bot.delete_webhook(drop_pending_updates=False)
            bot_task = asyncio.create_task(
                dispatcher.start_polling(bot, handle_signals=False),
                name="telegram_bot_polling",
            )
            logger.info("Telegram HITL bot polling started.")

        if bot_task is not None:
            stop_waiter = asyncio.create_task(stop_event.wait(), name="stop_waiter")
            done, _ = await asyncio.wait(
                {bot_task, stop_waiter},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if bot_task in done and not stop_event.is_set():
                # Propagate unexpected polling failure
                bot_task.result()
            stop_waiter.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await stop_waiter
        else:
            await stop_event.wait()

    finally:
        logger.info("Shutting down services...")
        if dispatcher is not None and bot_task is not None and not bot_task.done():
            with contextlib.suppress(Exception):
                await dispatcher.stop_polling()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await asyncio.wait_for(bot_task, timeout=10.0)

        if scheduler is not None and scheduler.running:
            scheduler.shutdown(wait=False)

        if bot is not None:
            with contextlib.suppress(Exception):
                await bot.session.close()

        await web_research_agent.aclose()
        await lead_scraper.aclose()
        await gemini_agent.aclose()
        await engine.dispose()
        logger.info("Shutdown complete.")


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    settings = get_settings()
    mode = args.mode or settings.app_mode or "all"
    try:
        asyncio.run(run_app(mode))
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
