---
tags: [agent, status/needs-setup]
---
# Recruiter Outreach

Part of [[Role 5 - HR emailer]].

Picks a contact by hierarchy:
1. an official recruitment email;
2. a careers contact;
3. a talent contact;
4. a recruiter;
5. a founder or CTO with a published address;
6. a contact form.

It writes a company-specific draft that quotes the employer's own site. It never guesses an
address. It sends nothing until [[Gmail]] is connected and sending is enabled.

- Code: `job_hunter/agents/outreach.py`
- Uses: [[Company Website Intelligence]]
- Next: [[Independent Verifier]] → [[Gmail]]
