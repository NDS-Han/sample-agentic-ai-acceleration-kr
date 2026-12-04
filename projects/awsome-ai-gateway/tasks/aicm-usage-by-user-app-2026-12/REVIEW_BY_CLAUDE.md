VERDICT: REQUEST CHANGES (2 major semantic mismatches between `used_usd`/`limit_usd` and how budgets are actually enforced; proxy safety, pagination, scoping wiring, and the contract/OpenAPI files are sound)

Scope: `git diff a1a20480..0e7d1083` (rework of 7fced4ff + a1a20480), read against the enforcement code in gateway-proxy and the policy code in admin-api.

## Findings

### Blocker
None.

### Major

**M1. `used_usd` leaves out web-search cost, but budget enforcement counts it**
- Where: `admin-api/src/app/services/usage_by_user_app.py:59` (`COALESCE(sum(x.c), 0) AS used`).
- The problem: in the rollups, `x.c` is `total_cost_usd`, which is `SUM(cost_usd)` (model cost only; see `cost-recorder-worker/src/worker/daily_aggregator.py:155-166`). Web-search cost is stored separately in `x.wc`. Enforcement counts model cost plus web-search cost ("청구 총액 = 모델 + 웹 검색(DECISION 2)", `gateway-proxy/src/app/services/budget_service.py:1112-1116`; also `budget_usages` and `reconciliation.py:21`).
- Failure scenario: a user's claude-code limit is $10. They spend $8 on the model and $3 on web search. The gateway blocks them at $11 total. The API reports `used_usd="8.000000"`, `limit_usd="10.0000"`, so AICM shows them under budget while they are blocked.
- Suggested fix: use `COALESCE(sum(x.c), 0) + COALESCE(sum(x.wc), 0)`. The `billable_only` filter already keeps rows with `web_search_count > 0`. Add a unit/real-PG case with `web_search_cost_usd`. (`usage-by-app` reports `ws_cost_usd` separately, so it is fine there. This endpoint returns one number that is compared against a budget limit, so it must use the budget definition.) Note the definition in the contract semantics.

**M2. `limit_usd = null` ("no limit") is returned for users the gateway always blocks**
- Where: `usage_by_user_app.py:165-180` (`effective_limit`) and `:215-223`.
- The problem: enforcement is fail-closed.
  - A user with no team gets `no_team_assigned` (`gateway-proxy/.../budget_service.py:903-905`).
  - A team with no TEAM row, or a "D-only" row where `max_budget_usd IS NULL`, gets `team_budget_unset` (`budget_service.py:1364-1365` Redis path, `:2662-2665` DB path; the model comment at `admin-api/src/app/models/budget.py:54-56` says the same).
  - The new code treats a missing or NULL team total as "no team layer" and returns `null`, or returns D alone for a D-only row.
- Failure scenarios (one is already in the real-PG seed):
  - (a) The `ADMIN` user has no team, so the test asserts `limit_usd is None`, but the gateway denies every request from that user.
  - (b) A team has a D-only row (T=NULL, D=7). The API says limit 7, but the gateway blocks with `team_budget_unset`.
  - In both cases AICM reads the user as unlimited (or capped at D) when they are actually blocked.
- Suggested fix: when the user has no team, or the period's TEAM row is missing or has `max_budget_usd IS NULL`, return `"0"` (blocked). Alternatively, add an explicit field such as `blocked_reason: "no_team_assigned" | "team_budget_unset" | null`. Either way, state in the contract/OpenAPI text that `null` means "no cap configured on any layer and the team is unlimited". Keep `null` only for the unlimited-sentinel team with no other caps (U4 in the real-PG test is correct). Update the effective-limit parametrize table and the real-PG expectations.

### Minor

**m1. A team leader can see the current team budget of a team they don't lead**
- Where: `usage_by_user_app.py:58-62` with `:94-99` and `routers/budgets.py:509-511`.
- The problem: for a leader, usage rows are filtered by the team recorded at usage time (`a.team_id`). Limits are computed from the user's current team (`us.team_id`).
- Failure scenario: user Y spent in team A this month, then moved to team B. Leader of A still gets Y's row. That is acceptable, and the same as usage-by-app. But `limit_usd` is derived from team B's `T`/`D`, which leaks team B's budget to A's leader.
- Suggested fix: for leader scope, drop T/D (or the whole limit) when `us.team_id` is not in the leader's teams, or return `limit_usd=null` for such rows.

**m2. `limit_usd` is the configured cap, not always the point where requests are blocked**
- Where: `usage_by_user_app.py:165-180`.
- The problem: the policy column is ignored. A THROTTLE layer never blocks, and per-app SOFT_WARNING layers block at `limit * DEFAULT_SOFT_LIMIT_PCT/100` (`budget_service.py:2588-2594`).
- Suggested fix: document that `limit_usd` is the configured cap on the most restrictive layer, or skip THROTTLE layers.

**m3. Past periods are reported against the user's current team**
- Where: `resolve_limits`, `usage_by_user_app.py:196,215`.
- The problem: T/D for past periods come from the user's current team, not the team they were in during the period. This is documented in the module docstring but not in the API contract.
- Suggested fix: mention it in the contract semantics.

**m4. With `rollup_only`, older or not-yet-aggregated days silently report `$0`**
- Where: `usage_rollup.py:233` and `source_ctes`.
- The problem: past days that lack a trusted grain-3 daily rollup (for example, before the rollup v2 backfill, or outside the worker lookback) have no fallback. Their usage counts as zero, and the only signal is `delayed_days`. Also, because `r_first` becomes `r_start`, days before the first-ever usage now show up as "delayed" (hybrid mode suppresses them).
- This is an acceptable trade-off for proxy safety, but AICM must be told.
- Suggested fix: add a line to the contract semantics: "if `delayed_days` is non-empty, `used_usd` is incomplete".

**m5. The app-group cap has no history**
- Where: `usage_by_user_app.py:200-207`.
- The problem: the code uses `created_at <= period_end` but the current `max_budget_usd`. A cap created in September and lowered in November shows the November value for October. A cap deleted in November disappears from October. This is documented as a best-effort estimate.
- Suggested fix: acceptable for now. Consider using `updated_at` to at least mark such rows as uncertain.

### Nit
- **n1.** `fmt_used` returns `"0"` when there are no usage rows, but `"0.000000"` when billable rows sum to 0 (`usage_by_user_app.py:231-235`). Consider normalising zero to `"0"`, or always using 6 decimals, so clients see one form.
- **n2.** `pick_configs` uses `created_at or datetime.min` (`usage_by_user_app.py:158`). This mixes a naive `datetime.min` with aware timestamps. `created_at` is NOT NULL in the DB, so it is unreachable today, but if it ever ran it would raise `TypeError` on an `effective_from` tie. Use `datetime.min.replace(tzinfo=UTC)`.
- **n3.** Budget writes use `effective_from=date.today()` (server/UTC date), while `period_end` and `today` use the reporting timezone (KST). A change made between 00:00 and 09:00 KST on the 1st gets the previous month's date and counts as the previous month's limit. This is pre-existing and only an edge case.
- **n4.** The `live_buckets` column of the meta query is unused here. Harmless.

## Verified
- **Proxy safety.**
  - With `rollup_only=True`, the generated page SQL and meta SQL contain no `usage_logs`, for both admin and leader scopes. I checked this by rendering `page_sql`/`_META_SQL_TMPL` myself, and the unit and real-PG tests assert it.
  - `fetch_page` refuses a hybrid scope.
  - The handler uses `get_analytics_session` (separate pool, `ANALYTICS_STATEMENT_TIMEOUT_MS`). The test overrides the primary session to fail if it is ever touched.
  - The handler is wrapped in `read_cache.cached`. The key includes period, limit, offset and `cache_part()`, where `cache_part()` covers sorted teams and `|ro=1`. TTL comes from `ttl_for` (30s while the period is current).
- **No regression to existing hybrid readers.** `rollup_only` defaults to False. `_class_ctes` and `source_ctes` produce the same SQL as before when it is False. `cache_part()` is unchanged for existing callers (`|ro=1` is added only when True). There are no other callers of the flag.
- **`usage-by-app` is unchanged.** The handler and schema are untouched, and a unit test pins the field set.
- **Auth.** The endpoint uses the same `require_admin_or_team_leader` and `_leader_allowed_team_ids` as `usage-by-app`. An empty team set returns 403. The team filter is applied to both the usage branch and the candidate users. Admin (`t=*`) and leader (team ids) cache keys cannot collide.
- **App-policy allow logic matches `effective_policy_service.get_for_user`.** The order is user, then team, then org (via dept), then allow-all. A user with no team, or a team with no dept, falls through to allow-all.
- **Limit layers vs gateway `_check_budget_db` and the Redis path.**
  - The per-app layer is `min(app, group)`, with the group applying only to claude-code/cowork.
  - The personal layer is `A_u ?? D`.
  - The team layer is T, with the unlimited sentinel excluded.
  - All of these match, except the fail-closed cases in M2 and the policy nuance in m2.
- **The v1 `grp_cap` bug is gone.** v2 builds `groups` unconditionally, returns early for empty pages, and has a regression test for that.
- **Contract/OpenAPI.**
  - Rows #1–#26 are unchanged and #27 is appended. `MIRROR_SPECS` puts the new route last, and the contract test asserts 27 rows and 26 unique pairs.
  - I ran the export logic from `scripts/export_aicm_openapi.py` into a scratch file. Its output is byte-identical to the committed `docs/NDS/aicm/aicm-v1-openapi.json`.
- **Pagination.** One SQL statement produces total, page and order (`ORDER BY user_id, client`). An offset past the end returns the total with empty items. An empty org returns total 0. The bounds are 1–5000 for limit and offset ≥ 0, otherwise 422.
- **Tests and lint.**
  - `ruff check` on all changed source and test files: all passed.
  - Targeted run (unit + real-PG against `127.0.0.1:55432` + mirror contract + flag-off tests): 53 passed.
  - Full suite `pytest tests -q`: 1564 passed, 232 skipped, 0 failed.
- **Test quality.** Coverage is good: zero-usage user, future-dated budget, past period, inactive user with usage, raw-only usage ignored, leader scope, pagination walk, and empty org, the last ones on real PG. Gaps, which line up with M1/M2/m1:
  - no web-search cost case;
  - a test that pins the wrong expectation for a user with no team (`ADMIN` → `null`);
  - no leader case for a user who moved teams.

---

## Author response (implementer, after review)

Both major findings were checked against the gateway code and fixed.

- **M1 fixed.** `used_usd` is now model cost plus web-search cost (`sum(c) + sum(wc)`), the same total as the gateway's budget counter (gateway-proxy `budget_service.py:1113`, DECISION 2). Tests: unit SQL assertion; real-PG seed now has web-search cost.
- **M2 fixed.** `limit_usd` is `"0.0000"` when the gateway blocks the user outright: no team (`no_team_assigned`), or no team budget row or `T` is NULL (`team_budget_unset`). The real-PG test now asserts `"0.0000"` for a user with no team, and a parametrized unit test covers all three cases. The schema docstring, OpenAPI file and contract #27 text explain `"0.0000"` versus null.
- **Nit fixed.** Zero usage is always `"0"`.
- **Nit fixed.** The tie-break fallback is a timezone-aware epoch.
- **Minor, not changed:** a team leader seeing a moved user's new-team limit; using the current team for past periods; app-group cap with no history; throttle and soft-warning caps. These are best-effort limits of the data model (there is no team-membership history and no app-group history). They are disclosed in the email draft as open questions.
- **Minor, documented:** with rollups only, delayed days count as $0. `delayed_days` is exposed and the email asks AICM to treat a non-empty list as incomplete data.
- **Nit, not changed:** budget writes use a UTC `date.today()` while periods use the reporting timezone. This is existing write-side behavior and out of scope.
