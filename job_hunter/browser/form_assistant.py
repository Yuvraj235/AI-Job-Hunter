"""Playwright assistant for official employer application and careers-contact forms.

What it does, in order:

1. Refuses LinkedIn/Indeed, non-HTTP(S) URLs and private/local hosts.
2. Opens exactly one page (no crawling), finds the most relevant form and classifies it
   with :mod:`job_hunter.forms`. Forms that are not appropriate for recruitment
   (sales, support, newsletter, unclear general contact) are never used.
3. Builds a deterministic fill plan from verified candidate data and the prepared
   application packet only. Missing required answers are reported, never invented.
   Password/OTP fields and consent/terms checkboxes are always left to the human.
4. Fills verified text fields and stores a screenshot plus a redacted JSON sidecar as
   evidence. CV file selection is deferred until an approved submission attempt.
5. Stops for a human when a CAPTCHA, login wall or unresolved required field appears.
6. Submits only when ``submit=True`` *and* the central :class:`PermissionGuard`
   allows the action (emergency stop off, DRY_RUN off, the per-action switch on,
   a current human approval for this exact content, and the daily cap not reached).
   Success is recorded only when the employer page shows confirmation evidence.
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

from bs4 import BeautifulSoup, Tag

from job_hunter.candidate_facts import verified_candidate_snapshot
from job_hunter.config import Settings, get_settings
from job_hunter.forms import CAPTCHA_MARKERS, classify_form, extract_fields
from job_hunter.permissions import OutboundAction, PermissionDenied, PermissionGuard
from job_hunter.policy import is_forbidden_application_url

FormStatus = Literal[
    "prefilled_awaiting_approval",
    "manual_action_required",
    "blocked",
    "submitted_confirmed",
    "submit_unconfirmed",
    "failed",
]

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

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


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


def plan_fill(inspection: FormInspection, candidate: dict, packet: dict) -> FillPlan:
    """Map form fields to verified values. Unknown required fields are never guessed."""
    plan = FillPlan()
    packet = packet or {}
    answers = dict(packet.get("answers") or {})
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

    def unresolved(item: InspectedField, note: str) -> None:
        label = item.label or item.name or item.selector
        if item.required:
            plan.unresolved_required.append(label)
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
            unresolved(item, "consent/terms checkbox is never ticked automatically")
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
    return plan


# -------------------------------------------------------------------- assistant


class FormAssistant:
    """Inspect, pre-fill and (only when permitted) submit one official employer form."""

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
        submit: bool = False,
    ) -> FormRunResult:
        started = _now()
        result = FormRunResult(status="failed", url=url, started_at=started)
        reasons = self.url_block_reasons(url)
        if reasons:
            result.status = "blocked"
            result.blocked_reasons = reasons
            result.completed_at = _now()
            return result

        packet = dict(packet or {})
        if packet.get("cv_path") and not self._file_allowed(str(packet["cv_path"])):
            result.notes.append("The CV path is missing or outside private storage; not uploaded.")
            packet["cv_path"] = ""
        if packet.get("cover_letter_path") and not self._file_allowed(
            str(packet["cover_letter_path"])
        ):
            packet["cover_letter_path"] = ""

        action = (
            OutboundAction.APPLICATION_SUBMIT
            if kind == "application"
            else OutboundAction.CONTACT_FORM_SUBMIT
        )
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        prefix = f"{kind}-{re.sub(r'[^A-Za-z0-9_-]+', '_', str(entity_id))}-{stamp}"
        playwright = browser = None
        try:
            playwright, browser = await self._launch()
            page = await browser.new_page()
            await page.goto(url, wait_until="load", timeout=NAVIGATION_TIMEOUT_MS)
            result.final_url = page.url
            final_reasons = self.url_block_reasons(page.url)
            if final_reasons:
                result.status = "blocked"
                result.blocked_reasons = ["Redirected to a disallowed destination.", *final_reasons]
                return result

            inspection = await self._inspect_page(page, url)
            result.purpose = inspection.purpose
            result.captcha_detected = inspection.captcha_detected
            if not inspection.fields:
                result.status = "manual_action_required"
                result.blocked_reasons = inspection.reasons or ["No form was found."]
                result.manual_completion_url = url
                return result
            if not inspection.appropriate_for_recruitment:
                result.status = "blocked"
                result.blocked_reasons = [
                    f"Form purpose '{inspection.purpose}' is not appropriate for a job "
                    "application or recruitment enquiry.",
                    *inspection.reasons,
                ]
                return result

            if inspection.captcha_detected or inspection.login_required:
                result.status = "manual_action_required"
                result.manual_completion_url = url
                result.blocked_reasons = [
                    "A CAPTCHA is present; it must be completed by a human."
                    if inspection.captcha_detected
                    else "The page requires signing in; it must be completed by a human."
                ]
                return result

            plan = plan_fill(inspection, candidate, packet)
            if submit and plan.unresolved_required:
                result.status = "manual_action_required"
                result.unresolved_required = list(dict.fromkeys(plan.unresolved_required))
                result.manual_completion_url = url
                result.blocked_reasons = [
                    "Required fields have no verified answer: "
                    + ", ".join(result.unresolved_required)
                ]
                return result

            try:
                self.guard.require(
                    OutboundAction.FORM_PREFILL,
                    entity_type="application",
                    entity_id=entity_id,
                    content_hash=content_hash,
                )
                if submit:
                    self.guard.require(
                        action,
                        entity_type="application",
                        entity_id=entity_id,
                        content_hash=content_hash,
                    )
            except PermissionDenied as exc:
                result.status = "blocked"
                result.blocked_reasons = list(exc.decision.reasons)
                return result

            fill_errors: list[str] = []
            required_labels = {
                item.label or item.name for item in inspection.fields if item.required
            }
            for entry in plan.entries:
                if entry["action"] == "upload" and not submit:
                    label = entry["field_label"]
                    result.notes.append(
                        f"{label}: CV upload deferred until an approved submission."
                    )
                    if label in required_labels:
                        result.unresolved_required.append(label)
                    continue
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
                    result.filled.append(entry["field_label"])
                except Exception as exc:  # noqa: BLE001
                    fill_errors.append(f"{entry['field_label']}: {type(exc).__name__}")
            result.unresolved_required.extend(plan.unresolved_required)
            result.unresolved_required = list(dict.fromkeys(result.unresolved_required))
            result.notes.extend(plan.notes)
            if fill_errors:
                result.notes.extend(f"Could not fill {item}" for item in fill_errors)
                result.unresolved_required.extend(item.split(":", 1)[0] for item in fill_errors)

            evidence = self._secure_dir(Path(evidence_dir))
            screenshot = evidence / f"{prefix}-prefill.png"
            await page.screenshot(path=str(screenshot), full_page=True)
            self._secure_file(screenshot)
            result.screenshot_path = str(screenshot)
            sidecar = evidence / f"{prefix}-plan.json"
            self._write_sidecar(
                sidecar, inspection, plan, candidate, kind=kind, entity_id=str(entity_id)
            )
            result.sidecar_path = str(sidecar)

            if result.unresolved_required:
                result.status = "manual_action_required"
                result.manual_completion_url = url
                result.blocked_reasons = [
                    "Required fields have no verified answer: "
                    + ", ".join(result.unresolved_required)
                ]
                return result
            if not submit:
                result.status = "prefilled_awaiting_approval"
                return result

            try:
                self.guard.require(
                    action,
                    entity_type="application",
                    entity_id=entity_id,
                    content_hash=content_hash,
                )
            except PermissionDenied as exc:
                result.status = "blocked"
                result.blocked_reasons = list(exc.decision.reasons)
                return result
            if not inspection.submit_selectors:
                result.status = "manual_action_required"
                result.manual_completion_url = url
                result.blocked_reasons = ["No submit control was identified."]
                return result

            before_url = page.url
            try:
                await page.locator(inspection.submit_selectors[0]).first.click()
                result.submitted = True
                await page.wait_for_timeout(500)
                try:
                    await page.wait_for_load_state("networkidle", timeout=SETTLE_TIMEOUT_MS)
                except Exception:  # noqa: BLE001
                    pass
                result.final_url = page.url
                body_text = ""
                try:
                    body_text = await page.inner_text("body", timeout=SETTLE_TIMEOUT_MS)
                except Exception:  # noqa: BLE001
                    pass
                post = evidence / f"{prefix}-post-submit.png"
                try:
                    await page.screenshot(path=str(post), full_page=True)
                    self._secure_file(post)
                    result.post_submit_screenshot_path = str(post)
                except Exception:  # noqa: BLE001
                    pass
                text_match = CONFIRMATION_TEXT.search(body_text)
                landed = urlparse(page.url)
                if page.url != before_url and CONFIRMATION_URL.search(
                    f"{landed.path}?{landed.query}"
                ):
                    result.status = "submitted_confirmed"
                    result.confirmation_evidence = f"Confirmation URL: {page.url}"
                elif text_match:
                    result.status = "submitted_confirmed"
                    start = max(0, text_match.start() - 80)
                    result.confirmation_evidence = body_text[start : text_match.end() + 120].strip()
                else:
                    result.status = "submit_unconfirmed"
                    result.notes.append(
                        "The submit control was clicked but no confirmation was shown; "
                        "verify manually before recording a submission."
                    )
            except Exception as exc:  # noqa: BLE001
                result.status = "submit_unconfirmed" if result.submitted else "failed"
                result.notes.append(f"Submission step error: {type(exc).__name__}")
                result.manual_completion_url = url
            return result
        except Exception as exc:  # noqa: BLE001
            if result.status not in {"submit_unconfirmed", "submitted_confirmed"}:
                result.status = "failed"
                result.blocked_reasons.append(
                    f"Browser step failed: {type(exc).__name__}: {exc}"[:500]
                )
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
