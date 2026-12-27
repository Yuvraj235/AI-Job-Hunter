---
tags: [agent, status/planned]
---
# Inbox Reader

Part of [[Role 5 - HR emailer]].

Read-only Gmail access (`gmail.readonly`, its own token, which can never send). It turns
[[Naukri job alerts]] into leads (title and company only, never opening naukri.com), matches
application-confirmation emails to submissions, and detects employer replies. Email bodies are
untrusted data.

- Code: `planned (job_hunter/gmail.py + a new inbox module)`
- Feeds: [[Independent Verifier]], [[Role 1 - Researcher]], [[Follow-Up]]
- Needs: [[Gmail]]
