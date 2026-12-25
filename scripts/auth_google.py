#!/usr/bin/env python3
"""Standalone CLI script for initial Google OAuth 2.0 authorization.

Run locally on the host machine before starting Docker containers:
    python scripts/auth_google.py
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow

SCOPES: list[str] = [
    "https://www.googleapis.com/auth/yt-analytics.readonly",
    "https://www.googleapis.com/auth/youtube.readonly",
    "https://www.googleapis.com/auth/gmail.compose",
    "https://www.googleapis.com/auth/gmail.readonly",
]


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Автономный скрипт первичной OAuth 2.0 авторизации для YouTube Data/Analytics API "
            "и Gmail API. Сохраняет refresh_token в token.json."
        )
    )
    parser.add_argument(
        "--credentials",
        type=Path,
        default=Path("./secrets/credentials.json"),
        help="Путь к файлу OAuth client secrets (credentials.json). По умолчанию: ./secrets/credentials.json",
    )
    parser.add_argument(
        "--token",
        type=Path,
        default=Path("./secrets/token.json"),
        help="Путь для сохранения token.json. По умолчанию: ./secrets/token.json",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=0,
        help="Локальный порт для OAuth redirect server (0 = случайный свободный порт).",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Принудительно перевыпустить токен, даже если текущий token.json валиден.",
    )
    parser.add_argument(
        "--no-browser",
        action="store_true",
        help="Не открывать браузер автоматически (вывести ссылку в консоль).",
    )
    return parser.parse_args(argv)


def authorize(
    credentials_path: Path,
    token_path: Path,
    port: int = 0,
    force: bool = False,
    no_browser: bool = False,
) -> Credentials:
    if not credentials_path.exists():
        raise FileNotFoundError(
            f"Файл credentials.json не найден по пути: {credentials_path}\n"
            "Скачайте OAuth 2.0 Client ID (Desktop app) из Google Cloud Console "
            "и поместите его в ./secrets/credentials.json."
        )

    creds: Credentials | None = None
    if token_path.exists() and not force:
        try:
            existing = Credentials.from_authorized_user_file(str(token_path), SCOPES)
            if existing.has_scopes(SCOPES):
                if existing.valid and existing.refresh_token:
                    print(f"Существующий токен по пути {token_path} уже валиден.")
                    return existing
                if existing.expired and existing.refresh_token:
                    print("Токен истёк, пробуем обновить через refresh_token...")
                    existing.refresh(Request())
                    creds = existing
        except Exception as exc:
            print(f"Не удалось использовать существующий токен ({exc}). Запускаем новую авторизацию...")
            creds = None

    if creds is None:
        flow = InstalledAppFlow.from_client_secrets_file(str(credentials_path), SCOPES)
        creds = flow.run_local_server(
            port=port,
            open_browser=not no_browser,
            access_type="offline",
            prompt="consent",
        )

    if not creds.refresh_token:
        raise RuntimeError(
            "Google не вернул refresh_token. Удалите доступ приложения в настройках аккаунта Google "
            "(https://myaccount.google.com/permissions) и запустите скрипт повторно с флагом --force."
        )

    token_path.parent.mkdir(parents=True, exist_ok=True)
    token_path.write_text(creds.to_json(), encoding="utf-8")
    return creds


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        creds = authorize(
            credentials_path=args.credentials,
            token_path=args.token,
            port=args.port,
            force=args.force,
            no_browser=args.no_browser,
        )
    except Exception as exc:
        print(f"Ошибка авторизации: {exc}", file=sys.stderr)
        return 1

    print("\nАвторизация успешно завершена!")
    print(f"Файл токена сохранён: {args.token.resolve()}")
    print("Выданные scopes:")
    for scope in creds.scopes or SCOPES:
        print(f"  - {scope}")
    print("Наличие refresh_token: Да")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
