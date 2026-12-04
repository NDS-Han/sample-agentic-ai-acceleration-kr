VERDICT: APPROVE WITH NITS

Scope: `git diff 0e7d1083..075cd1f8` (1be2dfed, 075cd1f8). No HIGH or MED findings.

## Findings

LOW-1 admin-api/src/app/services/usage_by_user_app.py:223-227 (past periods): a fail-closed 0 conflicts with real usage.
For a past period, `team_row is None` returns "0.0000" when the user's *current* team has no TEAM config with effective_from <= period end. Example: a user moved from team A to team B, or team A's budget row was first written with effective_from 2026-12-01. The November report then shows `used_usd` "12.340000" next to `limit_usd` "0.0000", which reads as "blocked" even though the user was not blocked. This matches the documented approximation (current team), so it is not a bug. Suggested fix (optional): when `not current` and used > 0, return null instead of 0. Or note in the docs/contract that "0.0000" for a past period can be an artifact of the current team.

LOW-2 usage_by_user_app.py:221-236 (team-leader scoping): a leader can see another team's limit.
A usage-only row is visible to leader A because the usage team_id is A, but the user is now in team B. Its `limit_usd` is computed from team B's T/D, so leader A sees one number derived from team B's budget. No other B data is exposed. This is acceptable. Suggested fix only if it matters: return null for rows where the user's current team_id is not in the scope teams.

LOW-3 usage_by_user_app.py:243-247 (fmt_used): a positive amount can display as "0.000000".
If an amount is > 0 but below 0.0000005, it passes `used > 0` (SQL line 94) and is then quantized to "0.000000", not "0". This cannot happen while cost and web_search_cost columns keep 6-decimal scale (sums stay at scale 6). It is defensive only: compare the quantized value to 0. Negative values (refund or correction rows, if they ever exist) would show as "-x.xxxxxx". With `used > 0`, a net-negative usage-only row is dropped, and a negative net on an allowed-app row is shown as negative. That is fine but undocumented.

LOW-4 admin-api/src/app/routers/budgets.py:518 (cache key): the key was not bumped.
The cache key is still `budgets:usage-by-user-app:v1:` although the response meaning changed (web-search cost included, 0 limits, $0 rows dropped). The impact is minimal because the TTL is at most 300s (ANALYTICS_CACHE_TTL_PAST_SEC), and on this machine the feature commit exists only on the nds/dev and v2 branches, not on main. Bumping the key to v2 is optional.

## Verified
- used = COALESCE(sum(c),0) + COALESCE(sum(wc),0). Rollup `wc` = `web_search_cost_usd`, NULL when untracked, so NULL is handled per side. This matches gateway budget_service.py:1116 (`cost + coalesce(web_search_cost_usd,0)`). The billable filter keeps rows with web_search_count > 0 (usage_rollup.py:203).
- Row set: `cand` (active, non-service-account users x allowed AICM apps, user>team>org>unrestricted) UNION usage rows with `used > 0`. A non-allowed app with $0 gets no row (the realpg test covers U4 codex $0). An allowed app with $0 shows "0".
- fmt_used: None, 0 and 0.000000 give "0"; otherwise quantize to 6 decimals. fmt_limit: 4 decimals, None gives null.
- Fail-closed 0: no team (no_team_assigned), no TEAM row, and T NULL with D set all give 0. This matches gateway check_budget (team_budget_unset is raised before user evaluation, budget_service.py:1301-1365; a D-only row leaves the key absent, :2849). In the current period, a deleted (inactive-only) TEAM row is dropped by pick_configs and gives 0, which matches enforcement.
- The 'unlimited' sentinel team total is not used as a cap; D or A still apply. D=0 gives "0.0000" through min(). Per-app and group caps apply only to AICM clients; codex gets only personal and team caps.
- The pick_configs tie-break now uses an aware `_EPOCH`, which fixes a naive-vs-aware comparison TypeError when created_at is None.
- Leader scope: `cand` is filtered by the user's current team_id. Usage is filtered by usage team_id through the rollup scope. The cache key includes the scope.
- Rollups only: `fetch_page` raises if `rollup_only` is not set, and the SQL has no usage_logs.
- Tests: unit tests in tests/unit/test_usage_by_user_app.py, 34 passed. Real-Postgres tests in tests/regression/test_usage_by_user_app_realpg.py (local 127.0.0.1:55432), 6 passed. I did not run the full suite.
