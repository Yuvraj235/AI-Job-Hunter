import base64
import json
import time
from email import policy
from email.parser import BytesParser
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import httpx

from job_hunter.config import Settings
from job_hunter.gmail import GMAIL_COMPOSE_SCOPE, GmailDraftClient


def test_gmail_oauth_requests_only_compose_scope_and_binds_state(tmp_path: Path):
    settings = Settings(
        _env_file=None,
        private_data_dir=tmp_path,
        google_oauth_client_id="client-id",
        google_oauth_client_secret="client-secret",
    )
    url = GmailDraftClient(settings).authorization_url("opaque-state")
    query = parse_qs(urlparse(url).query)
    assert query["scope"] == [GMAIL_COMPOSE_SCOPE]
    assert query["state"] == ["opaque-state"]
    assert query["access_type"] == ["offline"]


def test_gmail_draft_is_mime_encoded_and_token_is_private(tmp_path: Path):
    observed: dict = {}

    def handle(request: httpx.Request) -> httpx.Response:
        observed["url"] = str(request.url)
        observed["authorization"] = request.headers["authorization"]
        payload = json.loads(request.content)
        encoded = payload["message"]["raw"]
        padded = encoded + "=" * (-len(encoded) % 4)
        observed["message"] = BytesParser(policy=policy.default).parsebytes(
            base64.urlsafe_b64decode(padded)
        )
        return httpx.Response(200, json={"id": "gmail-draft-123"}, request=request)

    settings = Settings(
        _env_file=None,
        private_data_dir=tmp_path,
        google_oauth_client_id="client-id",
        google_oauth_client_secret="client-secret",
    )
    http = httpx.Client(transport=httpx.MockTransport(handle))
    client = GmailDraftClient(settings, client=http)
    resume_path = tmp_path / "resume.pdf"
    resume_path.write_bytes(b"%PDF-test-resume")
    client._save_token(
        {
            "access_token": "test-access-token",
            "refresh_token": "test-refresh-token",
            "scope": GMAIL_COMPOSE_SCOPE,
            "expires_at": int(time.time()) + 3600,
        }
    )

    draft_id = client.create_draft(
        "recruiting@example.com", "AI role", "Hello team", attachment_path=resume_path
    )

    assert draft_id == "gmail-draft-123"
    assert observed["url"].endswith("/users/me/drafts")
    assert observed["authorization"] == "Bearer test-access-token"
    assert observed["message"]["To"] == "recruiting@example.com"
    assert observed["message"]["Subject"] == "AI role"
    assert (
        observed["message"].get_body(preferencelist=("plain",)).get_content().strip()
        == "Hello team"
    )
    attachment = next(observed["message"].iter_attachments())
    assert attachment.get_filename() == "resume.pdf"
    assert attachment.get_payload(decode=True) == b"%PDF-test-resume"
    assert not hasattr(client, "send")
    assert client.token_path.stat().st_mode & 0o777 == 0o600
