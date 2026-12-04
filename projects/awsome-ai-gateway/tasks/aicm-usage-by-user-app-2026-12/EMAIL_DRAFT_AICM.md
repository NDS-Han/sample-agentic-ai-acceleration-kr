To: Venkat, Mian
Subject: New endpoint: per-user, per-app usage and limits (usage-by-user-app)

Hi Venkat, Mian,

The per-user, per-app usage endpoint you asked for is ready for review. It is not deployed to production yet; we'll confirm once it is live.

Endpoint
  GET /aicm/v1/admin/budgets/usage-by-user-app?period=YYYY-MM&limit=1000&offset=0
  Auth and scope: the same service token and `budgets:read` scope as usage-by-app (contract #27).

Response
  {
    "period": "2026-12",
    "generated_at": "<ISO-8601 UTC>",
    "data_as_of": "<ISO-8601 UTC, latest rollup used, or null>",
    "delayed_days": [],
    "total": 1, "limit": 1000, "offset": 0,
    "items": [
      {"user_id": "...", "email": "...", "is_active": true,
       "client": "claude-code", "used_usd": "0", "limit_usd": "50.0000"}
    ]
  }

Which rows are returned
  - Every active user, for each app they are allowed to use under app policy
    (claude-code, cowork). Users with no usage are included, with used_usd = "0".
  - Plus any user x app with usage greater than zero in the period, even if the user is now
    inactive or the app is not allowed (for example codex). Apps a user is not allowed to use
    never appear as zero rows.

Fields
  - Amounts are decimal strings. used_usd is model cost plus web-search cost (the same total
    the gateway counts against budgets): "0" when there is no usage, otherwise 6 decimals.
    limit_usd: 4 decimals, or null when no cap applies.
  - limit_usd is the effective cap the gateway enforces for that user and app: the lowest of
    the per-app budget, the app-group budget, the personal monthly budget (or the team
    default cap if no personal budget is set), and the team budget. An "unlimited" team
    budget does not count as a cap.
  - limit_usd "0.0000" means the gateway blocks the user outright: the user has no team, or
    their team has no budget set. null means no cap applies.
  - limit_usd is the configured cap. If a budget's policy is soft-warning or throttle, the
    gateway may not block exactly at that amount.
  - For past months, limit_usd is an approximation. Budget settings are matched to that
    month, but the team part uses the user's current team, and the app-group budget uses its
    current value (we keep no history for it; it is applied only if it existed by month end).

Pagination
  Rows are sorted by (user_id, client). Use limit (1-5000, default 1000) and offset, and
  page until offset >= total.

Freshness
  Usage is read only from the gateway's hourly, daily and monthly rollups, never from raw
  request logs, so recent hours that are not aggregated yet (including the hour in progress)
  are not included. data_as_of tells you how fresh the data is. delayed_days lists any past day whose
  rollup was not ready yet (normally empty); usage on those days is missing from used_usd
  until the rollup completes, so please treat a non-empty delayed_days as incomplete data.
  Responses are cached for 30 seconds for the current month and 5 minutes for past months.

Existing endpoint
  GET /aicm/v1/admin/budgets/usage-by-app is unchanged (same response shape).

The OpenAPI spec (aicm-v1-openapi.json) and the client contract (aicm-client-contract.json)
are updated. Please let us know if anything should change before we deploy.

Best regards,
