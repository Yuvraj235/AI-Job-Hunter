import base64
import hashlib
from email.message import EmailMessage
from email.policy import SMTP

import httpx

from job_hunter.config import Settings
from job_hunter.gmail import GMAIL_COMPOSE_SCOPE, GmailDraftClient


def test_gmail_draft_lookup_returns_parsed_reviewable_content(tmp_path):
    settings = Settings(
        _env_file=None,
        private_data_dir=tmp_path,
        google_oauth_client_id="client-id",
        google_oauth_client_secret="client-secret",
    )
    message = EmailMessage(policy=SMTP)
    message["To"] = "jobs@example.com"
    message["Subject"] = "Role introduction"
    message.set_content("Hello team")
    message.add_attachment(
        b"private resume",
        maintype="application",
        subtype="pdf",
        filename="resume.pdf",
    )
    raw = base64.urlsafe_b64encode(message.as_bytes()).decode("ascii").rstrip("=")
    requests = []

    def handler(request):
        requests.append(request)
        assert request.url.params["format"] == "raw"
        return httpx.Response(
            200,
            json={"message": {"id": "message-1", "threadId": "thread-1", "raw": raw}},
        )

    client = GmailDraftClient(
        settings, client=httpx.Client(transport=httpx.MockTransport(handler))
    )
    client._save_token(
        {
            "refresh_token": "refresh",
            "scope": GMAIL_COMPOSE_SCOPE,
            "access_token": "access",
            "expires_at": 9999999999,
        }
    )

    result = client.get_draft_message("draft-1")

    assert result == {
        "message_id": "message-1",
        "thread_id": "thread-1",
        "recipients": ["jobs@example.com"],
        "cc": [],
        "bcc": [],
        "to_header": ["jobs@example.com"],
        "cc_headers": [],
        "bcc_headers": [],
        "subject": "Role introduction",
        "body": "Hello team\n",
        "attachments": [
            {
                "filename": "resume.pdf",
                "sha256": hashlib.sha256(b"private resume").hexdigest(),
            }
        ],
        "unexpected_mime_parts": [],
    }
    assert len(requests) == 1
