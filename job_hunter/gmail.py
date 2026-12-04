from __future__ import annotations

import base64
import hashlib
import json
import mimetypes
import os
import tempfile
import time
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from email.policy import SMTP
from email.utils import getaddresses
from pathlib import Path
from urllib.parse import urlencode

import httpx

from job_hunter.config import Settings
from job_hunter.email_dispatch import HandoffTicket, ProviderRefused

GMAIL_COMPOSE_SCOPE = "https://www.googleapis.com/auth/gmail.compose"
GMAIL_READONLY_SCOPE = "https://www.googleapis.com/auth/gmail.readonly"
GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GMAIL_DRAFTS_URL = "https://gmail.googleapis.com/gmail/v1/users/me/drafts"
GMAIL_THREADS_URL = "https://gmail.googleapis.com/gmail/v1/users/me/threads"
GMAIL_PROFILE_URL = "https://gmail.googleapis.com/gmail/v1/users/me/profile"
GMAIL_MESSAGES_URL = "https://gmail.googleapis.com/gmail/v1/users/me/messages"
#: Responses that mean Gmail refused the request without sending anything.
_REFUSED_STATUSES = frozenset({401, 403, 429})


class GmailIntegrationError(RuntimeError):
    pass


class GmailSendRefused(GmailIntegrationError, ProviderRefused):
    """Gmail refused the send, or was never reached: nothing was sent."""


class GmailSendOutcomeUnknown(GmailIntegrationError):
    """The request may have reached Gmail; the message may or may not have been sent."""


class GmailDraftClient:
    """Local Gmail OAuth client: create preview drafts, and — only inside the locked hand-off of
    ``job_hunter.email_dispatch`` — send the exact approved message bytes with ``messages.send``.
    Drafts are never sent (``drafts.send`` sends whatever the draft holds at that moment). Reply
    detection and automatic reconciliation need the optional read-only scope."""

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
    def scopes(self) -> list[str]:
        scopes = [GMAIL_COMPOSE_SCOPE]
        if getattr(self.settings, "gmail_reply_tracking_enabled", False):
            scopes.append(GMAIL_READONLY_SCOPE)
        return scopes

    @property
    def reply_tracking_ready(self) -> bool:
        token = self._load_token() or {}
        return self.connected and GMAIL_READONLY_SCOPE in token.get("scope", "")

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
                "scope": " ".join(self.scopes),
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

    def access_token(self) -> str:
        """A valid access token (refreshed if needed). Call before the hand-off: a failure here sends nothing."""
        return self._access_token()

    def send_raw_message(self, raw: bytes, *, ticket: HandoffTicket, access_token: str) -> dict[str, str]:
        """Send exactly ``raw`` with ``messages.send``. Only callable inside the dispatch hand-off.

        ``ticket`` must be the active :class:`HandoffTicket` that ``email_dispatch.handoff`` issued
        for these bytes under the write lock. Raises :class:`GmailSendRefused` when nothing was
        sent and :class:`GmailSendOutcomeUnknown` when the message may have been sent. No retry.
        """
        if not isinstance(ticket, HandoffTicket) or not ticket.active:
            raise GmailIntegrationError("Sending requires the active hand-off of the email state machine.")
        if hashlib.sha256(raw).hexdigest() != ticket.raw_sha256:
            raise GmailIntegrationError("These bytes are not the message authorized by the hand-off.")
        encoded = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
        try:
            response = self.client.post(
                f"{GMAIL_MESSAGES_URL}/send",
                headers={"Authorization": f"Bearer {access_token}"},
                json={"raw": encoded},
            )
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            raise GmailSendRefused(f"Could not connect to Gmail ({type(exc).__name__}); nothing was sent.") from exc
        except httpx.HTTPError as exc:
            raise GmailSendOutcomeUnknown(f"Gmail send outcome unknown ({type(exc).__name__}).") from exc
        if response.status_code in _REFUSED_STATUSES:
            raise GmailSendRefused(f"Gmail refused the send (HTTP {response.status_code}); nothing was sent.")
        if response.is_error:
            raise GmailSendOutcomeUnknown(f"Gmail send outcome unknown (HTTP {response.status_code}).")
        try:
            payload = response.json()
        except ValueError as exc:
            raise GmailSendOutcomeUnknown("Gmail returned an unreadable send response.") from exc
        labels = payload.get("labelIds") or []
        if not payload.get("id") or "SENT" not in labels:
            raise GmailSendOutcomeUnknown("Gmail did not confirm the message as sent.")
        return {"message_id": str(payload["id"]), "thread_id": str(payload.get("threadId") or "")}

    def delete_draft(self, draft_id: str) -> bool:
        """Delete a preview draft (compose scope). False when it no longer exists."""
        token = self._access_token()
        response = self.client.delete(f"{GMAIL_DRAFTS_URL}/{draft_id}", headers={"Authorization": f"Bearer {token}"})
        if response.status_code == 404:
            return False
        if response.is_error:
            raise GmailIntegrationError(f"Gmail draft deletion failed (HTTP {response.status_code}).")
        return True

    def find_sent_message(self, rfc822_message_id: str) -> dict | None:
        """The Sent message with this ``Message-ID`` header, or None. Needs the read-only scope
        (``messages.list`` search is not available with the compose scope)."""
        if not self.reply_tracking_ready:
            raise GmailIntegrationError(
                "Automatic reconciliation needs the Gmail read-only scope; check the Sent folder and resolve it yourself."
            )
        token = self._access_token()
        headers = {"Authorization": f"Bearer {token}"}
        response = self.client.get(
            GMAIL_MESSAGES_URL, headers=headers,
            params={"q": f"in:sent rfc822msgid:{rfc822_message_id.strip('<>')}", "maxResults": 2},
        )
        if response.is_error:
            raise GmailIntegrationError(f"Gmail search failed (HTTP {response.status_code}).")
        matches = response.json().get("messages") or []
        if len(matches) != 1:
            return None
        detail = self.client.get(f"{GMAIL_MESSAGES_URL}/{matches[0]['id']}", headers=headers,
                                 params={"format": "minimal"})
        if detail.is_error:
            raise GmailIntegrationError(f"Gmail message lookup failed (HTTP {detail.status_code}).")
        payload = detail.json()
        return {"message_id": str(payload.get("id") or ""), "thread_id": str(payload.get("threadId") or ""),
                "label_ids": [str(label) for label in payload.get("labelIds") or []]}

    def get_draft_message(self, draft_id: str) -> dict:
        token = self._access_token()
        response = self.client.get(
            f"{GMAIL_DRAFTS_URL}/{draft_id}",
            headers={"Authorization": f"Bearer {token}"},
            params={"format": "raw"},
        )
        if response.is_error:
            raise GmailIntegrationError(f"Gmail draft lookup failed (HTTP {response.status_code}).")
        message = response.json().get("message") or {}
        raw = message.get("raw")
        if not isinstance(raw, str) or not raw:
            raise GmailIntegrationError("Gmail draft lookup returned no raw message content.")
        try:
            encoded = raw.encode("ascii")
            decoded = base64.urlsafe_b64decode(encoded + b"=" * (-len(encoded) % 4))
            parsed = BytesParser(policy=policy.default).parsebytes(decoded)
        except (UnicodeEncodeError, ValueError) as exc:
            raise GmailIntegrationError("Gmail draft message content is malformed.") from exc

        header_recipients = {
            header.casefold(): [
                address for _name, address in getaddresses(parsed.get_all(header, [])) if address
            ]
            for header in ("To", "Cc", "Bcc")
        }
        recipient_headers = {
            header.casefold(): parsed.get_all(header, []) for header in ("To", "Cc", "Bcc")
        }
        attachments = []
        unexpected_mime_parts = []
        body = None
        for part in parsed.walk():
            if part.is_multipart():
                continue
            filename = part.get_filename()
            payload = part.get_payload(decode=True) or b""
            if filename:
                attachments.append(
                    {"filename": filename, "sha256": hashlib.sha256(payload).hexdigest()}
                )
            elif part.get_content_type() == "text/plain" and body is None:
                try:
                    body = part.get_content()
                except (LookupError, UnicodeDecodeError) as exc:
                    raise GmailIntegrationError("Gmail draft text body cannot be decoded.") from exc
            else:
                unexpected_mime_parts.append(part.get_content_type())
        if body is None:
            raise GmailIntegrationError("Gmail draft has no plain-text body.")
        body = body.replace("\r\n", "\n").replace("\r", "\n")
        return {
            "message_id": str(message.get("id") or ""),
            "thread_id": str(message.get("threadId") or ""),
            "recipients": header_recipients["to"],
            "cc": header_recipients["cc"],
            "bcc": header_recipients["bcc"],
            "to_header": recipient_headers["to"],
            "cc_headers": recipient_headers["cc"],
            "bcc_headers": recipient_headers["bcc"],
            "subject": str(parsed.get("Subject") or ""),
            "body": body,
            "attachments": attachments,
            "unexpected_mime_parts": unexpected_mime_parts,
        }

    def thread_reply(self, thread_id: str) -> dict | None:
        """Return the first message in the thread not sent by this account, if any."""
        if not self.reply_tracking_ready:
            raise GmailIntegrationError("Reply tracking needs the Gmail read-only scope; reconnect Gmail.")
        token = self._access_token()
        headers = {"Authorization": f"Bearer {token}"}
        me = self.client.get(GMAIL_PROFILE_URL, headers=headers)
        if me.is_error:
            raise GmailIntegrationError(f"Gmail profile lookup failed (HTTP {me.status_code}).")
        own = str(me.json().get("emailAddress") or "").casefold()
        response = self.client.get(
            f"{GMAIL_THREADS_URL}/{thread_id}",
            headers=headers,
            params={"format": "metadata", "metadataHeaders": ["From", "Date", "Subject"]},
        )
        if response.is_error:
            raise GmailIntegrationError(f"Gmail thread lookup failed (HTTP {response.status_code}).")
        for message in response.json().get("messages") or []:
            values = {
                header.get("name", "").casefold(): header.get("value", "")
                for header in (message.get("payload") or {}).get("headers") or []
            }
            sender = values.get("from", "").casefold()
            if own and own not in sender and "SENT" not in (message.get("labelIds") or []):
                return {
                    "message_id": str(message.get("id") or ""),
                    "from": values.get("from", ""),
                    "date": values.get("date", ""),
                    "internal_date": str(message.get("internalDate") or ""),
                }
        return None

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
