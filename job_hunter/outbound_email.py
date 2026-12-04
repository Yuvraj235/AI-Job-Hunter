"""The exact bytes of an outbound email, built from approved content and validated before use.

Why not send the Gmail draft?
    ``drafts.send`` sends whatever the draft contains *when Gmail processes the request*. The
    draft lives in the user's mailbox and can be edited (by the user, another client or anything
    holding a Gmail grant) after the app checked it, so checking it can never bind what is sent.
    Gmail offers no conditional or versioned draft send, so the draft cannot be made atomic.

What is sent instead
    ``build_message`` renders the approved recipient, subject, body and attachment bytes into one
    deterministic RFC 5322 message (fixed ``Date``, ``Message-ID`` and MIME boundary, only the
    headers in ``ALLOWED_HEADERS``). ``verify_raw`` re-parses those exact bytes and refuses
    anything else (extra recipients, Cc/Bcc/Reply-To, other headers, extra parts, changed
    attachment). The dispatch state machine sends these bytes with ``messages.send``; the Gmail
    draft is only a preview and is never sent.
"""

from __future__ import annotations

import hashlib
import mimetypes
import re
from dataclasses import dataclass
from datetime import datetime
from email.message import EmailMessage
from email.parser import BytesParser
from email.policy import SMTP, default
from email.utils import format_datetime, getaddresses

ALLOWED_HEADERS = frozenset(
    {"to", "subject", "message-id", "date", "mime-version", "content-type", "content-transfer-encoding"}
)
MAX_ATTACHMENT_BYTES = 15 * 1024 * 1024
_ADDRESS = re.compile(r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)+$")


class MessageRejected(ValueError):
    """The content cannot be rendered into one safe, verifiable message."""


@dataclass(frozen=True)
class OutboundMessage:
    recipient: str
    subject: str
    body: str
    attachment_name: str
    attachment_sha256: str
    message_id: str
    raw: bytes
    raw_sha256: str


def normalize_body(body: str) -> str:
    text = str(body or "").replace("\r\n", "\n").replace("\r", "\n")
    return text if text.endswith("\n") else text + "\n"


def _check_header_value(name: str, value: str, limit: int) -> None:
    if not value or "\r" in value or "\n" in value or len(value) > limit:
        raise MessageRejected(f"The {name} is empty, too long or contains a line break.")


def build_message(
    *,
    recipient: str,
    subject: str,
    body: str,
    message_id: str,
    date: datetime,
    attachment_name: str = "",
    attachment: bytes | None = None,
) -> OutboundMessage:
    recipient = str(recipient or "").strip()
    _check_header_value("recipient", recipient, 320)
    if not _ADDRESS.match(recipient):
        raise MessageRejected("The recipient must be exactly one plain e-mail address.")
    _check_header_value("subject", subject, 998)
    _check_header_value("Message-ID", message_id, 250)
    normalized = normalize_body(body)
    message = EmailMessage(policy=SMTP)
    message["To"] = recipient
    message["Subject"] = subject
    message["Date"] = format_datetime(date)
    message["Message-ID"] = message_id
    message.set_content(normalized)
    digest = ""
    if attachment is not None:
        if len(attachment) > MAX_ATTACHMENT_BYTES:
            raise MessageRejected("The attachment exceeds the 15 MB limit.")
        name = str(attachment_name or "")
        _check_header_value("attachment name", name, 200)
        mime_type, _ = mimetypes.guess_type(name)
        maintype, subtype = (mime_type or "application/octet-stream").split("/", 1)
        message.add_attachment(attachment, maintype=maintype, subtype=subtype, filename=name)
        message.set_boundary("=_jh_" + hashlib.sha256(message_id.encode("utf-8")).hexdigest()[:32])
        digest = hashlib.sha256(attachment).hexdigest()
    raw = message.as_bytes()
    problems = verify_raw(raw, recipient=recipient, subject=subject, body=normalized, message_id=message_id,
                          attachment_name=attachment_name if attachment is not None else "", attachment_sha256=digest)
    if problems:
        raise MessageRejected("; ".join(problems))
    return OutboundMessage(recipient=recipient, subject=subject, body=normalized,
                           attachment_name=attachment_name if attachment is not None else "",
                           attachment_sha256=digest, message_id=message_id, raw=raw,
                           raw_sha256=hashlib.sha256(raw).hexdigest())


def verify_raw(
    raw: bytes, *, recipient: str, subject: str, body: str, message_id: str, attachment_name: str,
    attachment_sha256: str,
) -> list[str]:
    """Problems that make ``raw`` differ from exactly the approved content ([] when it matches)."""
    problems: list[str] = []
    try:
        parsed = BytesParser(policy=default).parsebytes(raw)
    except Exception:  # noqa: BLE001 - any parse failure is a refusal
        return ["The message cannot be parsed."]
    names = [name.casefold() for name in parsed.keys()]
    unexpected = sorted(set(names) - ALLOWED_HEADERS)
    if unexpected:
        problems.append(f"Unexpected headers: {', '.join(unexpected)}.")
    for header in ("to", "subject", "message-id", "date"):
        if names.count(header) != 1:
            problems.append(f"Exactly one {header} header is required.")
    addresses = [address.casefold() for _name, address in getaddresses(parsed.get_all("To", []))]
    if addresses != [recipient.casefold()]:
        problems.append("The recipient differs from the approved recipient.")
    if str(parsed.get("Subject") or "") != subject:
        problems.append("The subject differs from the approved subject.")
    if str(parsed.get("Message-ID") or "").strip() != message_id:
        problems.append("The Message-ID differs.")
    texts: list[str] = []
    attachments: list[tuple[str, str]] = []
    for part in parsed.walk():
        if part.is_multipart():
            continue
        filename = part.get_filename()
        if filename:
            attachments.append((filename, hashlib.sha256(part.get_payload(decode=True) or b"").hexdigest()))
        elif part.get_content_type() == "text/plain":
            try:
                texts.append(normalize_body(part.get_content()))
            except (LookupError, UnicodeDecodeError):
                problems.append("The text body cannot be decoded.")
        else:
            problems.append(f"Unexpected MIME part {part.get_content_type()}.")
    if texts != [normalize_body(body)]:
        problems.append("The body differs from the approved body.")
    expected = [(attachment_name, attachment_sha256)] if attachment_sha256 else []
    if attachments != expected:
        problems.append("The attachment differs from the approved attachment.")
    return problems
