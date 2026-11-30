# Admin console and operator workflows

[한국어](admin-ui.md) · **English** · [Comparison index](README.en.md)

Each change connects what administrators see with the underlying policy or data. The detailed guide provides screenshots and interaction steps. [English admin guide](../guides/admin-guide.en.html)

## Dashboard charges, usage, and reporting time

- **Before** — The baseline Dashboard summarized usage, cost, and budgets.
- **Problem** — Search mixed into model charges, while success-only totals could disagree with budget spend. A reporting date boundary could also be confused with the browser's local display time.
- **Solution** — The Dashboard adds app and period filters, separate model and search charges, and the shared billability rule. Sub-cent formatting preserves access to exact amounts. Reporting and browser time zones are identified. Unprovisioned search is distinguished from zero usage.

Evidence `cd097066` · `b08d2409` · `bf277b9b` · `654d5519` · [dashboard components](../../../admin-ui/src/components/dashboard)

## Users/Teams, organization defaults, and effective rules

- **Before** — The baseline provided user and team administration.
- **Problem** — It was hard to find a user's policy source or navigate among team and organization settings. Multi-setting changes needed a way to show which updates applied.
- **Solution** — A team tree, user and team deep links, and targeted edit dialogs bring those actions together. The pages connect effective inherited policy, Cognito sync, reauthentication, rate limits, search quotas, and downgrades. Compare organization, team, and user values and review Apply results against Audit Log.

Evidence `b6af3ef0` · `0a45eadc` · `ba414db6` · [Users/Teams routes](../../../admin-ui/src/app/users)

## Model Management and App Policy

- **Before** — The baseline managed models and provided default client behaviors.
- **Problem** — It was difficult to see which app could use a model, which account or region handled it, and which price applied. Price changes, deactivation, and deletion have different effects.
- **Solution** — Editors expose the alias, provider ID, context length, account routing, and long-context prices. Review official price differences before applying them and confirm deactivation or deletion independently. `/apps` manages app defaults and model access.

Evidence `bdf088ed` · `99260bbe` · `a38f27e4` · [model routes](../../../admin-ui/src/app/models) · [app policy routes](../../../admin-ui/src/app/apps)

## Budget Management and search limits

- **Before** — The baseline exposed core team and individual limits and usage.
- **Problem** — Allocations, enforced caps, team overcommitment, and app cost could be confused. Monthly search counts and per-request limits needed units distinct from dollars.
- **Solution** — The console exposes team CAP and allocation, overcommitment, equal split, search, and bulk edit. App budgets and usage, effective monthly and per-request search limits, and downgrade rules and simulation are linked. Compare saved settings with actual inference-policy decisions.

Evidence `bee632dc` · `b0ab5680` · `eb2ad312` · `0b633289` · [budget routes](../../../admin-ui/src/app/budgets)

## API Keys, Agents, and Integration

- **Before** — The baseline provided human VK management and CLI instructions.
- **Problem** — Employee keys and automation credentials needed distinct workflows. Replaced keys could look expired, and it was difficult to attribute cost to an agent key.
- **Solution** — API Keys distinguishes state, expiry, replacement, and revocation. Agents handles feature availability, long-lived rotation, recovery, and per-key usage. Integration links approved clients and compatible external examples, with a separate CLI page. The previous service account route redirects.

Evidence `2e948f0e` · `ad189d43` · `9aa9dcb9` · `cd3746d9` · [Agents routes](../../../admin-ui/src/app/agents) · [integration routes](../../../admin-ui/src/app/integration)

## Monitoring, Body Logs, and Audit Log

- **Before** — Baseline Monitoring showed request metadata.
- **Problem** — Without correlating requests, sessions, tool calls, cache use, and cost, failures were hard to isolate. Body data and audit records needed distinct access controls.
- **Solution** — Request and session views add filtering, deep links, lazy traces, and cache and cost columns. Optional Body Logs require both infrastructure and runtime enablement. Audit Log exposes actions, targets, and outcomes, including the relevant audit trail for body access.

Evidence `5f87df45` · `fa363ab8` · `a2d64421` · `92f1ecc1` · [Monitoring routes](../../../admin-ui/src/app/monitoring) · [Audit Log routes](../../../admin-ui/src/app/audit)

## Analytics, BI Insight, and role-aware navigation

- **Before** — The baseline had usage analytics and a chat agent.
- **Problem** — Date, app, user, and model views were limited, and long searches added administrative load. Employees and team leads also needed workflows distinct from the administrator menu.
- **Solution** — Analytics adds user-by-model detail, date and app filtering, and exports over rollup-backed reads. BI Insight provides `/chat` where the feature is ready. Employees use role-appropriate routes such as `/my`. Verify locale, role, and feature flags when testing navigation.

Evidence `cde71574` · `12637277` · `c4fe5042` · `3e036db6` · [analytics routes](../../../admin-ui/src/app/analytics) · [BI Insight routes](../../../admin-ui/src/app/chat)
