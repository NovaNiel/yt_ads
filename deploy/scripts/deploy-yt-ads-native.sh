#!/usr/bin/env bash
# Native Debian deploy script for YouTube Ads AI Agent (/usr/local/sbin/deploy-yt-ads).
# Invoked by GitHub Actions self-hosted runner:
#   sudo -n /usr/local/sbin/deploy-yt-ads /path/to/yt-ads-release.tar.gz

set -euo pipefail

ARCHIVE_PATH="${1:-}"
APP_DIR="/opt/yt-ads"
SECRETS_DIR="${APP_DIR}/secrets"
VENV_DIR="${APP_DIR}/.venv"
ENV_FILE="${APP_DIR}/.env"
APP_USER="emir"
APP_GROUP="emir"
NGINX_AVAIL="/etc/nginx/sites-available/yt-ads"
NGINX_ENABLED="/etc/nginx/sites-enabled/yt-ads"

if [[ -z "${ARCHIVE_PATH}" || ! -f "${ARCHIVE_PATH}" ]]; then
    echo "Release archive not found: ${ARCHIVE_PATH}" >&2
    exit 1
fi

mkdir -p "${APP_DIR}" "${SECRETS_DIR}"
chown "${APP_USER}:${APP_GROUP}" "${APP_DIR}" "${SECRETS_DIR}"
chmod 700 "${SECRETS_DIR}"

STAGE_DIR="$(mktemp -d /tmp/yt-ads-stage.XXXXXX)"
trap 'rm -rf "${STAGE_DIR}"' EXIT

echo ">>> Extracting release archive..."
tar -xzf "${ARCHIVE_PATH}" -C "${STAGE_DIR}"

for req_dir in app alembic scripts; do
    if [[ ! -d "${STAGE_DIR}/${req_dir}" ]]; then
        echo "Archive must contain ${req_dir}/" >&2
        exit 1
    fi
done

for req_file in alembic.ini requirements.txt pyproject.toml; do
    if [[ ! -f "${STAGE_DIR}/${req_file}" ]]; then
        echo "Archive must contain ${req_file}" >&2
        exit 1
    fi
done

echo ">>> Replacing application code (preserving .env, secrets/, and .venv/)..."
for dir_name in app alembic scripts; do
    rm -rf "${APP_DIR}/${dir_name}.new" "${APP_DIR}/${dir_name}.old"
    cp -a "${STAGE_DIR}/${dir_name}" "${APP_DIR}/${dir_name}.new"
    chown -R "${APP_USER}:${APP_GROUP}" "${APP_DIR}/${dir_name}.new"
    if [[ -d "${APP_DIR}/${dir_name}" ]]; then
        mv "${APP_DIR}/${dir_name}" "${APP_DIR}/${dir_name}.old"
    fi
    mv "${APP_DIR}/${dir_name}.new" "${APP_DIR}/${dir_name}"
    rm -rf "${APP_DIR}/${dir_name}.old"
done

for file_name in alembic.ini requirements.txt pyproject.toml; do
    install -o "${APP_USER}" -g "${APP_GROUP}" -m 644 "${STAGE_DIR}/${file_name}" "${APP_DIR}/${file_name}.new"
    mv "${APP_DIR}/${file_name}.new" "${APP_DIR}/${file_name}"
done

if [[ ! -x "${VENV_DIR}/bin/python" ]]; then
    echo ">>> Creating Python virtual environment..."
    sudo -u "${APP_USER}" python3 -m venv "${VENV_DIR}"
    sudo -u "${APP_USER}" "${VENV_DIR}/bin/pip" install --upgrade pip wheel
fi

REQ_HASH="$(sha256sum "${APP_DIR}/requirements.txt" | awk '{print $1}')"
OLD_HASH=""
if [[ -f "${VENV_DIR}/.req.sha256" ]]; then
    OLD_HASH="$(cat "${VENV_DIR}/.req.sha256")"
fi

if [[ "${REQ_HASH}" != "${OLD_HASH}" ]]; then
    echo ">>> Installing/updating Python dependencies..."
    sudo -u "${APP_USER}" "${VENV_DIR}/bin/pip" install -r "${APP_DIR}/requirements.txt"
    echo "${REQ_HASH}" > "${VENV_DIR}/.req.sha256"
    chown "${APP_USER}:${APP_GROUP}" "${VENV_DIR}/.req.sha256"
else
    echo ">>> Python dependencies unchanged (skipping pip install)."
fi

if [[ ! -f "${ENV_FILE}" ]]; then
    echo "Missing ${ENV_FILE}; cannot run migrations or start services." >&2
    exit 1
fi

echo ">>> Running Alembic migrations..."
sudo -u "${APP_USER}" bash -lc 'cd /opt/yt-ads && .venv/bin/python -c "import os, subprocess, sys; from dotenv import dotenv_values; env = os.environ.copy(); env.update({k: v for k, v in dotenv_values(\".env\").items() if v is not None}); sys.exit(subprocess.call([\".venv/bin/alembic\", \"upgrade\", \"head\"], env=env))"'

if [[ -f "${STAGE_DIR}/deploy/nginx/yt-ads-debian.conf" ]]; then
    echo ">>> Updating Nginx config..."
    install -m 644 "${STAGE_DIR}/deploy/nginx/yt-ads-debian.conf" "${NGINX_AVAIL}"
    ln -sfn "${NGINX_AVAIL}" "${NGINX_ENABLED}"
    nginx -t
    systemctl reload nginx
fi

if [[ -d "${STAGE_DIR}/deploy/systemd" ]]; then
    echo ">>> Updating systemd units..."
    for unit_file in yt-ads-portal.service yt-ads-worker.service yt-ads-bot.service; do
        if [[ -f "${STAGE_DIR}/deploy/systemd/${unit_file}" ]]; then
            install -m 644 "${STAGE_DIR}/deploy/systemd/${unit_file}" "/etc/systemd/system/${unit_file}"
        fi
    done
    systemctl daemon-reload
fi

echo ">>> Restarting yt-ads-portal.service and yt-ads-worker.service..."
systemctl enable yt-ads-portal.service yt-ads-worker.service >/dev/null 2>&1 || true
systemctl restart yt-ads-portal.service yt-ads-worker.service

TG_TOKEN="$(grep -E '^TELEGRAM_BOT_TOKEN=' "${ENV_FILE}" | tail -n 1 | cut -d= -f2- | tr -d '\r"' | xargs || true)"
if [[ -n "${TG_TOKEN}" && "${TG_TOKEN}" != "123456:ABC-DEF..." ]]; then
    echo ">>> TELEGRAM_BOT_TOKEN configured; enabling and restarting yt-ads-bot.service..."
    systemctl enable yt-ads-bot.service >/dev/null 2>&1 || true
    systemctl restart yt-ads-bot.service
else
    echo ">>> TELEGRAM_BOT_TOKEN is not configured yet; leaving yt-ads-bot.service stopped."
    systemctl stop yt-ads-bot.service >/dev/null 2>&1 || true
fi

echo ">>> Checking portal health (127.0.0.1:8000/health)..."
APP_OK=0
for i in $(seq 1 20); do
    if python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3)" >/dev/null 2>&1; then
        APP_OK=1
        break
    fi
    sleep 1
done
if [[ "${APP_OK}" != "1" ]]; then
    echo ">>> Portal healthcheck failed!" >&2
    journalctl -u yt-ads-portal.service -n 40 --no-pager >&2 || true
    exit 1
fi

echo ">>> Checking Nginx health (127.0.0.1:8081/health)..."
NGX_OK=0
for i in $(seq 1 15); do
    if python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8081/health', timeout=3)" >/dev/null 2>&1; then
        NGX_OK=1
        break
    fi
    sleep 1
done
if [[ "${NGX_OK}" != "1" ]]; then
    echo ">>> Nginx healthcheck failed!" >&2
    tail -n 30 /var/log/nginx/error.log >&2 || true
    exit 1
fi

echo ">>> Checking worker status..."
if ! systemctl is-active --quiet yt-ads-worker.service; then
    echo ">>> Worker failed to stay active!" >&2
    journalctl -u yt-ads-worker.service -n 40 --no-pager >&2 || true
    exit 1
fi

echo ">>> YouTube Ads AI Agent deployed successfully!"
