from __future__ import annotations

import base64
import json
import mimetypes
import os
import tempfile
import time
from email.message import EmailMessage
from email.policy import SMTP
from pathlib import Path
from urllib.parse import urlencode

import httpx

from job_hunter.config import Settings

GMAIL_COMPOSE_SCOPE = "https://www.googleapis.com/auth/gmail.compose"
GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GMAIL_DRAFTS_URL = "https://gmail.googleapis.com/gmail/v1/users/me/drafts"


class GmailIntegrationError(RuntimeError):
    pass


class GmailDraftClient:
    """Local Gmail OAuth and create-draft client; it deliberately has no send method."""

    def __init__(self, settings: Settings, client: httpx.Client | None = None):
        self.settings = settings
        self.client = client or httpx.Client(timeout=20.0)
        self.token_path = settings.private_data_dir / "google" / "gmail-token.json"

    @property
    def configured(self) -> bool:
        return bool(
            self.settings.google_oauth_client_id and self.settings.google_oauth_client_secret
        )

    @property
    def connected(self) -> bool:
        token = self._load_token()
        return bool(
            self.configured
            and token
            and token.get("refresh_token")
            and GMAIL_COMPOSE_SCOPE in token.get("scope", "")
        )

    def authorization_url(self, state: str) -> str:
        if not self.configured:
            raise GmailIntegrationError(
                "Set GOOGLE_OAUTH_CLIENT_ID and GOOGLE_OAUTH_CLIENT_SECRET first."
            )
        query = urlencode(
            {
                "client_id": self.settings.google_oauth_client_id,
                "redirect_uri": self.settings.google_oauth_redirect_uri,
                "response_type": "code",
                "scope": GMAIL_COMPOSE_SCOPE,
                "access_type": "offline",
                "prompt": "consent",
                "state": state,
            }
        )
        return f"{GOOGLE_AUTH_URL}?{query}"

    def exchange_code(self, code: str) -> None:
        response = self.client.post(
            GOOGLE_TOKEN_URL,
            data={
                "code": code,
                "client_id": self.settings.google_oauth_client_id,
                "client_secret": self.settings.google_oauth_client_secret,
                "redirect_uri": self.settings.google_oauth_redirect_uri,
                "grant_type": "authorization_code",
            },
        )
        if response.is_error:
            raise GmailIntegrationError(
                f"Google token exchange failed (HTTP {response.status_code})."
            )
        payload = response.json()
        if GMAIL_COMPOSE_SCOPE not in payload.get("scope", ""):
            raise GmailIntegrationError("Google did not grant the Gmail compose scope.")
        previous = self._load_token() or {}
        if not payload.get("refresh_token"):
            payload["refresh_token"] = previous.get("refresh_token")
        if not payload.get("refresh_token"):
            raise GmailIntegrationError(
                "Google did not return an offline refresh token; reconnect and consent."
            )
        payload["expires_at"] = int(time.time()) + int(payload.get("expires_in", 3600))
        self._save_token(payload)

    def create_draft(
        self, recipient: str, subject: str, body: str, attachment_path: Path | None = None
    ) -> str:
        token = self._access_token()
        message = EmailMessage(policy=SMTP)
        message["To"] = recipient
        message["Subject"] = subject
        message.set_content(body)
        if attachment_path:
            if attachment_path.stat().st_size > 15 * 1024 * 1024:
                raise GmailIntegrationError("The resume attachment exceeds the 15 MB limit.")
            mime_type, _ = mimetypes.guess_type(attachment_path.name)
            maintype, subtype = (mime_type or "application/octet-stream").split("/", 1)
            message.add_attachment(
                attachment_path.read_bytes(),
                maintype=maintype,
                subtype=subtype,
                filename=attachment_path.name,
            )
        raw = base64.urlsafe_b64encode(message.as_bytes()).decode("ascii").rstrip("=")
        response = self.client.post(
            GMAIL_DRAFTS_URL,
            headers={"Authorization": f"Bearer {token}"},
            json={"message": {"raw": raw}},
        )
        if response.is_error:
            raise GmailIntegrationError(
                f"Gmail draft creation failed (HTTP {response.status_code})."
            )
        draft_id = response.json().get("id")
        if not draft_id:
            raise GmailIntegrationError("Gmail accepted the request but returned no draft ID.")
        return str(draft_id)

    def _access_token(self) -> str:
        if not self.configured:
            raise GmailIntegrationError(
                "Configure the Google OAuth client before creating a Gmail draft."
            )
        token = self._load_token()
        if not token or not token.get("refresh_token"):
            raise GmailIntegrationError("Connect Gmail before creating a draft.")
        if GMAIL_COMPOSE_SCOPE not in token.get("scope", ""):
            raise GmailIntegrationError("The saved Gmail grant lacks the required compose scope.")
        if int(token.get("expires_at", 0)) > int(time.time()) + 60 and token.get("access_token"):
            return str(token["access_token"])
        response = self.client.post(
            GOOGLE_TOKEN_URL,
            data={
                "client_id": self.settings.google_oauth_client_id,
                "client_secret": self.settings.google_oauth_client_secret,
                "refresh_token": token["refresh_token"],
                "grant_type": "refresh_token",
            },
        )
        if response.is_error:
            raise GmailIntegrationError(
                f"Google token refresh failed (HTTP {response.status_code})."
            )
        refreshed = response.json()
        token.update(refreshed)
        token["expires_at"] = int(time.time()) + int(refreshed.get("expires_in", 3600))
        self._save_token(token)
        return str(token["access_token"])

    def _load_token(self) -> dict | None:
        try:
            token = json.loads(self.token_path.read_text(encoding="utf-8"))
            return token if isinstance(token, dict) else None
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            return None

    def _save_token(self, token: dict) -> None:
        self.token_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.token_path.parent, 0o700)
        temporary_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=self.token_path.parent,
                prefix=".gmail-token-",
                suffix=".tmp",
                delete=False,
            ) as temporary:
                json.dump(token, temporary)
                temporary_path = Path(temporary.name)
            os.chmod(temporary_path, 0o600)
            temporary_path.replace(self.token_path)
        finally:
            if temporary_path:
                temporary_path.unlink(missing_ok=True)
