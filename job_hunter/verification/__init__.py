"""Independent verifier: re-establishes what other agents claimed, from fresh evidence, before
any external action (docs/VERIFIER_DESIGN.md). It never imports the agents it checks."""

from job_hunter.verification.records import (
    VERIFIER_VERSION,
    latest_record,
    require_fresh_verification,
    verdict_for,
)

__all__ = ["VERIFIER_VERSION", "latest_record", "require_fresh_verification", "verdict_for"]
