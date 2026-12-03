"""Centralised candidate policy gate (P0 audit item 1).

The candidate stays in India and wants junior / entry-level remote AI roles in English.
Every job must pass all of these checks before an application packet is prepared:

* remote work only (onsite and hybrid are rejected; unclear arrangements need review);
* explicit, evidenced acceptance of candidates working from India;
* an employee, contractor or employer-of-record engagement supported by evidence;
* junior or entry-level seniority (mid, senior, lead, staff, principal, director rejected,
  including levelled or mixed titles such as "Engineer II" or "Junior/Senior");
* a maximum required experience of one year (ranges keep both bounds);
* an English-language role.

Each check returns ``pass`` / ``review`` / ``reject`` with a reason and evidence. The gate
never reads the match score: a score of 100 cannot override a failed check.
"""

from __future__ import annotations

import re
from typing import Any, Literal

from pydantic import BaseModel, Field

from job_hunter.language import language_status
from job_hunter.schemas import EligibilityStatus, normalize_eligibility
from job_hunter.taxonomy import non_english_language_requirement, seniority_assessment

MAX_REQUIRED_EXPERIENCE_YEARS = 1.0
REJECTED_LEVELS = {"mid", "senior", "lead", "staff", "principal", "director"}
# Structured job types ("Full-time", "Contract") describe hours or tenure as reported by a
# source; they never establish who employs the candidate. They are kept only as hints.
CONTRACT_JOB_TYPE_RE = re.compile(r"\b(?:contract|contractor|freelance|temporary|temp|b2b)\b", re.I)
EMPLOYEE_JOB_TYPE_RE = re.compile(r"\b(?:full[\s_-]?time|fulltime|permanent|part[\s_-]?time|employee)\b", re.I)
# Direct employment needs wording that names the employment relationship itself, not the
# schedule: "full-time employee", "as an employee", "direct hire", "on our payroll",
# "permanent employment contract". "Full-time role/position/job" is only a schedule.
DIRECT_EMPLOYEE_RE = re.compile(
    r"\b(?:"
    r"(?:full[- ]time|permanent|salaried|w-?2|direct) employees?|"
    r"(?:as|become|becoming) an? (?:full[- ]time |permanent |salaried )?employee|"
    r"employed (?:directly )?by us|employed directly by|"
    r"direct[- ]hire|on our (?:own )?payroll|"
    r"(?:direct|permanent) employment|full[- ]time employment (?:with|at|by)|"
    r"(?:permanent|indefinite|unlimited|direct) employment contract|employment contract with us|"
    r"employee (?:position|role)"
    r")\b",
    re.I,
)
EMPLOYEE_TEXT_RE = DIRECT_EMPLOYEE_RE  # Backwards-compatible name.
_EMPLOYEE_NEGATION_RE = re.compile(
    r"\b(?:not|no|never|isn't|isnt|won't|will not|rather than|instead of|non)\b[^.;\n]{0,40}"
    r"\b(?:employees?|employment|employed|payroll|hire)\b",
    re.I,
)
_EOR_MENTION_RE = re.compile(r"\b(?:employer of record|eor|deel|remote\.com|oyster|papaya global|multiplier)\b", re.I)


def direct_employee_evidence(text: str) -> str:
    """The sentence that states direct employment by the employer ("" when none does).

    Negated wording ("not an employee", "rather than direct employment") and sentences that
    describe an employer of record are not direct-employment evidence.
    """
    for sentence in re.split(r"(?<=[.!?])\s+|\n+", text or ""):
        match = DIRECT_EMPLOYEE_RE.search(sentence)
        if not match or _EMPLOYEE_NEGATION_RE.search(sentence) or _EOR_MENTION_RE.search(sentence):
            continue
        return " ".join(sentence.split())[:300]
    return ""


ONSITE_OR_HYBRID_RE = re.compile(
    r"\b(?:this (?:is an? )?(?:role|position|job) is (?:a )?(?:hybrid|on[- ]?site|in[- ]office|office[- ]based)|"
    r"(?:hybrid|on[- ]?site|in[- ]office|office[- ]based|in[- ]person) (?:role|position|working model|work model|"
    r"arrangement|requirement|presence (?:is )?required)|"
    r"(?:\d|one|two|three|four|five)\s+days?\s+(?:a|per|each)\s+week\s+(?:in|at|from)\s+(?:the|our)\s+office|"
    r"(?:must|required to|expected to|need to) (?:work|be) (?:on[- ]?site|in (?:the|our) office)|"
    r"not (?:a )?(?:fully )?remote(?: role| position)?)\b",
    re.I,
)

Decision = Literal["pass", "review", "reject"]


class PolicyCheck(BaseModel):
    name: str
    decision: Decision
    reason: str
    evidence: dict[str, Any] = Field(default_factory=dict)


class CandidatePolicyDecision(BaseModel):
    decision: Decision
    hard_failures: list[str] = Field(default_factory=list)
    review_reasons: list[str] = Field(default_factory=list)
    checks: dict[str, PolicyCheck] = Field(default_factory=dict)

    @property
    def passed(self) -> bool:
        return self.decision == "pass"

    def blocking_reasons(self) -> list[str]:
        return [*self.hard_failures, *self.review_reasons]


def _check(name: str, decision: Decision, reason: str, **evidence: Any) -> PolicyCheck:
    return PolicyCheck(name=name, decision=decision, reason=reason, evidence=evidence)


class CandidatePolicyGate:
    """Deterministic, score-independent gate applied before packet preparation."""

    def __init__(self, *, min_eligibility_confidence: float = 0.8, english_only: bool = True) -> None:
        self.min_eligibility_confidence = min_eligibility_confidence
        self.english_only = english_only

    # -------------------------------------------------------------- checks
    def remote(self, job: dict[str, Any]) -> PolicyCheck:
        details = dict(job.get("eligibility_details") or {})
        remote_type = str(job.get("remote_type") or "unknown").casefold().strip()
        arrangement = str(details.get("work_arrangement") or "unknown").casefold()
        location = str(job.get("location") or "")
        description = str(job.get("description") or "")
        onsite_text = ONSITE_OR_HYBRID_RE.search(f"{job.get('title', '')}\n{description}")
        if "hybrid" in remote_type or arrangement == "hybrid":
            return _check("remote", "reject", "The role is hybrid; only fully remote roles are accepted.",
                          remote_type=remote_type, work_arrangement=arrangement)
        if remote_type in {"onsite", "on-site", "office", "in office", "in-office"} or arrangement == "onsite":
            return _check("remote", "reject", "The role is on-site; only fully remote roles are accepted.",
                          remote_type=remote_type, work_arrangement=arrangement)
        is_remote = (
            "remote" in remote_type
            or remote_type == "worldwide"
            or arrangement == "remote"
            or bool(re.search(r"\bremote\b", location, re.I))
        )
        if onsite_text:
            quote = onsite_text.group(0)
            if is_remote:
                return _check("remote", "review",
                              f"Listed as remote, but the description says \"{quote}\"; confirm it is fully remote.",
                              quote=quote)
            return _check("remote", "reject", f"The description requires office presence (\"{quote}\").", quote=quote)
        if is_remote:
            return _check("remote", "pass", "The role is listed as remote.",
                          remote_type=remote_type, work_arrangement=arrangement, location=location)
        return _check("remote", "review", "The work arrangement is not stated as remote; confirm before applying.",
                      remote_type=remote_type, work_arrangement=arrangement, location=location)

    def india(self, job: dict[str, Any]) -> PolicyCheck:
        status = normalize_eligibility(job.get("eligibility_status"))
        details = dict(job.get("eligibility_details") or {})
        confidence = float(job.get("eligibility_confidence") or details.get("confidence") or 0.0)
        quote = str(details.get("evidence_quote") or details.get("india_evidence") or "")
        url = str(details.get("evidence_url") or details.get("source_url") or "")
        evidence = {
            "status": status,
            "confidence": confidence,
            "quote": quote,
            "url": url,
            "page_type": str(details.get("evidence_page_type") or ""),
            "verified_at": str(details.get("verified_at") or ""),
            "negative_evidence": details.get("india_negative_evidence") or [],
        }
        if status == EligibilityStatus.INELIGIBLE.value:
            return _check("india", "reject", str(job.get("eligibility_reason") or "Not open to candidates in India."),
                          **evidence)
        if status == EligibilityStatus.UNKNOWN_REQUIRES_REVIEW.value:
            return _check("india", "review",
                          "India eligibility is not explicitly evidenced: " + str(job.get("eligibility_reason") or ""),
                          **evidence)
        if confidence < self.min_eligibility_confidence:
            return _check("india", "review",
                          f"India eligibility confidence {confidence:.2f} is below {self.min_eligibility_confidence:.2f}.",
                          **evidence)
        if not quote or not url:
            return _check("india", "review", "India eligibility lacks a quoted source and URL.", **evidence)
        return _check("india", "pass", f"India eligibility is evidenced ({status}).", **evidence)

    def employment_model(self, job: dict[str, Any]) -> PolicyCheck:
        """Employee, contractor or EOR only when the posting's own wording evidences it.

        A structured job type (e.g. ``Full-time``) is never enough: it says how many hours,
        not whether the employer itself employs the candidate, contracts them, or uses an
        employer of record.
        """
        status = normalize_eligibility(job.get("eligibility_status"))
        details = dict(job.get("eligibility_details") or {})
        job_type = str(job.get("job_type") or "")
        description = str(job.get("description") or "")
        model = str(details.get("employment_model") or "")
        model_quote = str(details.get("employment_model_evidence") or "")
        hint = f" The job type '{job_type}' describes hours or tenure, not the employer relationship." if job_type else ""
        if status == EligibilityStatus.ELIGIBLE_EOR.value:
            if model == "eor" and model_quote:
                return _check("employment_model", "pass", "Employer-of-record engagement is evidenced.",
                              model="eor", quote=model_quote)
            return _check("employment_model", "review",
                          "Classified as EOR without role-level employer-of-record wording.", model=model or "unknown")
        if status == EligibilityStatus.ELIGIBLE_CONTRACTOR.value:
            if model == "contractor" and model_quote:
                return _check("employment_model", "pass", "Contractor engagement is evidenced.",
                              model="contractor", quote=model_quote)
            return _check("employment_model", "review",
                          "Classified as contractor without contractor wording in the posting." + hint,
                          model=model or "unknown", job_type=job_type)
        if model in {"employee", "contractor", "eor"} and model_quote:
            return _check("employment_model", "pass", f"{model.capitalize()} engagement is evidenced.",
                          model=model, quote=model_quote)
        quote = direct_employee_evidence(description)
        if quote:
            return _check("employment_model", "pass", "Direct employment is stated in the posting.",
                          model="employee", quote=quote)
        return _check("employment_model", "review",
                      "The engagement (direct employee, contractor or employer of record) is not evidenced by "
                      "the posting; confirm with the employer." + hint,
                      model="unknown", job_type=job_type)

    def seniority(self, job: dict[str, Any], assessment: dict[str, Any]) -> PolicyCheck:
        level = assessment["level"]
        title = str(job.get("title") or "")
        evidence = {
            "level": level,
            "title": title,
            "non_entry_markers": assessment["non_entry_markers"],
            "entry_markers": assessment["entry_markers"],
            "description_signal": assessment["description_signal"],
        }
        if assessment["non_entry_markers"]:
            markers = ", ".join(assessment["non_entry_markers"])
            return _check("seniority", "reject",
                          f"The title signals a {level}-level role ({markers}); only junior/entry-level roles qualify.",
                          **evidence)
        if level in REJECTED_LEVELS:
            source = assessment["description_signal"] or f"required experience {assessment['experience']['required']}"
            if assessment["entry_markers"]:
                return _check("seniority", "review",
                              f"The title says entry level but the posting signals {level} ({source}).", **evidence)
            return _check("seniority", "reject", f"The posting signals a {level}-level role ({source}).", **evidence)
        if level == "junior":
            return _check("seniority", "pass", "Junior / entry-level role.", **evidence)
        if level == "intern":
            return _check("seniority", "review",
                          "Internship or trainee role: confirm it is a junior position you want.", **evidence)
        return _check("seniority", "review",
                      "No junior or entry-level signal in the title or experience requirement.", **evidence)

    def experience(self, job: dict[str, Any], assessment: dict[str, Any]) -> PolicyCheck:
        parsed = assessment["experience"]
        required = parsed["required"]
        evidence = {
            "lower": parsed["lower"],
            "upper": parsed["upper"],
            "required": required,
            "open_ended": parsed["open_ended"],
            "quotes": [item["quote"] for item in parsed["mentions"]][:5] or parsed["ambiguous_quotes"],
        }
        if required is not None and float(required) > MAX_REQUIRED_EXPERIENCE_YEARS:
            bound = (
                f"{parsed['lower']:g}-{parsed['upper']:g}" if parsed["upper"] is not None
                else f"{parsed['lower']:g}+"
            )
            return _check("experience", "reject",
                          f"Requires {bound} years of experience; the maximum accepted is "
                          f"{MAX_REQUIRED_EXPERIENCE_YEARS:g} year.", **evidence)
        if required is not None:
            return _check("experience", "pass",
                          f"Required experience is at most {float(required):g} year(s).", **evidence)
        if parsed["ambiguous"]:
            return _check("experience", "review",
                          "The experience requirement is ambiguous (\"" + parsed["ambiguous_quotes"][0][:120]
                          + "\"); confirm it is entry level.", **evidence)
        if assessment["level"] in {"junior", "intern"}:
            return _check("experience", "pass", "No years requirement; the title is entry level.", **evidence)
        return _check("experience", "review", "No experience requirement is stated.", **evidence)

    def english(self, job: dict[str, Any]) -> PolicyCheck:
        status, reason = language_status(str(job.get("language") or ""), str(job.get("description") or ""))
        other = non_english_language_requirement(f"{job.get('title', '')} {job.get('description', '')}")
        if other and self.english_only:
            return _check("english", "reject", f"The posting requires {other}.", language=other)
        if status == "reject":
            return _check("english", "reject", reason, language=str(job.get("language") or ""))
        if status == "unknown":
            return _check("english", "review", reason, language=str(job.get("language") or ""))
        return _check("english", "pass", reason, language=str(job.get("language") or ""))

    # ------------------------------------------------------------ evaluate
    def evaluate(self, job: dict[str, Any]) -> CandidatePolicyDecision:
        assessment = seniority_assessment(str(job.get("title") or ""), str(job.get("description") or ""))
        checks = [
            self.remote(job),
            self.india(job),
            self.employment_model(job),
            self.seniority(job, assessment),
            self.experience(job, assessment),
            self.english(job),
        ]
        hard = [f"{check.name}: {check.reason}" for check in checks if check.decision == "reject"]
        review = [f"{check.name}: {check.reason}" for check in checks if check.decision == "review"]
        decision: Decision = "reject" if hard else "review" if review else "pass"
        return CandidatePolicyDecision(
            decision=decision,
            hard_failures=hard,
            review_reasons=review,
            checks={check.name: check for check in checks},
        )


def evaluate_candidate_policy(
    job: dict[str, Any], *, min_eligibility_confidence: float = 0.8, english_only: bool = True
) -> CandidatePolicyDecision:
    return CandidatePolicyGate(
        min_eligibility_confidence=min_eligibility_confidence, english_only=english_only
    ).evaluate(job)
