---
tags: [agent, status/planned]
---
# Auto-Submitter

Part of [[Role 4 - Auto-applier]].

A separate high-risk subsystem. It uses **no browser and no page JavaScript** at submit time.
It builds the exact request from the approved packet, gets a [[Policy Approver]] approval for
that request's hash and a fresh [[Independent Verifier]] pass, reserves in the
[[Attempt Ledger]], then sends **once** to the employer's allow-listed ATS endpoint. It never
retries automatically; a crash → `uncertain` → you.

It is never used for CAPTCHA, login or multi-step forms. It stays off until [[Codex]] reviews it
and [[Shadow mode]] passes.
Open question: the documented ATS submit APIs require the employer's own key. Measuring real
forms (Phase 0) decides whether this is possible at all.

- Code: `planned; design in docs/AUTO_SUBMIT_THREAT_MODEL.md`
- Never reuses: [[Offline Form Assistant]]
