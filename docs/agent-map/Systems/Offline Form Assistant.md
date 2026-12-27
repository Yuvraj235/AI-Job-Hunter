---
tags: [system, status/built]
---
# Offline Form Assistant

It opens the employer's form in a visible browser and **cuts the network before filling
anything**, so nothing in it can be sent, even if Submit is clicked. You then submit in your
own browser. It is never reused as the [[Auto-Submitter]].
- Code: `job_hunter/browser/form_assistant.py`, `job_hunter/browser/network_guard.py`
