# YouTube Ads AI Agent (`youtube-ads-agent`)

Автономный AI-агент для продажи рекламных интеграций на YouTube-канале с паттерном **Human-in-the-Loop (HITL)** через Telegram и рассылкой через Gmail API.

## Возможности и архитектура

- **Модуль 1 (`app/services/youtube_stats.py`)** — еженедельно и перед генерацией питчей собирает закрытую аналитику вашего канала через **YouTube Data API v3** и **YouTube Analytics API v2** (подписчики, средние просмотры последних 10 длинных видео без Shorts, метрики за 28 и 90 дней, топ-5 стран, пол/возраст, 15 последних длинных видео для подбора кейсов).
- **Модуль 2 (`app/services/lead_scraper.py`)** — выгружает описания последних 25 видео каналов-конкурентов, отбирает ролики со спонсорскими сигналами (`erid:`, промокоды, внешние ссылки), извлекает бренды через Gemini (`Structured Outputs`), разворачивает сокращатели ссылок, очищает UTM-метки, дедуплицирует по домену в PostgreSQL и ищет email на страницах `/contacts`, `/about`, `/press` сайта рекламодателя.
- **Модуль 2b — Open-Web AI Brand Discovery (`app/services/web_research_agent.py`)** — ищет новых потенциальных рекламодателей по всему открытому интернету за пределами YouTube-конкурентов с помощью **Gemini Google Search Grounding** (анализируя запуски продуктов, найм influencer-маркетологов, B2B/SaaS/EdTech/Fintech бренды под вашу нишу и географию), проверяет доступность доменов, находит контакты и передаёт лидов в общий пайплайн квалификации и питчинга.
- **Модуль 3 (`app/services/gemini_agent.py`)** — использует официальный SDK `google-genai` и строго типизированные Pydantic-схемы (`response_schema`) для квалификации лидов (порог по умолчанию `>= 7/10`), персонализированной генерации B2B-питчей и коротких follow-up писем.
- **Модуль 4 (`app/services/telegram_bot.py`, `app/services/gmail_sender.py`)** — отправляет черновик питча владельцу в Telegram с кнопками:
  - **✅ Отправить** — отправляет через Gmail API или ставит в антиспам-очередь (`MAX_DAILY_EMAILS`, задержка 5–15 минут между письмами);
  - **📝 В черновики** — сохраняет письмо в Gmail Drafts без отправки;
  - **🔄 Перегенерировать** — запрашивает комментарии и переписывает питч через Gemini;
  - **❌ Отклонить** — отклоняет заявку.
  - Каждые 6 часов проверяет ответы в Gmail-тредах (`thread_id`): при ответе уведомляет в Telegram и отменяет follow-up; при отсутствии ответа через 4 дня готовит follow-up на модерацию.
- **Модуль 5 — Интерактивный Live Media Kit Portal (`app/portal.py`, `app/services/mediakit_access.py`)** — read-only веб-портал на FastAPI со строго ограниченным доступом по персональным expiring-токенам (`/kit/<token>`). Рекламодатель видит только разрешённые разделы (`overview`, `geography`, `demographics`, `case_studies`, `pricing`, `calculator`, `ai_assistant`) и может задать вопросы встроенному AI-консультанту (который видит только разрешённые поля), а владелец получает уведомление в Telegram при открытии ссылки.

---

## Пошаговая инструкция по запуску

### Шаг 1. Настройка Google Cloud Console и получение `credentials.json`

1. Откройте [Google Cloud Console](https://console.cloud.google.com/) и создайте новый проект (например, `youtube-ads-agent`).
2. Перейдите в **APIs & Services → Library** и включите три API:
   - **YouTube Data API v3**
   - **YouTube Analytics API**
   - **Gmail API**
3. Перейдите в **APIs & Services → OAuth consent screen**:
   - Выберите тип **External** (если аккаунт не в Google Workspace организации) и заполните обязательные поля (название приложения, email поддержки и разработчика).
   - На шаге **Scopes** добавьте следующие разрешения:
     - `https://www.googleapis.com/auth/yt-analytics.readonly`
     - `https://www.googleapis.com/auth/youtube.readonly`
     - `https://www.googleapis.com/auth/gmail.compose`
     - `https://www.googleapis.com/auth/gmail.readonly`
   - На шаге **Test users** обязательно добавьте Google-аккаунт (Gmail), который владеет YouTube-каналом и от имени которого будут отправляться письма! (Пока приложение в статусе *Testing*, авторизоваться могут только Test users; также учтите, что в статусе *Testing* refresh token может действовать 7 дней — для постоянной работы переведите приложение в статус *In production* или периодически обновляйте токен).
4. Перейдите в **APIs & Services → Credentials → Create Credentials → OAuth client ID**:
   - Выберите **Application type: Desktop app**.
   - Назовите клиент (например, `youtube-ads-agent-cli`) и нажмите **Create**.
   - Нажмите **Download JSON** и сохраните скачанный файл в папку проекта:
     ```bash
     ./secrets/credentials.json
     ```

---

### Шаг 2. Получение API-ключей Gemini и Telegram

1. **Gemini API Key:** получите ключ в [Google AI Studio](https://aistudio.google.com/apikey).
2. **Telegram Bot Token:** создайте бота через [@BotFather](https://t.me/BotFather) командой `/newbot` и скопируйте токен.
3. **Ваш Telegram ID (`TELEGRAM_ADMIN_ID`):** узнайте свой числовой ID через [@userinfobot](https://t.me/userinfobot). Только этот аккаунт сможет управлять ботом и одобрять письма.

---

### Шаг 3. Настройка `.env`

Скопируйте шаблон конфигурации и заполните значения:

```bash
cp .env.example .env
```

Обязательно проверьте ключевые параметры в `.env`:
- `GEMINI_API_KEY` — ваш ключ Gemini API;
- `YOUTUBE_CHANNEL_ID` — ID вашего канала (начинается с `UC...`);
- `MEDIA_KIT_URL` — ссылка на ваш медиакит (Google Drive / Notion / PDF);
- `CHANNEL_NAME`, `CHANNEL_NICHE`, `AD_FORMATS_PRICING`, `SENDER_NAME`, `SENDER_ROLE` — описание канала и прайс-лист, которые использует AI при оценке лидов и составлении питчей;
- `TELEGRAM_BOT_TOKEN` и `TELEGRAM_ADMIN_ID`;
- `COMPETITOR_CHANNELS` — каналы конкурентов через запятую (например `@channel1,@channel2,UC...`);
- `WEB_RESEARCH_ENABLED`, `WEB_RESEARCH_TOPICS`, `WEB_RESEARCH_CRON` — настройки автономного AI-поиска брендов по открытому интернету;
- `PORTAL_PUBLIC_BASE_URL` — публичный URL вашего Live Media Kit портала (например, `https://stats.yourdomain.com` через Nginx/Caddy/Cloudflare Tunnel; если задан — персональные токенизированные ссылки автоматически подставляются в питчи вместо статичного `MEDIA_KIT_URL`);
- `PORTAL_DEFAULT_SCOPES` — какие разделы открыты рекламодателям по умолчанию (`overview,geography,demographics,case_studies,pricing,calculator,ai_assistant`);
- `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB`, `DATABASE_URL` (для Docker хост БД должен быть `db`).

---

### Шаг 4. Первичная OAuth 2.0 авторизация (генерация `token.json`)

Скрипт авторизации запускается **локально на хосте** (до старта Docker), чтобы открыть браузер для входа в Google-аккаунт:

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install google-auth google-auth-oauthlib
python scripts/auth_google.py
```

Скрипт откроет окно браузера (если работаете на удалённом сервере без GUI, используйте флаг `--no-browser` или пробросьте порт SSH). После подтверждения всех 4 скоупов появится файл `./secrets/token.json`.

> **Важно про права доступа для Docker:** контейнеры `worker` и `bot` работают от непривилегированного пользователя (`uid=1000`) и периодически перезаписывают `./secrets/token.json` при обновлении `access_token`. Убедитесь, что файл доступен контейнеру на запись:
> ```bash
> chmod 666 ./secrets/token.json
> ```

---

### Шаг 5. Запуск в Docker

Соберите образ и запустите все сервисы (`db`, `worker`, `bot`, `portal`) в фоне:

```bash
docker-compose up -d --build
# или для Docker Compose v2:
docker compose up -d --build
```

При старте `worker` и `bot` автоматически выполняют миграции БД (`alembic upgrade head` с PostgreSQL advisory lock для защиты от гонки). Сервис `portal` поднимается на порту `PORTAL_PORT` (по умолчанию `8000`) — для внешнего доступа рекомендуется проксировать его через Nginx/Caddy с HTTPS.

Проверка состояния и логов:

```bash
docker compose ps
docker compose logs -f worker bot portal
```

---

### Шаг 6. Команды управления в Telegram

После запуска откройте диалог с вашим ботом в Telegram:

- `/status` — сводка по лидам, статусам писем, дневной квоте и активным ссылкам Live Media Kit;
- `/stats` — последний снимок аналитики вашего YouTube-канала;
- `/competitors` — список отслеживаемых каналов-конкурентов;
- `/add_competitor @handle` — добавить нового конкурента в мониторинг;
- `/set_email <advertiser_id> <email>` — вручную задать или исправить email бренда (если на сайте его не удалось найти автоматически);
- `/run_stats` — внепланово обновить аналитику канала;
- `/run_leads` — вручную запустить поиск спонсоров у конкурентов и генерацию питчей;
- `/run_web_research [тема или запрос]` — запустить AI-поиск брендов по открытому интернету;
- `/share_stats <adv_id_или_бренд> [разделы] [дни]` — создать персональную ссылку на Live Media Kit (например: `/share_stats 12 overview,geography,pricing 14`);
- `/stats_links` — список активных ссылок доступа к статистике и количество просмотров;
- `/revoke_stats <token_id>` — немедленно отозвать доступ по токену;
- `/run_replies` — вручную проверить ответы в Gmail и сформировать просроченные follow-up письма.
