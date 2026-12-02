"""Pure helpers for recognising and classifying employer web forms.

Used by company research (static HTML) and by the Playwright form assistant (live DOM).
A form is only "appropriate for recruitment" when its purpose is clearly careers/
recruitment. General contact forms are recorded but are never used for applications
unless the page explicitly invites job or CV enquiries; sales, support and newsletter
forms are never used.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from bs4 import BeautifulSoup, Tag

RECRUITMENT_TERMS = re.compile(
    r"\b(?:career|careers|job|jobs|apply|application|applicant|candidate|resume|r[ée]sum[ée]|cv|"
    r"cover letter|open application|general application|speculative|talent|join (?:us|our team)|"
    r"recruit(?:ing|ment|er)?|hiring|vacanc(?:y|ies)|position)\b",
    re.I,
)
SALES_TERMS = re.compile(
    r"\b(?:demo|pricing|quote|sales|book a call|talk to sales|request a demo|partnership|"
    r"partner with|purchase|buy|enterprise plan|trial)\b",
    re.I,
)
SUPPORT_TERMS = re.compile(r"\b(?:support|help ?desk|ticket|bug report|troubleshoot|billing)\b", re.I)
NEWSLETTER_TERMS = re.compile(r"\b(?:newsletter|subscribe|mailing list|updates? by email)\b", re.I)
CAPTCHA_MARKERS = re.compile(
    r"(?:g-recaptcha|recaptcha|hcaptcha|h-captcha|cf-turnstile|turnstile|captcha|friendly-challenge|"
    r"arkoselabs|funcaptcha)",
    re.I,
)
EXPLICIT_JOB_ENQUIRY = re.compile(
    r"\b(?:send (?:us )?your (?:cv|resume)|job enquir(?:y|ies)|career enquir(?:y|ies)|"
    r"interested in working (?:with|for|at) us|don'?t see (?:a|the) (?:role|position|job)|"
    r"general application|open application|speculative application)\b",
    re.I,
)


@dataclass
class FormField:
    name: str
    label: str
    field_type: str
    required: bool = False
    options: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "name": self.name,
            "label": self.label,
            "type": self.field_type,
            "required": self.required,
            "options": self.options,
        }


@dataclass
class FormClassification:
    purpose: str  # recruitment | general_contact | sales | support | newsletter | unknown
    appropriate_for_recruitment: bool
    supports_file_upload: bool
    captcha_detected: bool
    reasons: list[str] = field(default_factory=list)


def _label_for(form: Tag, element: Tag) -> str:
    element_id = element.get("id")
    if element_id:
        label = form.find("label", attrs={"for": element_id})
        if label:
            return label.get_text(" ", strip=True)[:200]
    parent_label = element.find_parent("label")
    if parent_label:
        return parent_label.get_text(" ", strip=True)[:200]
    for attribute in ("aria-label", "placeholder", "title"):
        if element.get(attribute):
            return str(element.get(attribute))[:200]
    return ""


def extract_fields(form: Tag) -> list[FormField]:
    fields: list[FormField] = []
    for element in form.find_all(["input", "textarea", "select"]):
        field_type = (
            "textarea"
            if element.name == "textarea"
            else "select"
            if element.name == "select"
            else str(element.get("type") or "text").casefold()
        )
        if field_type in {"hidden", "submit", "button", "image", "reset"}:
            continue
        options = (
            [option.get_text(" ", strip=True)[:120] for option in element.find_all("option")][:50]
            if element.name == "select"
            else []
        )
        fields.append(
            FormField(
                name=str(element.get("name") or element.get("id") or "")[:200],
                label=_label_for(form, element),
                field_type=field_type,
                required=element.has_attr("required")
                or str(element.get("aria-required", "")).casefold() == "true",
                options=options,
            )
        )
    return fields


def classify_form(
    *, page_text: str, page_url: str, form_text: str, fields: list[FormField], form_html: str = ""
) -> FormClassification:
    """Classify a form's purpose from its own text, its fields and the hosting page."""
    field_text = " ".join(f"{item.name} {item.label} {' '.join(item.options)}" for item in fields)
    local = f"{form_text} {field_text}"
    context = f"{page_url} {page_text[:4000]}"
    supports_upload = any(item.field_type == "file" for item in fields)
    captcha = bool(CAPTCHA_MARKERS.search(form_html or "")) or bool(
        CAPTCHA_MARKERS.search(page_text[:2000])
    )
    reasons: list[str] = []
    upload_cv = supports_upload and re.search(r"\b(?:cv|resume|r[ée]sum[ée])\b", field_text, re.I)

    if NEWSLETTER_TERMS.search(local) and len(fields) <= 2:
        return FormClassification("newsletter", False, supports_upload, captcha, ["Newsletter sign-up."])
    if upload_cv or (RECRUITMENT_TERMS.search(local) and RECRUITMENT_TERMS.search(context)):
        reasons.append("Form or page explicitly concerns careers/applications.")
        return FormClassification("recruitment", True, supports_upload, captcha, reasons)
    if SALES_TERMS.search(local):
        return FormClassification("sales", False, supports_upload, captcha, ["Sales or demo form."])
    if SUPPORT_TERMS.search(local):
        return FormClassification("support", False, supports_upload, captcha, ["Support form."])
    if re.search(r"\b(?:contact|message|enquiry|inquiry|get in touch)\b", f"{local} {context}", re.I):
        explicit = bool(EXPLICIT_JOB_ENQUIRY.search(context))
        reasons.append(
            "General contact form; page explicitly invites job/CV enquiries."
            if explicit
            else "General contact form without an explicit invitation for job enquiries."
        )
        return FormClassification("general_contact", explicit, supports_upload, captcha, reasons)
    return FormClassification("unknown", False, supports_upload, captcha, ["Purpose unclear."])


def forms_in_html(page_html: str, page_url: str) -> list[dict]:
    """Return classified forms found in static HTML."""
    soup = BeautifulSoup(page_html, "html.parser")
    page_text = " ".join(soup.stripped_strings)
    results: list[dict] = []
    for form in soup.find_all("form"):
        fields = extract_fields(form)
        if not fields:
            continue
        if len(fields) == 1 and fields[0].field_type in {"search", "text"} and re.search(
            r"search|query|^q$", f"{fields[0].name} {fields[0].label}", re.I
        ):
            continue
        classification = classify_form(
            page_text=page_text,
            page_url=page_url,
            form_text=form.get_text(" ", strip=True)[:2000],
            fields=fields,
            form_html=str(form)[:20000],
        )
        results.append(
            {
                "url": page_url,
                "purpose": classification.purpose,
                "appropriate_for_recruitment": classification.appropriate_for_recruitment,
                "supports_file_upload": classification.supports_file_upload,
                "captcha_detected": classification.captcha_detected,
                "fields": [item.as_dict() for item in fields],
                "reasons": classification.reasons,
            }
        )
    return results
