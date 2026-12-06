"""Playwright assistant for official employer application forms. It never clicks Submit.

What it does, in order:

1. Refuses LinkedIn/Indeed, non-HTTP(S) URLs and private/local hosts.
2. Opens exactly one page (no crawling), finds the most relevant form and classifies it
   with :mod:`job_hunter.forms`. Forms that are not appropriate for recruitment
   (sales, support, newsletter, unclear general contact) are never used.
3. Builds a deterministic fill plan from verified candidate data and the approved packet only:
   for an ATS form (Greenhouse) each field is matched to the employer's own question by its
   field name, then by its label, and filled only with that question's verified or
   owner-approved answer. Missing answers are reported, never invented. Password/OTP fields,
   consent/terms checkboxes and demographic questions are always left to the human.
4. Stops for a human when a CAPTCHA, login wall, unsupported widget or unresolved required
   field appears.

Two modes (``mode``):

``preview`` (default) — fills verified fields so the owner can inspect the form. Every request
    that could submit anything (any non-GET request, any navigation after the page loaded) is
    blocked in the browser, the submit controls are disabled, and no file is uploaded.
``assist`` — the owner-assisted attempt, through the durable attempt ledger
    (:class:`AttemptLedger`, the local API): reserve (approval of this exact content, a fresh
    OPEN vacancy check, no earlier or uncertain attempt), fill, commit the hand-off, then
    upload the approved CV and hand the form to the owner. The owner reviews it and clicks
    Submit; the assistant only watches for the employer's confirmation page and reports what
    it saw. Only the owner records the submission (dashboard).
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, Protocol
from urllib.parse import urlparse

from bs4 import BeautifulSoup, Tag

from job_hunter.candidate_facts import verified_candidate_snapshot
from job_hunter.config import Settings, get_settings
from job_hunter.forms import CAPTCHA_MARKERS, classify_form, extract_fields
from job_hunter.permissions import OutboundAction, PermissionDenied, PermissionGuard
from job_hunter.policy import is_forbidden_application_url

FormStatus = Literal[
    "prefilled_awaiting_approval",  # preview finished; ready for an owner-assisted attempt
    "manual_action_required",
    "blocked",
    "owner_confirmation_detected",  # assist: the owner submitted and a confirmation page appeared
    "owner_outcome_unknown",  # assist: handed to the owner; no confirmation observed
    "failed",
]
FormMode = Literal["preview", "assist"]
#: How long assist mode waits for the owner to review and submit.
OWNER_WAIT_SECONDS = 45 * 60
DEMOGRAPHIC_FIELD = re.compile(
    r"\b(?:gender|pronouns?|race|ethnicity|hispanic|latino|veteran|disability|sexual orientation)\b", re.I
)

NAVIGATION_TIMEOUT_MS = 30_000
SETTLE_TIMEOUT_MS = 15_000
_SKIPPED_INPUT_TYPES = {"hidden", "submit", "button", "image", "reset"}
_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1", "0.0.0.0"}
CONFIRMATION_URL = re.compile(r"thank|success|submitted|confirmation", re.I)
CONFIRMATION_TEXT = re.compile(
    r"thank you|application (?:has been )?(?:received|submitted)|we(?:'ve| have) received",
    re.I,
)
LOGIN_WALL = re.compile(
    r"\b(?:sign in|log in|login) to (?:apply|continue)\b|\bcreate an account to apply\b",
    re.I,
)
OTP_FIELD = re.compile(r"\b(?:otp|one[- ]time|verification code|2fa|mfa|security code)\b", re.I)
CONSENT_FIELD = re.compile(
    r"\b(?:consent|terms|privacy|agree|gdpr|accept|acknowledge|data processing|policy)\b", re.I
)


# --------------------------------------------------------------------------- data


@dataclass
class InspectedField:
    name: str
    label: str
    type: str
    required: bool
    selector: str
    options: list[str] = field(default_factory=list)


@dataclass
class FormInspection:
    url: str
    final_url: str
    fields: list[InspectedField] = field(default_factory=list)
    file_inputs: list[str] = field(default_factory=list)
    submit_selectors: list[str] = field(default_factory=list)
    captcha_detected: bool = False
    login_required: bool = False
    purpose: str = "unknown"
    appropriate_for_recruitment: bool = False
    reasons: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class FillPlan:
    entries: list[dict[str, Any]] = field(default_factory=list)
    unresolved_required: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    #: Required fields only the owner may complete on the form (consent, demographic). They stay
    #: in ``unresolved_required`` too; assist mode hands them to the owner instead of stopping.
    owner_fields: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class FormRunResult:
    status: FormStatus
    url: str
    final_url: str = ""
    screenshot_path: str = ""
    filled: list[str] = field(default_factory=list)
    unresolved_required: list[str] = field(default_factory=list)
    captcha_detected: bool = False
    submitted: bool = False
    confirmation_evidence: str = ""
    blocked_reasons: list[str] = field(default_factory=list)
    manual_completion_url: str = ""
    started_at: str = ""
    completed_at: str = ""
    purpose: str = "unknown"
    sidecar_path: str = ""
    post_submit_screenshot_path: str = ""
    notes: list[str] = field(default_factory=list)
    mode: str = "preview"
    attempt_id: int | None = None
    handed_off: bool = False
    owner_fields: list[str] = field(default_factory=list)
    deferred_uploads: list[str] = field(default_factory=list)
    blocked_requests: list[str] = field(default_factory=list)
    owner_requests: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


class LedgerRefused(RuntimeError):
    """The attempt ledger refused a step (nothing was filled, uploaded or handed over)."""

    def __init__(self, reasons: list[str]):
        self.reasons = reasons
        super().__init__("; ".join(reasons))


class AttemptLedger(Protocol):
    """The durable attempt ledger (the local API in production; see application_attempts)."""

    def reserve(self, content_hash: str) -> dict[str, Any]: ...

    def handoff(self, token: str, content_hash: str) -> dict[str, Any]: ...

    def release(self, token: str, reason: str) -> None: ...

    def outcome(self, token: str, *, confirmation_detected: bool, evidence: dict[str, Any]) -> dict[str, Any]: ...


OwnerAction = Callable[[Any], Awaitable[None]]


# ------------------------------------------------------------------- helpers


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _normalize(text: str) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", " ", str(text or "").casefold())
    cleaned = re.sub(r"\b(?:required|optional)\b", " ", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def _css_string(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


def _css_path(element: Tag) -> str:
    """Structural selector used only when an element has neither id nor name."""
    parts: list[str] = []
    node: Tag | None = element
    while node is not None and isinstance(node, Tag) and node.name not in {"[document]", "html"}:
        parent = node.parent
        if not isinstance(parent, Tag):
            break
        siblings = [child for child in parent.find_all(node.name, recursive=False)]
        index = siblings.index(node) + 1 if node in siblings else 1
        parts.append(f"{node.name}:nth-of-type({index})")
        node = parent
    return " > ".join(reversed(parts))


def _selector_for(element: Tag) -> str:
    element_id = element.get("id")
    if element_id:
        return f'[id="{_css_string(str(element_id))}"]'
    name = element.get("name")
    if name:
        return f'{element.name}[name="{_css_string(str(name))}"]'
    return _css_path(element)


def _field_elements(container: Tag) -> list[Tag]:
    elements: list[Tag] = []
    for element in container.find_all(["input", "textarea", "select"]):
        if element.name == "input" and str(element.get("type") or "text").casefold() in (
            _SKIPPED_INPUT_TYPES
        ):
            continue
        elements.append(element)
    return elements


def _submit_selectors(container: Tag) -> list[str]:
    selectors: list[str] = []
    for element in container.find_all(["button", "input"]):
        kind = str(element.get("type") or ("submit" if element.name == "button" else "")).casefold()
        if kind == "submit":
            selectors.append(_selector_for(element))
    return selectors


def _private_host(host: str) -> bool:
    host = host.casefold().strip("[]").rstrip(".")
    if host in _LOCAL_HOSTS or host.endswith((".local", ".localhost", ".internal")):
        return True
    try:
        return not ipaddress.ip_address(host).is_global
    except ValueError:
        return False


def _split_location(location: str) -> tuple[str, str]:
    parts = [part.strip() for part in str(location or "").split(",") if part.strip()]
    if not parts:
        return "", ""
    return parts[0], parts[-1] if len(parts) > 1 else ""


def _answer_lookup(answers: dict[str, Any], key: str) -> str | None:
    normalized = {_normalize(question): answer for question, answer in (answers or {}).items()}
    value = normalized.get(_normalize(key))
    if value is None or str(value).strip() == "":
        return None
    return str(value)


# --------------------------------------------------------------------- planning
_BRACKETED = re.compile(r"^[a-z_]+\[([A-Za-z0-9_]+)\]$")
_ID_SELECTOR = re.compile(r'^\[id="(.+)"\]$')
_TRUE = {"yes", "true", "1", "y"}


def _ats_index(packet: dict) -> dict[str, Any]:
    """The packet's ATS questions keyed by field name and by normalized label (unique labels only)."""
    questions = [item for item in dict(packet.get("ats_form") or {}).get("questions") or [] if isinstance(item, dict)]
    by_field = {str(item.get("field")): item for item in questions if item.get("field")}
    labels: dict[str, list[dict[str, Any]]] = {}
    for item in questions:
        labels.setdefault(_normalize(str(item.get("label") or "")), []).append(item)
    by_label = {label: items[0] for label, items in labels.items() if label and len(items) == 1}
    return {"by_field": by_field, "by_label": by_label}


def _ats_proposal(item: InspectedField, index: dict[str, Any]) -> dict[str, Any] | None:
    if not index["by_field"]:
        return None
    names = [item.name]
    if match := _BRACKETED.match(item.name or ""):
        names.append(match.group(1))  # classic hosted form: job_application[first_name]
    if match := _ID_SELECTOR.match(item.selector or ""):
        names.append(match.group(1))  # job-boards form: id="question_123"
    for name in names:
        if name and name in index["by_field"]:
            return index["by_field"][name]
    if item.type in {"radio", "checkbox"}:
        return None  # an option label is not the question label
    return index["by_label"].get(_normalize(item.label))


def plan_fill(inspection: FormInspection, candidate: dict, packet: dict) -> FillPlan:
    """Map form fields to verified values. Unknown required fields are never guessed."""
    plan = FillPlan()
    packet = packet or {}
    answers = dict(packet.get("answers") or {})
    ats = _ats_index(packet)
    candidate = dict(candidate or {})
    if packet.get("freeze_candidate"):
        snapshot = dict(packet.get("candidate_snapshot") or {})
        candidate = {
            "full_name": str(snapshot.get("full_name") or ""),
            "email": str(snapshot.get("email") or ""),
            "phone": str(snapshot.get("phone") or ""),
            "location": str(snapshot.get("location") or ""),
            "country": str(snapshot.get("country") or ""),
            "links": {
                key: value
                for key in ("linkedin", "github", "website", "portfolio")
                if (value := snapshot.get("links", {}).get(key))
            },
        }
    else:
        # A raw profile may hold configured fallbacks; only verified facts may be typed.
        verified = verified_candidate_snapshot(candidate)
        candidate = {key: verified[key] for key in ("full_name", "email", "phone", "location", "country", "links")}
    links = dict(candidate.get("links") or {})
    full_name = str(candidate.get("full_name") or "").strip()
    name_parts = full_name.split()
    city, country = _split_location(str(candidate.get("location") or ""))
    # The country the candidate stated in their brief (India) when the CV gives no location.
    country = country or str(candidate.get("country") or "")
    cv_path = str(packet.get("cv_path") or "")
    cover_letter = str(packet.get("cover_letter") or "")

    def add(item: InspectedField, value: str, source: str, action: str = "fill") -> None:
        plan.entries.append(
            {
                "selector": item.selector,
                "field_label": item.label or item.name,
                "field_type": item.type,
                "action": action,
                "value_source": source,
                **({"file_path": value} if action == "upload" else {"value": value}),
            }
        )

    def unresolved(item: InspectedField, note: str, *, owner: bool = False) -> None:
        label = item.label or item.name or item.selector
        if item.required:
            plan.unresolved_required.append(label)
            if owner:
                plan.owner_fields.append(label)
        plan.notes.append(f"{label}: {note}")

    filled_radio_groups: set[str] = set()
    for item in inspection.fields:
        key = _normalize(f"{item.name} {item.label}")
        label_key = _normalize(item.label or item.name)
        kind = item.type

        if kind == "password":
            unresolved(item, "password field left for the human (no credentials are entered)")
            continue
        if OTP_FIELD.search(key):
            unresolved(item, "verification/OTP field left for the human")
            continue
        if kind == "checkbox" and CONSENT_FIELD.search(key):
            unresolved(item, "consent/terms checkbox is never ticked automatically", owner=True)
            continue
        proposal = _ats_proposal(item, ats)
        if proposal is not None:
            _plan_ats_field(item, proposal, plan, add, unresolved, cv_path, filled_radio_groups)
            continue
        if DEMOGRAPHIC_FIELD.search(key):
            unresolved(item, "voluntary self-identification is left for you to answer", owner=True)
            continue

        answer = _answer_lookup(answers, item.label) or _answer_lookup(answers, item.name)
        if kind == "file":
            if re.search(r"\b(?:cv|resume|r[ée]sum[ée])\b", key) or (
                "cover" not in key and len(inspection.file_inputs) == 1
            ):
                if cv_path:
                    add(item, cv_path, "packet.cv_path", "upload")
                else:
                    unresolved(item, "no prepared CV file in the packet")
            else:
                cover_path = str(packet.get("cover_letter_path") or "")
                if "cover" in key and cover_path:
                    add(item, cover_path, "packet.cover_letter_path", "upload")
                else:
                    unresolved(item, "file upload with no verified document")
            continue
        if kind in {"radio", "checkbox", "select"}:
            if answer is None and kind == "select" and re.search(r"\bcountry\b", key) and country:
                answer = country
                source = "candidate.location"
            else:
                source = "packet.answers"
            if answer is None:
                unresolved(item, "choice question without a prepared answer")
                continue
            if kind == "select":
                matches = [
                    option for option in item.options if _normalize(option) == _normalize(answer)
                ]
                if not matches:
                    unresolved(item, "prepared answer is not one of the listed options")
                    continue
                add(item, matches[0], source, "select")
            elif kind == "radio":
                if item.name in filled_radio_groups:
                    continue
                if _normalize(item.label) == _normalize(answer):
                    filled_radio_groups.add(item.name)
                    add(item, answer, source, "check")
            elif answer.casefold() in {"yes", "true", "1", "y"}:
                add(item, "true", source, "check")
            continue

        if answer is not None:
            add(item, answer, "packet.answers")
            continue
        if kind == "email" or re.search(r"\be ?mail\b", key):
            if candidate.get("email"):
                add(item, str(candidate["email"]), "candidate.email")
            else:
                unresolved(item, "no email in the imported profile")
            continue
        if kind == "tel" or re.search(r"\b(?:phone|mobile|telephone|tel)\b", key):
            if candidate.get("phone"):
                add(item, str(candidate["phone"]), "candidate.phone")
            else:
                unresolved(item, "no phone in the imported profile")
            continue
        if re.search(r"\blinked ?in\b", key):
            if links.get("linkedin"):
                add(item, str(links["linkedin"]), "candidate.links.linkedin")
            else:
                unresolved(item, "no LinkedIn URL in the imported profile")
            continue
        if re.search(r"\bgit ?hub\b", key):
            if links.get("github"):
                add(item, str(links["github"]), "candidate.links.github")
            else:
                unresolved(item, "no GitHub URL in the imported profile")
            continue
        if re.search(r"\b(?:website|portfolio|personal site|homepage)\b", key):
            website = links.get("website") or links.get("portfolio")
            if website:
                add(item, str(website), "candidate.links.website")
            else:
                unresolved(item, "no verified portfolio/website URL")
            continue
        if re.search(r"\b(?:first|given|fore) ?name\b", key):
            if name_parts:
                add(item, name_parts[0], "candidate.full_name")
            else:
                unresolved(item, "no name in the imported profile")
            continue
        if re.search(r"\b(?:last|family|sur) ?name\b|\bsurname\b", key):
            if len(name_parts) > 1:
                add(item, " ".join(name_parts[1:]), "candidate.full_name")
            else:
                unresolved(item, "no surname in the imported profile")
            continue
        if re.search(r"\bmiddle ?name\b", key):
            unresolved(item, "middle name not separately recorded")
            continue
        if label_key in {
            "name",
            "full name",
            "your name",
            "fullname",
            "applicant name",
        } or re.search(r"\b(?:full|your|legal) name\b", key):
            if full_name:
                add(item, full_name, "candidate.full_name")
            else:
                unresolved(item, "no name in the imported profile")
            continue
        if re.search(r"\bcity\b", key) and city:
            add(item, city, "candidate.location")
            continue
        if re.search(r"\bcountry\b", key) and country:
            add(item, country, "candidate.location")
            continue
        if re.search(r"\b(?:location|where are you based|current location|address)\b", key):
            if candidate.get("location"):
                add(item, str(candidate["location"]), "candidate.location")
            else:
                unresolved(item, "no location in the imported profile")
            continue
        if kind == "textarea" or re.search(
            r"\b(?:cover letter|message|additional information|comments?|anything else|"
            r"introduce yourself|tell us about yourself)\b",
            key,
        ):
            if (
                re.search(
                    r"\b(?:cover letter|message|additional information|comments?|anything else|"
                    r"introduce yourself|tell us about yourself)\b",
                    key,
                )
                and cover_letter
            ):
                add(item, cover_letter, "packet.cover_letter")
            else:
                unresolved(item, "free-text question without a prepared answer")
            continue
        unresolved(item, "no verified value for this field")
    plan.unresolved_required = list(dict.fromkeys(plan.unresolved_required))
    plan.owner_fields = list(dict.fromkeys(plan.owner_fields))
    return plan


def _plan_ats_field(item: InspectedField, proposal: dict[str, Any], plan: FillPlan, add: Callable[..., None],
                    unresolved: Callable[..., None], cv_path: str, filled_radio_groups: set[str]) -> None:
    """Fill one field from the employer's own question, only with its verified/approved answer."""
    status = str(proposal.get("status") or "missing")
    value = str(proposal.get("value") or "")
    source = f"ats.{proposal.get('source') or 'unknown'}"
    concept = str(proposal.get("concept") or "")
    if status == "owner_only" or concept in {"consent", "demographic"}:
        unresolved(item, str(proposal.get("note") or "left for you to answer on the form"), owner=True)
        return
    if status == "skipped":
        plan.notes.append(f"{item.label or item.name}: optional; left blank.")
        return
    if status != "answered":
        unresolved(item, f"employer question not answered ({status}); answer it in the dashboard")
        return
    if item.type == "file":
        if concept == "resume_file" and cv_path:
            add(item, cv_path, "ats.approved_cv", "upload")
        else:
            unresolved(item, "file upload with no approved document")
        return
    options = list(proposal.get("options") or [])
    if item.type == "select":
        matches = [option for option in item.options if _normalize(option) == _normalize(value)]
        if not matches:
            unresolved(item, "the approved answer is not one of this field's options")
            return
        add(item, matches[0], source, "select")
        return
    if item.type == "radio":
        if item.name not in filled_radio_groups and _normalize(item.label) == _normalize(value):
            filled_radio_groups.add(item.name)
            add(item, value, source, "check")
        return
    if item.type == "checkbox":
        if value.casefold() in _TRUE:
            add(item, "true", source, "check")
        return
    if options:
        # A choice question rendered as a text box is a custom widget (e.g. a searchable
        # dropdown): typing into it may not select anything, so it is left for the owner.
        unresolved(item, "unsupported field type for a choice question; complete it yourself")
        return
    add(item, value, source)


# -------------------------------------------------------------------- assistant


class FormAssistant:
    """Inspect and pre-fill one official employer form, or hand it to the owner. Never submits."""

    def __init__(
        self,
        settings: Settings | None = None,
        guard: PermissionGuard | None = None,
        *,
        allow_local_test_hosts: bool = False,
        headless: bool | None = None,
    ):
        self.settings = settings or get_settings()
        self.guard = guard or PermissionGuard(self.settings)
        self.allow_local_test_hosts = allow_local_test_hosts
        self.headless = self.settings.form_assist_headless if headless is None else headless

    # ------------------------------------------------------------ url safety
    def url_block_reasons(self, url: str) -> list[str]:
        reasons: list[str] = []
        if is_forbidden_application_url(url):
            return ["LinkedIn and Indeed automation is permanently blocked."]
        try:
            parsed = urlparse(url)
        except ValueError:
            return ["The URL could not be parsed."]
        if parsed.scheme == "file":
            if not self.allow_local_test_hosts:
                reasons.append("Local file URLs are only allowed in tests.")
            return reasons
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            return ["Only http(s) employer URLs are supported."]
        if parsed.username or parsed.password:
            return ["URLs with embedded credentials are refused."]
        host = parsed.hostname
        if _private_host(host):
            if not self.allow_local_test_hosts:
                reasons.append("Private or local hosts are refused.")
            return reasons
        from job_hunter.agents.company_research import _safe_official_url

        if _safe_official_url(url) is None:
            reasons.append("The host is not a public internet address on a standard port.")
        return reasons

    def _file_allowed(self, path_value: str) -> bool:
        if not path_value:
            return False
        path = Path(path_value).expanduser()
        try:
            resolved = path.resolve(strict=True)
        except (FileNotFoundError, OSError):
            return False
        if not resolved.is_file():
            return False
        if self.allow_local_test_hosts:
            return True
        private_dir = Path(self.settings.private_data_dir).resolve()
        return resolved.is_relative_to(private_dir)

    # -------------------------------------------------------------- browser
    async def _launch(self):
        from playwright.async_api import async_playwright

        manager = async_playwright()
        playwright = await manager.start()
        try:
            browser = await playwright.chromium.launch(headless=self.headless)
        except Exception:
            await playwright.stop()
            raise
        return playwright, browser

    async def _inspect_page(self, page, url: str) -> FormInspection:
        html = await page.content()
        frame_urls = " ".join(frame.url for frame in page.frames)
        soup = BeautifulSoup(html, "html.parser")
        page_text = " ".join(soup.stripped_strings)
        containers: list[Tag] = [form for form in soup.find_all("form") if _field_elements(form)]
        if not containers and soup.body and _field_elements(soup.body):
            containers = [soup.body]

        inspection = FormInspection(url=url, final_url=page.url)
        inspection.captcha_detected = bool(
            CAPTCHA_MARKERS.search(html) or CAPTCHA_MARKERS.search(frame_urls)
        )
        inspection.login_required = bool(
            soup.find("input", attrs={"type": re.compile("^password$", re.I)})
            or LOGIN_WALL.search(page_text)
        )
        if not containers:
            inspection.reasons.append("No form with input fields was found on this page.")
            return inspection

        best: tuple[int, Tag, list, Any] | None = None
        for container in containers:
            fields = extract_fields(container)
            classification = classify_form(
                page_text=page_text,
                page_url=page.url,
                form_text=container.get_text(" ", strip=True)[:2000],
                fields=fields,
                form_html=str(container)[:20000],
            )
            rank = (
                0
                if classification.purpose == "recruitment"
                else 1
                if classification.appropriate_for_recruitment
                else 2
            )
            score = rank * 1000 - len(fields)
            if best is None or score < best[0]:
                best = (score, container, fields, classification)
        assert best is not None
        _, container, fields, classification = best
        elements = _field_elements(container)
        inspection.purpose = classification.purpose
        inspection.appropriate_for_recruitment = classification.appropriate_for_recruitment
        inspection.reasons.extend(classification.reasons)
        inspection.captcha_detected = inspection.captcha_detected or classification.captcha_detected
        for element, form_field in zip(elements, fields, strict=False):
            selector = _selector_for(element)
            label = form_field.label
            if form_field.field_type in {"radio", "checkbox"} and not label:
                label = str(element.get("value") or "")
            inspection.fields.append(
                InspectedField(
                    name=form_field.name,
                    label=label,
                    type=form_field.field_type,
                    required=form_field.required,
                    selector=selector,
                    options=form_field.options,
                )
            )
            if form_field.field_type == "file":
                inspection.file_inputs.append(selector)
        inspection.submit_selectors = _submit_selectors(container)
        return inspection

    async def inspect(self, url: str) -> FormInspection:
        reasons = self.url_block_reasons(url)
        if reasons:
            return FormInspection(url=url, final_url="", reasons=reasons)
        playwright, browser = await self._launch()
        try:
            page = await browser.new_page()
            await page.goto(url, wait_until="load", timeout=NAVIGATION_TIMEOUT_MS)
            final_reasons = self.url_block_reasons(page.url)
            if final_reasons:
                return FormInspection(url=url, final_url=page.url, reasons=final_reasons)
            return await self._inspect_page(page, url)
        finally:
            await browser.close()
            await playwright.stop()

    # ------------------------------------------------------------- evidence
    @staticmethod
    def _secure_dir(path: Path) -> Path:
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            os.chmod(path, 0o700)
        except OSError:
            pass
        return path

    @staticmethod
    def _secure_file(path: Path) -> None:
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass

    def _write_sidecar(
        self, path: Path, inspection: FormInspection, plan: FillPlan, candidate: dict, **extra: Any
    ) -> None:
        sensitive = {
            str(candidate.get(key) or "").strip()
            for key in ("email", "phone")
            if str(candidate.get(key) or "").strip()
        }
        entries = []
        for entry in plan.entries:
            redacted = dict(entry)
            if redacted.get("value") in sensitive or redacted.get("value_source") in {
                "candidate.email",
                "candidate.phone",
            }:
                redacted["value"] = "[redacted]"
            if redacted.get("action") == "upload":
                redacted["file_path"] = Path(str(redacted.get("file_path"))).name
            entries.append(redacted)
        payload = {
            "inspection": inspection.as_dict(),
            "plan": {**plan.as_dict(), "entries": entries},
            **extra,
        }
        path.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")
        self._secure_file(path)

    # ------------------------------------------------------------------ run
    async def run(
        self,
        url: str,
        candidate: dict,
        packet: dict,
        *,
        kind: Literal["application", "contact_form"],
        entity_id: int | str,
        content_hash: str,
        evidence_dir: Path,
        mode: FormMode = "preview",
        ledger: AttemptLedger | None = None,
        owner_action: OwnerAction | None = None,
        owner_wait_seconds: float = OWNER_WAIT_SECONDS,
        keep_open_for_review: bool = False,
    ) -> FormRunResult:
        """Fill the form (``preview``) or run one owner-assisted attempt (``assist``).

        ``owner_action`` stands in for the owner in tests (it receives the page after the
        hand-off). Without it, assist mode waits up to ``owner_wait_seconds`` in a visible
        browser for the owner to submit (a confirmation page) or close the window.
        """
        result = FormRunResult(status="failed", url=url, started_at=_now(), mode=mode)
        reasons = self.url_block_reasons(url)
        if not reasons and mode == "assist":
            if kind != "application":
                reasons = ["Only official job applications can be handed to the owner; contact forms are never submitted."]
            elif ledger is None:
                reasons = ["Assist mode needs the attempt ledger (the local API)."]
            elif owner_action is None and self.headless:
                reasons = ["Assist mode needs a visible browser so you can review and submit the form yourself."]
        if reasons:
            result.status, result.blocked_reasons, result.completed_at = "blocked", reasons, _now()
            return result

        packet = dict(packet or {})
        if packet.get("cv_path") and not self._file_allowed(str(packet["cv_path"])):
            result.notes.append("The CV path is missing or outside private storage; not uploaded.")
            packet["cv_path"] = ""
        if packet.get("cover_letter_path") and not self._file_allowed(str(packet["cover_letter_path"])):
            packet["cover_letter_path"] = ""
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        prefix = f"{kind}-{re.sub(r'[^A-Za-z0-9_-]+', '_', str(entity_id))}-{stamp}"
        try:
            self.guard.require(OutboundAction.FORM_PREFILL, entity_type="application", entity_id=entity_id,
                               content_hash=content_hash)
        except PermissionDenied as exc:
            result.status, result.blocked_reasons, result.completed_at = "blocked", list(exc.decision.reasons), _now()
            return result

        token = ""
        if mode == "assist":
            try:
                reservation = ledger.reserve(content_hash)  # type: ignore[union-attr]
            except LedgerRefused as exc:
                result.status, result.blocked_reasons, result.completed_at = "blocked", exc.reasons, _now()
                return result
            token = str(reservation.get("reservation_token") or "")
            result.attempt_id = reservation.get("id")

        def release(reason: str) -> None:
            nonlocal token
            if token and not result.handed_off:
                try:
                    ledger.release(token, reason)  # type: ignore[union-attr]
                except Exception as exc:  # noqa: BLE001 - the reservation then simply expires
                    result.notes.append(f"Could not release the reservation ({type(exc).__name__}); it expires.")
                token = ""

        playwright = browser = None
        loaded = {"done": False}
        try:
            playwright, browser = await self._launch()
            page = await browser.new_page()

            async def guard_requests(route, request) -> None:
                method = request.method.upper()
                navigation = request.is_navigation_request() and loaded["done"]
                if mode == "preview" and (method not in {"GET", "HEAD", "OPTIONS"} or navigation):
                    result.blocked_requests.append(f"{method} {urlparse(request.url).path}"[:200])
                    await route.abort()
                    return
                if mode == "assist" and result.handed_off and method not in {"GET", "HEAD", "OPTIONS"}:
                    result.owner_requests.append(f"{method} {urlparse(request.url).path}"[:200])
                await route.continue_()

            await page.route("**/*", guard_requests)
            await page.goto(url, wait_until="load", timeout=NAVIGATION_TIMEOUT_MS)
            loaded["done"] = True
            result.final_url = page.url
            final_reasons = self.url_block_reasons(page.url)
            if final_reasons:
                release("Redirected to a disallowed destination.")
                result.status = "blocked"
                result.blocked_reasons = ["Redirected to a disallowed destination.", *final_reasons]
                return result

            inspection = await self._inspect_page(page, url)
            result.purpose = inspection.purpose
            result.captcha_detected = inspection.captcha_detected
            if not inspection.fields:
                release("No form was found.")
                result.status = "manual_action_required"
                result.blocked_reasons = inspection.reasons or ["No form was found."]
                result.manual_completion_url = url
                return result
            if not inspection.appropriate_for_recruitment:
                release("The form is not a recruitment form.")
                result.status = "blocked"
                result.blocked_reasons = [
                    f"Form purpose '{inspection.purpose}' is not appropriate for a job application or recruitment "
                    "enquiry.",
                    *inspection.reasons,
                ]
                return result
            if inspection.captcha_detected or inspection.login_required:
                release("CAPTCHA or login challenge.")
                result.status = "manual_action_required"
                result.manual_completion_url = url
                result.blocked_reasons = [
                    "A CAPTCHA is present; it must be completed by a human."
                    if inspection.captcha_detected
                    else "The page requires signing in; it must be completed by a human."
                ]
                return result

            plan = plan_fill(inspection, candidate, packet)
            result.owner_fields = list(plan.owner_fields)
            fill_errors: list[str] = []
            uploads = [entry for entry in plan.entries if entry["action"] == "upload"]
            for entry in plan.entries:
                if entry["action"] == "upload":
                    continue
                if not await self._apply(page, entry, fill_errors):
                    continue
                result.filled.append(entry["field_label"])
            if mode == "preview":
                for entry in uploads:
                    result.deferred_uploads.append(entry["field_label"])
                    result.notes.append(f"{entry['field_label']}: CV upload deferred until an approved attempt.")
            result.notes.extend(plan.notes)
            blocking = [label for label in plan.unresolved_required if label not in plan.owner_fields]
            if fill_errors:
                result.notes.extend(f"Could not fill {item}" for item in fill_errors)
                blocking.extend(item.split(":", 1)[0] for item in fill_errors)
            result.unresolved_required = list(dict.fromkeys([*plan.unresolved_required, *blocking]))

            evidence = self._secure_dir(Path(evidence_dir))
            screenshot = evidence / f"{prefix}-prefill.png"
            await page.screenshot(path=str(screenshot), full_page=True)
            self._secure_file(screenshot)
            result.screenshot_path = str(screenshot)
            sidecar = evidence / f"{prefix}-plan.json"
            self._write_sidecar(sidecar, inspection, plan, candidate, kind=kind, entity_id=str(entity_id), mode=mode)
            result.sidecar_path = str(sidecar)

            if blocking:
                release("Required fields have no verified answer.")
                result.status = "manual_action_required"
                result.manual_completion_url = url
                result.blocked_reasons = ["Required fields have no verified answer: " + ", ".join(dict.fromkeys(blocking))]
                return result

            if mode == "preview":
                result.status = "prefilled_awaiting_approval"
                await self._banner(page, inspection, preview=True)
                if owner_action is not None:
                    await owner_action(page)
                elif keep_open_for_review and not self.headless:
                    await self._wait_for_owner(page, owner_wait_seconds, watch_confirmation=False)
                return result

            # ---- assist: the point of no return is committed before any upload or hand-over.
            try:
                ledger.handoff(token, content_hash)  # type: ignore[union-attr]
            except LedgerRefused as exc:
                token = ""  # the ledger cancelled the reservation itself
                result.status, result.blocked_reasons = "blocked", exc.reasons
                return result
            result.handed_off = True
            for entry in uploads:
                if await self._apply(page, entry, fill_errors):
                    result.filled.append(entry["field_label"])
                else:
                    result.notes.append(f"{entry['field_label']}: attach the approved CV yourself before submitting.")
            await self._banner(page, inspection, preview=False, owner_fields=plan.owner_fields)
            before_url = page.url
            if owner_action is not None:
                await owner_action(page)
            else:
                await self._wait_for_owner(page, owner_wait_seconds, watch_confirmation=True)
            evidence_text = await self._confirmation(page, before_url, result)
            if not page.is_closed():
                post = evidence / f"{prefix}-after-owner.png"
                try:
                    await page.screenshot(path=str(post), full_page=True)
                    self._secure_file(post)
                    result.post_submit_screenshot_path = str(post)
                except Exception:  # noqa: BLE001
                    pass
            result.status = "owner_confirmation_detected" if evidence_text else "owner_outcome_unknown"
            if not evidence_text:
                result.notes.append("No confirmation page was seen; record in the dashboard whether you submitted.")
            try:
                ledger.outcome(token, confirmation_detected=bool(evidence_text), evidence={  # type: ignore[union-attr]
                    "final_url": result.final_url, "confirmation_evidence": result.confirmation_evidence,
                    "post_submit_screenshot_path": result.post_submit_screenshot_path,
                    "screenshot_path": result.screenshot_path, "started_at": result.started_at,
                    "completed_at": _now(), "requests_after_handoff": result.owner_requests[:20],
                })
            except Exception as exc:  # noqa: BLE001 - the attempt stays handed off and becomes uncertain
                result.notes.append(f"Could not report the outcome ({type(exc).__name__}); resolve it in the dashboard.")
            return result
        except Exception as exc:  # noqa: BLE001
            release(f"Browser step failed: {type(exc).__name__}")
            if result.handed_off:
                result.status = "owner_outcome_unknown"
                result.notes.append(f"The browser stopped after the hand-off ({type(exc).__name__}); "
                                    "record in the dashboard whether you submitted.")
            else:
                result.status = "failed"
                result.blocked_reasons.append(f"Browser step failed: {type(exc).__name__}: {exc}"[:500])
                result.manual_completion_url = url
            return result
        finally:
            if browser is not None:
                try:
                    await browser.close()
                except Exception:  # noqa: BLE001
                    pass
            if playwright is not None:
                try:
                    await playwright.stop()
                except Exception:  # noqa: BLE001
                    pass
            result.completed_at = _now()

    # ------------------------------------------------------------- run helpers
    @staticmethod
    async def _apply(page, entry: dict[str, Any], errors: list[str]) -> bool:
        locator = page.locator(entry["selector"]).first
        try:
            if entry["action"] == "upload":
                await locator.set_input_files(entry["file_path"])
            elif entry["action"] == "select":
                await locator.select_option(label=entry["value"])
            elif entry["action"] == "check":
                await locator.check()
            else:
                await locator.fill(entry["value"])
            return True
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{entry['field_label']}: {type(exc).__name__}")
            return False

    @staticmethod
    async def _banner(page, inspection: FormInspection, *, preview: bool, owner_fields: list[str] | None = None) -> None:
        """Tell the owner what happens next; in preview the submit controls are also disabled."""
        if preview:
            text = "PREVIEW ONLY - submission is disabled. Nothing on this page can be sent."
        else:
            text = "Review every field. Submitting is your decision: click Submit yourself. The assistant never will."
            if owner_fields:
                text += " Complete yourself: " + ", ".join(owner_fields[:6])
        try:
            await page.evaluate(
                """([text, selectors, disable]) => {
                    const bar = document.createElement('div');
                    bar.setAttribute('data-job-hunter-banner', '1');
                    bar.textContent = text;
                    bar.style.cssText = 'position:fixed;top:0;left:0;right:0;z-index:2147483647;padding:8px;' +
                        'background:#111;color:#fff;font:14px sans-serif;text-align:center';
                    document.body.appendChild(bar);
                    if (disable) for (const s of selectors) for (const el of document.querySelectorAll(s)) el.disabled = true;
                }""",
                [text, inspection.submit_selectors, preview],
            )
        except Exception:  # noqa: BLE001 - the banner is a courtesy; request blocking is the control
            pass

    async def _wait_for_owner(self, page, seconds: float, *, watch_confirmation: bool) -> None:
        start_url = page.url
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if page.is_closed():
                return
            if watch_confirmation:
                try:
                    if page.url != start_url and CONFIRMATION_URL.search(urlparse(page.url).path):
                        return
                    if CONFIRMATION_TEXT.search(await page.inner_text("body", timeout=2_000)):
                        return
                except Exception:  # noqa: BLE001 - navigating or closed; check again
                    pass
            await asyncio.sleep(1)

    @staticmethod
    async def _confirmation(page, before_url: str, result: FormRunResult) -> str:
        """The employer's confirmation, observed only after the owner acted ("" if none)."""
        if page.is_closed():
            return ""
        try:
            await page.wait_for_load_state("load", timeout=SETTLE_TIMEOUT_MS)
        except Exception:  # noqa: BLE001
            pass
        result.final_url = page.url
        landed = urlparse(page.url)
        if page.url != before_url and CONFIRMATION_URL.search(f"{landed.path}?{landed.query}"):
            result.confirmation_evidence = f"Confirmation URL: {page.url}"
            return result.confirmation_evidence
        try:
            body_text = await page.inner_text("body", timeout=SETTLE_TIMEOUT_MS)
        except Exception:  # noqa: BLE001
            return ""
        match = CONFIRMATION_TEXT.search(body_text)
        if not match:
            return ""
        result.confirmation_evidence = body_text[max(0, match.start() - 80): match.end() + 120].strip()
        return result.confirmation_evidence
