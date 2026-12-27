---
tags: [system, status/needs-setup]
---
# Gmail

Your Gmail, connected through a Google OAuth client you create ([[Credentials checklist]]).
Order:
1. **read-only** first ([[Inbox Reader]]);
2. sending only after the emailer's own security review ([[Role 5 - HR emailer]]).

Every send is bound to the approved content hash and confirmed by Gmail's `SENT` label.
- Code: `job_hunter/gmail.py`, `job_hunter/email_dispatch.py`
