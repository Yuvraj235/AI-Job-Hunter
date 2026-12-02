"""Host-side browser assistance for official employer forms (Playwright)."""

from job_hunter.browser.form_assistant import (
    FillPlan,
    FormAssistant,
    FormInspection,
    FormRunResult,
    InspectedField,
    plan_fill,
)

__all__ = [
    "FillPlan",
    "FormAssistant",
    "FormInspection",
    "FormRunResult",
    "InspectedField",
    "plan_fill",
]
