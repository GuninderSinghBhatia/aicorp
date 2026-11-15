# Change requests to frozen contracts

Sub-agents append here when they need a change to a frozen file. The Lead decides.
Format: `- [stream] file: requested change. Why. (status: open/accepted/rejected)`

- [S4] roles/ceo.py: `build_plan_messages(goal, template)` has no company cap, so the CEO cannot be told dollar budgets (and `ceo_agent_spec`/`team_agent_specs` read the cap from `settings.limits.company_budget_usd`, not the run's `company_budget_usd`). Interim, no signature change: if the runtime passes `{**template, "company_budget_usd": run.company_budget_usd}`, the plan prompt shows dollar suggestions per seat (otherwise percentages of the cap); the runtime should pass settings whose `limits.company_budget_usd` equals the run's budget when `--budget` overrides it. Proposed: add `company_budget_usd: float` to `build_plan_messages`, `ceo_agent_spec`, `tester_agent_spec` and `team_agent_specs`. (status: resolved without a contract change: S3 run_settings() passes role factories settings whose cap equals the run cap; dollar hints in the plan prompt deferred)
