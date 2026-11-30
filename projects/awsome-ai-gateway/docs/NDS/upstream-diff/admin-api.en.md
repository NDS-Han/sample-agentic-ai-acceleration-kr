# Admin API, AICM, and data contracts

[한국어](admin-api.md) · **English** · [Comparison index](README.en.md)

Operators can check effective policy and audit results. Developers can locate route, cache, and schema contracts. Integration state and scope are documented separately. [AICM integration](../aicm/README.en.md)

## App, organization, team, and user policy

- **Before** — The Admin API managed users, teams, models, and basic budgets.
- **Problem** — App-specific model defaults and access were scattered. The UI and proxy needed matching semantics for explicit limits, inherited values, and empty lists.
- **Solution** — The API adds app, team, and organization access settings and effective-policy reads. User and team detail exposes inheritance and available settings. Writes are limited to the permitted actor and role. Verify both persisted values and actual runtime evaluation.

Evidence `53b0964e` · `ba414db6` · `92670d53` · [apps router](../../../admin-api/src/app/routers/apps.py) · [effective-policy tests](../../../admin-api/tests/unit/test_effective_policy.py)

## Model registration, price approval, and account profiles

- **Before** — The baseline included a model catalog and basic pricing.
- **Problem** — Changing the alias, provider ID, routing account, and long-context pricing as one setting made both routing and billing vulnerable to drift. Operators also needed to review external prices before applying them.
- **Solution** — The API adds context and pricing tiers, per-model AWS routing, and app profiles. Official-price previews expose source and differences before applying. Deactivation and deletion are separate actions. Tests cover effective dates, precision, and catalog invalidation after changes.

Evidence `b38045c3` · `ac836b9d` · `1c511714` · [models router](../../../admin-api/src/app/routers/models.py) · [pricing tests](../../../admin-api/tests/unit/test_pricing_sync_service.py)

## Administrative transactions and read-path load

- **Before** — Admin mutations spanned DB and Redis caches, while cost, policy, and rate-limit screens used several read paths.
- **Problem** — Publishing cache changes before commit could change runtime behavior despite a failed write. Broad reads and buffered exports could occupy the administrative DB for long periods.
- **Solution** — Write paths enforce audit, permissions, and concurrency and invalidate policy, authentication, and model caches after commit. Read paths use rollups, reusable policy plans, and batched queries, with streaming exports and analytics pool isolation. Budget policy generations are a cross-service writer and reader contract.

Evidence `eed423d6` · `12637277` · `a42cb776` · `f2de565e` · [cache invalidation](../../../admin-api/src/app/core/cache_invalidation.py) · [analytics implementation](../../../admin-api/src/app/services/analytics_service.py)

## AICM mirror and scoped service tokens

- **Before** — The baseline had administrative APIs and service tokens. Intermediate AICM revisions also had `itg-` credentials and legacy routes.
- **Problem** — Integration tokens shared with ordinary administrator routes made permissions hard to reason about. Keeping legacy and mirror routes concurrently made the client contract ambiguous.
- **Solution** — `/aicm/v1/admin/*` allowlists 26 contract operations across 25 unique method/path pairs. Budget summary shares a route for USER and TEAM queries. A human administrator issues the first scoped `svc-` through `POST /admin/service-tokens`. Scope, CIDR, request limits, and expiry apply. Human JWTs and ordinary `svc-` credentials have separate access boundaries, and rotation preserves the granted scope.

Evidence `e70d8bed` · `df3731a5` · `feb38cc9` · [mirror source](../../../admin-api/src/app/routers/aicm_admin.py) · [contract tests](../../../admin-api/tests/unit/test_aicm_admin_mirror_contract.py)

## AICM budgets, protected targets, and field ownership

- **Before** — Human administrators and team leads managed budgets, user policies, and synchronization.
- **Problem** — An external integration could modify administrator, system, or service accounts, write an app cap for a teamless user, or overwrite fields maintained by a human.
- **Solution** — Protected targets reject integration writes. App-group budget writes for teamless users return `403 user_not_in_team`. The mirror includes team allowed-model reads and team budget writes. Batch spend writes accept USER and TEAM. Integration field ownership is recorded; an optional lock may reject human edits as conflicts. Releasing ownership is audited.

Evidence `79835797` · `c9a63ffa` · `6a13f260` · [budget mutations](../../../admin-api/src/app/services/budget_service.py) · [field ownership](../../../admin-api/src/app/routers/managed_fields.py)

## Audit, body-log access, and identifiers

- **Before** — Operators used baseline administrative data and metadata to investigate changes and model requests.
- **Problem** — Different identifiers made it hard to correlate a mutation, request, session, and key. Because raw logs may contain request content, those routes need a separate access boundary.
- **Solution** — Audit lookup, reconciliation, and optional body-log retrieval provide correlation. Request IDs support traceability across the proxy and administrative boundary. Session IDs and key prefixes connect requests, conversations, and key usage. Restricted surfaces enforce human authorization and auditing.

Evidence `5f87df45` · `4da8906f` · `ad189d43` · [audit API](../../../admin-api/src/app/routers/audit_reconcile.py) · [body logs API](../../../admin-api/src/app/routers/body_logs.py)

## Database migrations and compatibility

- **Before** — The baseline held 28 Python files in `db/versions` and core user, team, key, budget, and usage schemas.
- **Problem** — Policy hierarchy, versioned prices, long-lived keys, cost lifecycle, and reconciliation needed persistence. Fresh-install schema could diverge from the Alembic upgrade path.
- **Solution** — The endpoint holds 73 Python files, a net increase of 45, with `0071` at the head. `0024–0057` expands indexes, model prices, app access, service accounts, and request identifiers. `0058–0063` covers search, rollups, and cost accuracy and durability. `0064–0065` records earlier integration schemas. `0069–0071` adds cost alerts, app groups, and ownership. Check deployed DB revision and earlier image read/write compatibility before rollback.

Evidence [Migration history](../../../db/versions) · [schema tests](../../../db/tests) · [upgrade guide (KO)](../op-guide/runbooks/update.md) · [upgrade guide (EN)](../op-guide/runbooks/update.en.md)
