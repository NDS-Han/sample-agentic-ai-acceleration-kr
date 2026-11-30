# Cost ledger, aggregation, alerts, and auxiliary services

[한국어](workers-aux.md) · **English** · [Comparison index](README.en.md)

A request crosses provider metering, pricing, proxy settlement, worker persistence, and administrative reporting. Each change identifies the responsible component and the evidence to inspect after a failure.

## Billability on cancellation and stream interruption

- **Before** — Baseline usage events and the cost worker recorded provider responses, while screens applied their own filters.
- **Problem** — Success-only views omitted charges from cancellations, timeouts, and mid-stream errors after provider processing and did not match budget spend.
- **Solution** — Billable rows include tokens, charges, or search activity regardless of status. Zero-usage failures such as pre-provider denials fall outside the cost total. Stream termination and cancellation record available usage and mark estimates where needed. Error rate monitoring also counts zero-usage failures.

Evidence `654d5519` · [billable filters](../../../admin-api/src/app/core/usage_filters.py) · [cost exactness tests](../../../gateway-proxy/tests/unit/test_wave3_cost_exactness.py)

## Effective-time prices, long-context tiers, and search charges

- **Before** — The baseline had model token prices and search-related usage data.
- **Problem** — Charges may vary by input size, cache tokens, and effective date for the same model. Applying the current search price retroactively or omitting search from budgets changes accounting totals.
- **Solution** — Long-context pricing applies input, output, and cache rates and records the chosen tier for audit. Search calls use the recording-time price and persist separately as `usage_logs.web_search_cost_usd`. Total charged and budget settlement include both model and search costs. Historical search-cost and budget corrections use separate backfill paths.

Evidence `2e21d7d0` · `4b23530a` · `2ee9ad74` · `654d5519` · `8e320ea7` · [search history backfill](../../../cost-recorder-worker/src/worker/backfill_ws_history.py)

## Request lifecycle and durable delivery

- **Before** — The proxy sent final events to a Redis Stream for worker consumption.
- **Problem** — Pod termination, an XADD failure, or worker restart could lose or replay a completion. This could miss settlement or apply the charge twice.
- **Solution** — Admission starts are paired with finalization or non-billable close. Redis write failures have a DB pending-event path. Shutdown drains running tasks before processing the spool. Workers tolerate replay using request IDs and event state. Inspect the buffer, consumer pending entries, and dead letters during recovery.

Evidence `24e7390d` · `31ad882e` · [cost ledger](../../../gateway-proxy/src/app/services/cost_ledger.py) · [worker flusher](../../../cost-recorder-worker/src/worker/batch_flusher.py) · [lifecycle tests](../../../cost-recorder-worker/tests/regression/test_wave3b_lifecycle_realpg.py)

## Recovery when no completion arrives

- **Before** — The normal path received final provider usage and cost when a request ended.
- **Problem** — If the gateway process disappeared during inference, final usage could be unavailable and leave an open reservation or accounting record.
- **Solution** — The sweeper evaluates start age, the gateway heartbeat, and stream lag. An eligible orphan gets an estimated row based on admission input and cost, with zero output. The worker handles a later authoritative completion against the estimate. Operators inspect estimated rows, sweep failures, and stream lag together.

Evidence `24e7390d` · [request sweeper](../../../cost-recorder-worker/src/worker/sweeper.py) · [unit coverage](../../../cost-recorder-worker/tests/unit/test_wave3b_lifecycle.py)

## Rollup-backed reads and worker batch writes

- **Before** — Administrative screens performed broad usage-log aggregation, and workers repeatedly inserted usage rows.
- **Problem** — As usage grew, long Analytics queries and CSV exports held DB resources. Missing or rebuilding rollups could delay or omit totals.
- **Solution** — V2 adds daily, monthly, and hourly rollups, a coverage registry, and dirty markers. Reads combine rollups for covered periods with raw data for unfinished or uncovered periods and use a separate analytics pool. The worker uses bulk INSERT to reduce usage-row DB round trips. Inspect coverage and the affected date range when totals lag.

Evidence `4862d279` · `12637277` · `b80dcf06` · [usage reads](../../../admin-api/src/app/services/usage_reads.py) · [PostgreSQL tests](../../../admin-api/tests/regression/test_usage_rollup_realpg.py)

## Internal reconciliation and ledger corrections

- **Before** — Usage logs, rollups, DB budget ledgers, and Redis balances were maintained in different stores.
- **Problem** — Timing and rounding differences could alert alongside genuine losses. Comparing the current day as a finished daily rollup treated normal lag as a discrepancy.
- **Solution** — Completed hours are checked against hourly rollups. The active hour is excluded and missing rollups receive a grace period. DB-to-Redis checks use a configurable tolerance. The correction CLI defaults to dry run and controls the date range, audit record, and repeat application. Metrics expose mismatches and the last successful run. Provider invoice reconciliation using AWS CUR and CloudWatch is covered by the separate R7 design.

Evidence `3f04ccea` · `8e320ea7` · [reconciliation](../../../cost-recorder-worker/src/worker/reconciliation.py) · [R7 design (KO)](../reference/cost-reconciliation-r7.md) · [English R7](../reference/cost-reconciliation-r7.en.md)

## Alerts, observability, and cost signals

- **Before** — Existing workers and deployment-specific monitoring reported some budget, key, and infrastructure events.
- **Problem** — Failed reconciliation or a stalled worker could go unnoticed. Environment-specific notification paths could miss alerts or deliver duplicates.
- **Solution** — CloudWatch/SNS, EKS Prometheus/Alertmanager, and business cost notifications have independent wiring. Business Slack alerts are opt-in, deduplicated, and rate-limited. Receivers come from an EKS Secret, an ECS application secret, or a Compose environment variable. Inspect worker lag, pending events, last rollup and reconciliation success, and actual channel delivery.

Evidence `66468616` · `c5d844bd` · `1b79888b` · `0d2ecad7` · [notification worker](../../../notification-worker) · [observability (KO)](../op-guide/monitoring/observability.md) · [observability (EN)](../op-guide/monitoring/observability.en.md)

## BI Insight, price sources, and load verification

- **Before** — The baseline had a chat agent for analytics and existing price management.
- **Problem** — Manual AgentCore Runtime and reader setup varied by environment. External price validation and concurrent login or SSE scenarios also needed a way to be tested outside ordinary traffic.
- **Solution** — BI Insight Runtime and DB reader join deployment and teardown. Optional LiteLLM Lambda is an approved price-source path alongside AWS Price List or manual prices. Mock and load-test tools exercise concurrent login, Redis and DB saturation, SSE, and executor HPA separately from real-provider load.

Evidence `3e036db6` · `c7f373e7` · `ed92fa90` · [price Lambda](../../../litellm-pricing-lambda) · [load test (KO)](../op-guide/loadtest.md) · [load test (EN)](../op-guide/loadtest.en.md)

## Notification recovery and scheduled jobs

- **Before** — Baseline workers consumed Redis events for delivery, and scheduled jobs processed reporting periods.
- **Problem** — Temporary receiver failures, repeatedly failing messages, and restarts could drop or duplicate notifications. Reporting jobs also needed consistent timezone boundaries.
- **Solution** — Retryable 408 and 429 responses are distinguished from permanent failures. Delivery replay and deduplication are hardened, and repeated bad inputs are isolated so others can proceed. Scheduled jobs account for locking, reporting timezone, and prior-period repair windows. Inspect pending entries, delivery history, and actual receipt together.

Evidence `89e4559e` · `471f7273` · `5fcb1948` · [notification implementation](../../../notification-worker/src/worker) · [scheduler implementation](../../../admin-api/src/app/scheduler)
