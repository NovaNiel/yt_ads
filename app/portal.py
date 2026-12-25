"""FastAPI Interactive Live Media Kit Portal for Prospective Advertisers."""

from __future__ import annotations

import contextlib
import html
import logging
from contextlib import asynccontextmanager
from typing import AsyncIterator

from aiogram import Bot
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings, get_settings
from app.database import create_engine_and_sessionmaker
from app.models import ChannelSnapshot
from app.schemas import (
    MediaKitQuestionRequest,
    MediaKitQuestionResponse,
    PublicMediaKitData,
)
from app.services.gemini_agent import GeminiAgentService
from app.services.mediakit_access import MediaKitAccessService
from app.services.telegram_bot import create_bot, notify_mediakit_viewed

logger = logging.getLogger(__name__)


def _render_error_page(status_code: int, title: str, subtitle: str) -> str:
    return f"""<!DOCTYPE html>
<html lang="ru">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>{html.escape(title)}</title>
  <style>
    body {{
      margin: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      background: #0b1020; color: #e2e8f0; display: grid; place-items: center; min-height: 100vh;
    }}
    .card {{
      max-width: 480px; background: #131b31; border: 1px solid #26314f;
      border-radius: 16px; padding: 32px; text-align: center; box-shadow: 0 20px 50px rgba(0,0,0,0.45);
    }}
    h1 {{ margin: 0 0 12px; font-size: 24px; color: #f8fafc; }}
    p {{ margin: 0; color: #94a3b8; line-height: 1.6; }}
    .code {{ font-size: 13px; color: #64748b; margin-bottom: 12px; }}
  </style>
</head>
<body>
  <div class="card">
    <div class="code">HTTP {status_code}</div>
    <h1>{html.escape(title)}</h1>
    <p>{html.escape(subtitle)}</p>
  </div>
</body>
</html>"""


def _render_landing_page(channel_name: str) -> str:
    safe_channel = html.escape(channel_name)
    return f"""<!DOCTYPE html>
<html lang="ru">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Live Media Kit — {safe_channel}</title>
  <style>
    body {{
      margin: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      background: #0b1020; color: #e2e8f0; display: grid; place-items: center; min-height: 100vh;
    }}
    .card {{
      max-width: 520px; background: #131b31; border: 1px solid #26314f;
      border-radius: 16px; padding: 36px; text-align: center; box-shadow: 0 20px 50px rgba(0,0,0,0.45);
    }}
    .badge {{
      display: inline-block; padding: 4px 12px; border-radius: 999px;
      background: rgba(34,211,238,0.14); color: #22d3ee;
      font-size: 12px; font-weight: 600; letter-spacing: 0.04em; margin-bottom: 14px;
    }}
    h1 {{ margin: 0 0 12px; font-size: 26px; color: #f8fafc; }}
    p {{ margin: 0; color: #94a3b8; line-height: 1.6; }}
  </style>
</head>
<body>
  <div class="card">
    <div class="badge">LIVE MEDIA KIT</div>
    <h1>{safe_channel}</h1>
    <p>Интерактивная аналитика канала доступна по персональной ссылке <code>/kit/&lt;token&gt;</code>, которую выдаёт менеджер канала.</p>
  </div>
</body>
</html>"""


def _render_portal_html(token: str, channel_name: str, recipient_label: str) -> str:
    safe_token = html.escape(token, quote=True)
    safe_channel = html.escape(channel_name)
    safe_recipient = html.escape(recipient_label)
    return f"""<!DOCTYPE html>
<html lang="ru">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Live Media Kit — {safe_channel}</title>
  <style>
    :root {{
      --bg: #0a0f1e;
      --surface: #121a30;
      --surface-2: #192340;
      --border: #27345a;
      --text: #f1f5f9;
      --muted: #94a3b8;
      --accent: #6366f1;
      --accent-2: #22d3ee;
      --good: #34d399;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Inter, sans-serif;
      background: radial-gradient(circle at top right, #1b254b 0%, var(--bg) 55%);
      color: var(--text);
      line-height: 1.5;
    }}
    .container {{ max-width: 1080px; margin: 0 auto; padding: 32px 20px 64px; }}
    .hero {{
      background: linear-gradient(135deg, rgba(99,102,241,0.16), rgba(34,211,238,0.08));
      border: 1px solid var(--border);
      border-radius: 20px;
      padding: 28px;
      margin-bottom: 24px;
    }}
    .badge {{
      display: inline-block; padding: 4px 10px; border-radius: 999px;
      background: rgba(34,211,238,0.14); color: var(--accent-2);
      font-size: 12px; font-weight: 600; letter-spacing: 0.03em; margin-bottom: 10px;
    }}
    h1 {{ margin: 0 0 8px; font-size: 28px; }}
    .sub {{ color: var(--muted); margin: 0; font-size: 15px; }}
    .meta-row {{
      display: flex; flex-wrap: wrap; gap: 16px; margin-top: 16px; font-size: 13px; color: var(--muted);
    }}
    .toolbar {{
      display: flex; justify-content: space-between; align-items: center;
      flex-wrap: wrap; gap: 12px; margin-bottom: 20px;
    }}
    .tabs {{ display: inline-flex; background: var(--surface); border: 1px solid var(--border); border-radius: 10px; padding: 4px; }}
    .tab-btn {{
      border: 0; background: transparent; color: var(--muted); padding: 8px 14px;
      border-radius: 8px; cursor: pointer; font-weight: 600; font-size: 13px;
    }}
    .tab-btn.active {{ background: var(--accent); color: #fff; }}
    .grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(210px, 1fr)); gap: 16px; margin-bottom: 24px; }}
    .kpi {{
      background: var(--surface); border: 1px solid var(--border); border-radius: 16px; padding: 20px;
    }}
    .kpi-label {{ color: var(--muted); font-size: 13px; margin-bottom: 6px; }}
    .kpi-val {{ font-size: 26px; font-weight: 700; color: #fff; }}
    .panel-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(320px, 1fr)); gap: 20px; margin-bottom: 24px; }}
    .panel {{
      background: var(--surface); border: 1px solid var(--border); border-radius: 16px; padding: 22px; margin-bottom: 20px;
    }}
    .panel h2 {{ margin: 0 0 16px; font-size: 18px; }}
    .bar-row {{ margin-bottom: 12px; }}
    .bar-head {{ display: flex; justify-content: space-between; font-size: 13px; margin-bottom: 5px; }}
    .bar-track {{ height: 9px; background: var(--surface-2); border-radius: 999px; overflow: hidden; }}
    .bar-fill {{ height: 100%; background: linear-gradient(90deg, var(--accent), var(--accent-2)); border-radius: 999px; }}
    .video-list {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(280px, 1fr)); gap: 12px; }}
    .video-card {{
      display: block; text-decoration: none; color: var(--text);
      background: var(--surface-2); border: 1px solid var(--border); border-radius: 12px; padding: 14px;
      transition: border-color 0.15s ease;
    }}
    .video-card:hover {{ border-color: var(--accent-2); }}
    .video-title {{ font-weight: 600; font-size: 14px; margin-bottom: 6px; }}
    .video-meta {{ font-size: 12px; color: var(--muted); }}
    .calc-row {{ display: flex; flex-wrap: wrap; gap: 14px; align-items: end; margin-bottom: 14px; }}
    .field {{ display: flex; flex-direction: column; gap: 6px; min-width: 180px; }}
    .field label {{ font-size: 12px; color: var(--muted); }}
    input, textarea {{
      background: var(--surface-2); border: 1px solid var(--border); color: var(--text);
      border-radius: 10px; padding: 10px 12px; font-size: 14px; font-family: inherit;
    }}
    .btn {{
      background: var(--accent); color: #fff; border: 0; border-radius: 10px;
      padding: 10px 18px; font-weight: 600; cursor: pointer; font-size: 14px;
    }}
    .btn:disabled {{ opacity: 0.55; cursor: not-allowed; }}
    .chat-log {{ display: flex; flex-direction: column; gap: 10px; margin-bottom: 14px; max-height: 320px; overflow-y: auto; }}
    .msg {{ padding: 12px 14px; border-radius: 12px; font-size: 14px; white-space: pre-wrap; }}
    .msg.user {{ background: rgba(99,102,241,0.22); align-self: flex-end; max-width: 85%; }}
    .msg.bot {{ background: var(--surface-2); border: 1px solid var(--border); align-self: flex-start; max-width: 90%; }}
    .muted {{ color: var(--muted); font-size: 13px; }}
    .hidden {{ display: none !important; }}
  </style>
</head>
<body>
  <div class="container" data-token="{safe_token}">
    <section class="hero">
      <div class="badge">LIVE MEDIA KIT • ACCESS FOR {safe_recipient}</div>
      <h1 id="channel-title">{safe_channel}</h1>
      <p class="sub" id="channel-niche">Загрузка актуальной аналитики...</p>
      <div class="meta-row">
        <span id="meta-updated"></span>
        <span id="meta-expires"></span>
        <span id="meta-scopes"></span>
      </div>
    </section>

    <div class="toolbar hidden" id="period-toolbar">
      <div class="muted">Отчётный период YouTube Analytics:</div>
      <div class="tabs">
        <button class="tab-btn active" data-period="28d" id="btn-28d">28 дней</button>
        <button class="tab-btn" data-period="90d" id="btn-90d">90 дней</button>
      </div>
    </div>

    <section class="grid hidden" id="overview-section"></section>

    <section class="panel-grid">
      <div class="panel hidden" id="geography-section">
        <h2>🌍 Топ-5 стран аудитории</h2>
        <div id="geo-bars"></div>
      </div>
      <div class="panel hidden" id="demographics-section">
        <h2>👥 Демография зрителей</h2>
        <div id="demo-bars"></div>
      </div>
    </section>

    <section class="panel hidden" id="pricing-section">
      <h2>💼 Форматы интеграций и стоимость</h2>
      <p id="pricing-text" style="margin:0; font-size:15px;"></p>
    </section>

    <section class="panel hidden" id="calculator-section">
      <h2>🧮 Калькулятор охватов и CPM</h2>
      <div class="calc-row">
        <div class="field">
          <label for="budget-input">Планируемый бюджет ($)</label>
          <input id="budget-input" type="number" min="100" step="100" value="1800" />
        </div>
        <div class="kpi" style="flex:1; min-width:200px;">
          <div class="kpi-label">Ожидаемые просмотры (среднее за 10 длинных видео)</div>
          <div class="kpi-val" id="calc-views">—</div>
        </div>
        <div class="kpi" style="flex:1; min-width:200px;">
          <div class="kpi-label">Ориентировочный CPM</div>
          <div class="kpi-val" id="calc-cpm">—</div>
        </div>
      </div>
    </section>

    <section class="panel hidden" id="cases-section">
      <h2>🎬 Актуальные выпуски канала</h2>
      <div class="video-list" id="cases-list"></div>
    </section>

    <section class="panel hidden" id="ai-section">
      <h2>🤖 AI-консультант по статистике канала</h2>
      <p class="muted" id="ai-quota" style="margin-top:0;"></p>
      <div class="chat-log" id="chat-log"></div>
      <form id="ai-form" style="display:flex; gap:10px; flex-wrap:wrap;">
        <input id="ai-input" type="text" placeholder="Например: какая доля аудитории 25-34 и какой CPM при бюджете $1800?" style="flex:1; min-width:240px;" required />
        <button class="btn" type="submit" id="ai-submit">Спросить</button>
      </form>
    </section>
  </div>

  <script>
    (function() {{
      const token = document.querySelector(".container").dataset.token;
      let kitData = null;
      let currentPeriod = "28d";

      function fmtNum(n) {{
        return Number(n || 0).toLocaleString("ru-RU");
      }}

      function clearNode(el) {{
        while (el.firstChild) el.removeChild(el.firstChild);
      }}

      function addBar(container, label, pctText, pctVal) {{
        const row = document.createElement("div");
        row.className = "bar-row";
        const head = document.createElement("div");
        head.className = "bar-head";
        const s1 = document.createElement("span");
        s1.textContent = label;
        const s2 = document.createElement("span");
        s2.textContent = pctText;
        head.appendChild(s1);
        head.appendChild(s2);
        const track = document.createElement("div");
        track.className = "bar-track";
        const fill = document.createElement("div");
        fill.className = "bar-fill";
        fill.style.width = Math.max(0, Math.min(100, Number(pctVal || 0))) + "%";
        track.appendChild(fill);
        row.appendChild(head);
        row.appendChild(track);
        container.appendChild(row);
      }}

      function renderPeriod() {{
        if (!kitData) return;
        const p = currentPeriod === "28d" ? kitData.period_28d : kitData.period_90d;

        if (kitData.overview) {{
          const ovEl = document.getElementById("overview-section");
          ovEl.classList.remove("hidden");
          clearNode(ovEl);
          const viewsPeriod = currentPeriod === "28d" ? kitData.overview.views_28d : kitData.overview.views_90d;
          const retPeriod = currentPeriod === "28d" ? kitData.overview.avg_view_percentage_28d : kitData.overview.avg_view_percentage_90d;
          const kpis = [
            ["Подписчики", fmtNum(kitData.overview.subscribers)],
            ["Средние просмотры (10 длинных)", fmtNum(kitData.overview.avg_views_10)],
            ["Просмотры (" + currentPeriod + ")", fmtNum(viewsPeriod)],
            ["Удержание (" + currentPeriod + ")", retPeriod + "%"]
          ];
          kpis.forEach(([lbl, val]) => {{
            const box = document.createElement("div");
            box.className = "kpi";
            const l = document.createElement("div");
            l.className = "kpi-label";
            l.textContent = lbl;
            const v = document.createElement("div");
            v.className = "kpi-val";
            v.textContent = val;
            box.appendChild(l);
            box.appendChild(v);
            ovEl.appendChild(box);
          }});
        }}

        const geoSec = document.getElementById("geography-section");
        const geoBars = document.getElementById("geo-bars");
        if (p && p.top_countries) {{
          geoSec.classList.remove("hidden");
          clearNode(geoBars);
          if (p.top_countries.length === 0) {{
            geoBars.textContent = "Нет данных по географии за период.";
          }} else {{
            p.top_countries.forEach(c => addBar(geoBars, c.country, c.share_percent + "% (" + fmtNum(c.views) + ")", c.share_percent));
          }}
        }}

        const demoSec = document.getElementById("demographics-section");
        const demoBars = document.getElementById("demo-bars");
        if (p && (p.gender || p.age_group)) {{
          demoSec.classList.remove("hidden");
          clearNode(demoBars);
          if (p.gender) {{
            Object.entries(p.gender).forEach(([g, pct]) => addBar(demoBars, "Пол: " + g, pct + "%", pct));
          }}
          if (p.age_group) {{
            Object.entries(p.age_group).forEach(([a, pct]) => addBar(demoBars, "Возраст: " + a.replace("age", ""), pct + "%", pct));
          }}
        }}
      }}

      function updateCalc() {{
        if (!kitData || !kitData.overview) return;
        const avgViews = Number(kitData.overview.avg_views_10 || 0);
        const budget = Number(document.getElementById("budget-input").value || 0);
        document.getElementById("calc-views").textContent = fmtNum(avgViews);
        if (avgViews > 0 && budget > 0) {{
          const cpm = (budget / (avgViews / 1000)).toFixed(2);
          document.getElementById("calc-cpm").textContent = "$" + cpm;
        }} else {{
          document.getElementById("calc-cpm").textContent = "—";
        }}
      }}

      function appendChat(role, text) {{
        const log = document.getElementById("chat-log");
        const msg = document.createElement("div");
        msg.className = "msg " + role;
        msg.textContent = text;
        log.appendChild(msg);
        log.scrollTop = log.scrollHeight;
      }}

      fetch("/api/kit/" + encodeURIComponent(token) + "/stats")
        .then(r => {{
          if (!r.ok) throw new Error("HTTP " + r.status);
          return r.json();
        }})
        .then(data => {{
          kitData = data;
          document.getElementById("channel-title").textContent = data.channel_name;
          document.getElementById("channel-niche").textContent = data.channel_niche + " • Язык: " + data.channel_language;
          document.getElementById("meta-updated").textContent = data.updated_at
            ? "Обновлено: " + new Date(data.updated_at).toLocaleDateString("ru-RU")
            : "Снимок аналитики ожидается";
          document.getElementById("meta-expires").textContent = "Доступ до: " + new Date(data.expires_at).toLocaleDateString("ru-RU");
          document.getElementById("meta-scopes").textContent = "Доступные разделы: " + data.allowed_sections.join(", ");

          if (data.overview || data.period_28d) {{
            document.getElementById("period-toolbar").classList.remove("hidden");
          }}
          renderPeriod();

          if (data.pricing) {{
            document.getElementById("pricing-section").classList.remove("hidden");
            document.getElementById("pricing-text").textContent = data.pricing;
          }}

          if (data.calculator_enabled && data.overview) {{
            document.getElementById("calculator-section").classList.remove("hidden");
            updateCalc();
            document.getElementById("budget-input").addEventListener("input", updateCalc);
          }}

          if (data.case_studies) {{
            document.getElementById("cases-section").classList.remove("hidden");
            const list = document.getElementById("cases-list");
            data.case_studies.forEach(v => {{
              const card = document.createElement("a");
              card.className = "video-card";
              card.href = v.url;
              card.target = "_blank";
              card.rel = "noopener noreferrer";
              const t = document.createElement("div");
              t.className = "video-title";
              t.textContent = v.title;
              const m = document.createElement("div");
              m.className = "video-meta";
              m.textContent = fmtNum(v.views) + " просмотров";
              card.appendChild(t);
              card.appendChild(m);
              list.appendChild(card);
            }});
          }}

          if (data.ai_assistant_enabled) {{
            document.getElementById("ai-section").classList.remove("hidden");
            document.getElementById("ai-quota").textContent = "Осталось вопросов по этому доступу: " + data.ai_questions_remaining;
          }}
        }})
        .catch(() => {{
          document.getElementById("channel-niche").textContent = "Не удалось загрузить статистику.";
        }});

      document.getElementById("btn-28d").addEventListener("click", () => {{
        currentPeriod = "28d";
        document.getElementById("btn-28d").classList.add("active");
        document.getElementById("btn-90d").classList.remove("active");
        renderPeriod();
      }});

      document.getElementById("btn-90d").addEventListener("click", () => {{
        currentPeriod = "90d";
        document.getElementById("btn-90d").classList.add("active");
        document.getElementById("btn-28d").classList.remove("active");
        renderPeriod();
      }});

      document.getElementById("ai-form").addEventListener("submit", async (e) => {{
        e.preventDefault();
        const input = document.getElementById("ai-input");
        const btn = document.getElementById("ai-submit");
        const q = input.value.trim();
        if (!q) return;
        appendChat("user", q);
        input.value = "";
        btn.disabled = true;
        try {{
          const resp = await fetch("/api/kit/" + encodeURIComponent(token) + "/ask", {{
            method: "POST",
            headers: {{ "Content-Type": "application/json" }},
            body: JSON.stringify({{ question: q }})
          }});
          const data = await resp.json();
          if (!resp.ok) {{
            appendChat("bot", data.detail || "Ошибка запроса.");
          }} else {{
            appendChat("bot", data.answer);
            document.getElementById("ai-quota").textContent = "Осталось вопросов по этому доступу: " + data.remaining_questions;
          }}
        }} catch (_err) {{
          appendChat("bot", "Не удалось получить ответ от ассистента.");
        }} finally {{
          btn.disabled = false;
        }}
      }});
    }})();
  </script>
</body>
</html>"""


def create_portal_app(
    settings: Settings | None = None,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
    gemini_agent: GeminiAgentService | None = None,
    bot: Bot | None = None,
) -> FastAPI:
    """Create configured FastAPI Live Media Kit portal application."""
    cfg = settings or get_settings()
    owns_resources = session_factory is None

    @asynccontextmanager
    async def lifespan(fastapi_app: FastAPI) -> AsyncIterator[None]:
        engine = None
        local_factory = session_factory
        local_gemini = gemini_agent
        local_bot = bot

        if local_factory is None:
            engine, local_factory = create_engine_and_sessionmaker(cfg.database_url)
        if local_gemini is None:
            local_gemini = GeminiAgentService(cfg)
        if local_bot is None and cfg.telegram_bot_token:
            local_bot = create_bot(cfg)

        fastapi_app.state.settings = cfg
        fastapi_app.state.session_factory = local_factory
        fastapi_app.state.gemini_agent = local_gemini
        fastapi_app.state.bot = local_bot
        fastapi_app.state.mediakit_access = MediaKitAccessService(cfg)

        try:
            yield
        finally:
            if owns_resources:
                if local_bot is not None:
                    with contextlib.suppress(Exception):
                        await local_bot.session.close()
                await local_gemini.aclose()
                if engine is not None:
                    await engine.dispose()

    fastapi_app = FastAPI(
        title="YouTube Channel Live Media Kit Portal",
        docs_url=None,
        redoc_url=None,
        lifespan=lifespan,
    )

    async def _get_latest_snapshot(session: AsyncSession) -> ChannelSnapshot | None:
        res = await session.execute(
            select(ChannelSnapshot)
            .order_by(desc(ChannelSnapshot.created_at), desc(ChannelSnapshot.id))
            .limit(1)
        )
        return res.scalar_one_or_none()

    def _client_info(request: Request) -> tuple[str | None, str | None]:
        forwarded = request.headers.get("x-forwarded-for")
        ip = forwarded.split(",")[0].strip() if forwarded else (request.client.host if request.client else None)
        ua = request.headers.get("user-agent")
        return ip, ua

    @fastapi_app.get("/", response_class=HTMLResponse)
    async def portal_index(request: Request) -> HTMLResponse:
        active_cfg: Settings = request.app.state.settings
        return HTMLResponse(
            content=_render_landing_page(active_cfg.channel_name),
            status_code=200,
        )

    @fastapi_app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @fastapi_app.get("/kit/{token}", response_class=HTMLResponse)
    async def view_mediakit_page(token: str, request: Request) -> HTMLResponse:
        access: MediaKitAccessService = request.app.state.mediakit_access
        factory: async_sessionmaker[AsyncSession] = request.app.state.session_factory
        active_bot: Bot | None = request.app.state.bot
        active_cfg: Settings = request.app.state.settings

        async with factory() as session:
            tok_row, reason = await access.validate_token(session, token)
            if tok_row is None:
                if reason == "not_found":
                    return HTMLResponse(
                        content=_render_error_page(
                            404,
                            "Ссылка не найдена",
                            "Проверьте корректность ссылки или запросите новую у менеджера канала.",
                        ),
                        status_code=404,
                    )
                msg = (
                    "Доступ по этой ссылке был отозван владельцем канала."
                    if reason == "revoked"
                    else "Срок действия персонального доступа к статистике истёк."
                )
                return HTMLResponse(
                    content=_render_error_page(410, "Доступ закрыт", msg),
                    status_code=410,
                )

            ip, ua = _client_info(request)
            should_notify = await access.record_view_and_should_notify(
                session=session,
                token=tok_row,
                event_type="page_view",
                ip_address=ip,
                user_agent=ua,
            )
            label = tok_row.label

            if should_notify and active_bot is not None and active_cfg.telegram_admin_id > 0:
                try:
                    await notify_mediakit_viewed(
                        bot=active_bot,
                        admin_chat_id=active_cfg.telegram_admin_id,
                        token_row=tok_row,
                    )
                except Exception as exc:
                    logger.warning("Failed Telegram notification on Media Kit view: %s", exc)

        return HTMLResponse(
            content=_render_portal_html(
                token=token,
                channel_name=active_cfg.channel_name,
                recipient_label=label,
            ),
            status_code=200,
        )

    @fastapi_app.get("/api/kit/{token}/stats", response_model=PublicMediaKitData)
    async def get_mediakit_stats(token: str, request: Request) -> PublicMediaKitData:
        access: MediaKitAccessService = request.app.state.mediakit_access
        factory: async_sessionmaker[AsyncSession] = request.app.state.session_factory

        async with factory() as session:
            tok_row, reason = await access.validate_token(session, token)
            if tok_row is None:
                status = 404 if reason == "not_found" else 410
                detail = "Token not found" if reason == "not_found" else f"Token {reason}"
                raise HTTPException(status_code=status, detail=detail)

            snapshot = await _get_latest_snapshot(session)
            ip, ua = _client_info(request)
            await access.record_view_and_should_notify(
                session=session,
                token=tok_row,
                event_type="api_data",
                ip_address=ip,
                user_agent=ua,
            )
            return access.build_public_media_kit(tok_row, snapshot)

    @fastapi_app.post("/api/kit/{token}/ask", response_model=MediaKitQuestionResponse)
    async def ask_mediakit_assistant(
        token: str,
        payload: MediaKitQuestionRequest,
        request: Request,
    ) -> MediaKitQuestionResponse:
        access: MediaKitAccessService = request.app.state.mediakit_access
        factory: async_sessionmaker[AsyncSession] = request.app.state.session_factory
        gemini: GeminiAgentService = request.app.state.gemini_agent

        async with factory() as session:
            tok_row, reason = await access.validate_token(session, token)
            if tok_row is None:
                status = 404 if reason == "not_found" else 410
                detail = "Token not found" if reason == "not_found" else f"Token {reason}"
                raise HTTPException(status_code=status, detail=detail)

            snapshot = await _get_latest_snapshot(session)
            ip, ua = _client_info(request)
            try:
                return await access.ask_scoped_assistant(
                    session=session,
                    token=tok_row,
                    snapshot=snapshot,
                    question=payload.question,
                    gemini_agent=gemini,
                    ip_address=ip,
                    user_agent=ua,
                )
            except PermissionError as exc:
                raise HTTPException(status_code=403, detail=str(exc)) from exc
            except RuntimeError as exc:
                if str(exc) == "quota_exceeded":
                    raise HTTPException(
                        status_code=429,
                        detail="Достигнут лимит вопросов AI-консультанта для этой ссылки.",
                    ) from exc
                raise HTTPException(status_code=502, detail="Ошибка генерации ответа.") from exc

    return fastapi_app


app = create_portal_app()
