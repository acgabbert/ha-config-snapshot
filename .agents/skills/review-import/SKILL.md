---
name: review-import
description: Review a freshly imported Home Assistant backup. Use after scripts/import-backup.py has rewritten config/ (and maybe stats/), when the user asks to review the import diff, regenerate the audit reports, or summarize what changed.
---

The user just imported today's Home Assistant backup with `scripts/import-backup.py`; the result is uncommitted in the working tree. Follow `AGENTS.md` (no live access to Home Assistant, cite file and line rather than values) and read `INSTANCE.md` for conventions and known exceptions. Review the import diff with `git status` and `git diff -- config/ stats/`, including untracked files, then regenerate the reports by running every `scripts/audit-*.py` with `.venv/bin/python` and review `git diff -- reports/`.

Report insights from this import: what changed in Home Assistant since the last snapshot (version, integrations, devices, entities, automations, scripts, helpers, dashboards), anything that looks unintended or risky, findings the reports gained or lost, and notable shifts in `stats/` if it changed. Separate real problems from churn (IDs, ordering, timestamps) and from exceptions `INSTANCE.md` already lists, and keep it brief: lead with what needs the user's attention. Suggest a commit message with the backup date and HA version, but do not commit unless asked.
