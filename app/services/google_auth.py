"""Thread-safe Google OAuth 2.0 credentials manager."""

from __future__ import annotations

import logging
import threading
from pathlib import Path

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials

logger = logging.getLogger(__name__)

REQUIRED_SCOPES: list[str] = [
    "https://www.googleapis.com/auth/yt-analytics.readonly",
    "https://www.googleapis.com/auth/youtube.readonly",
    "https://www.googleapis.com/auth/gmail.compose",
    "https://www.googleapis.com/auth/gmail.readonly",
]


class GoogleAuthManager:
    """Loads, validates, and refreshes Google OAuth 2.0 credentials from token.json."""

    def __init__(
        self,
        token_path: str | Path,
        scopes: list[str] | None = None,
    ) -> None:
        self.token_path = Path(token_path)
        self.scopes = list(scopes or REQUIRED_SCOPES)
        self._lock = threading.Lock()

    def get_credentials(self) -> Credentials:
        """Return valid OAuth credentials, refreshing via refresh_token if expired."""
        with self._lock:
            if not self.token_path.exists():
                raise RuntimeError(
                    f"Google OAuth token file not found at {self.token_path}. "
                    "Run `python scripts/auth_google.py` locally to authorize and generate token.json."
                )

            creds = Credentials.from_authorized_user_file(
                str(self.token_path),
                scopes=self.scopes,
            )

            if not creds.refresh_token:
                raise RuntimeError(
                    f"Token file {self.token_path} has no refresh_token. "
                    "Re-run `python scripts/auth_google.py --force` locally."
                )

            if not creds.valid:
                logger.info("Refreshing expired Google OAuth access token...")
                creds.refresh(Request())
                try:
                    self.token_path.parent.mkdir(parents=True, exist_ok=True)
                    self.token_path.write_text(creds.to_json(), encoding="utf-8")
                except PermissionError:
                    logger.warning(
                        "Cannot write refreshed OAuth token to %s (read-only mount?). "
                        "Token remains valid in memory.",
                        self.token_path,
                    )

            return creds
