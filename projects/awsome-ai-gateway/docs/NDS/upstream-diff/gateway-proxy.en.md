# Gateway Proxy request handling, Redis, and budget enforcement

[한국어](gateway-proxy.md) · **English** · [Comparison index](README.en.md)

Operators can trace 429 and 503 responses to their decision points. Developers can follow those decisions into middleware, Lua, and regression tests. [Cost ledgers and recovery](workers-aux.en.md) covers accounting after admission.

## Authentication database isolation and local VK caching

- **Before** — The proxy read VK mappings from Redis and queried storage on a miss or failure.
- **Problem** — A brief Redis outage or concurrent client starts could send authentication traffic into the main DB pool. A misleading 401 induced client sign-ins and key reissuance.
- **Solution** — Bounded authentication and policy lookups use a separate hot-path pool and deadline. The local VK cache uses TTLs and an invalidation channel. Only supported degraded paths can use bounded stale entries. Backend unavailability returns 503, distinct from credential rejection. Inspect Redis errors, authentication fallback, and DB saturation together.

Evidence `103962ab` · `b73d917a` · [auth service](../../../gateway-proxy/src/app/services/auth_service.py) · [isolation tests](../../../gateway-proxy/tests/unit/test_hot_path_isolation.py)

## Redis round trips and the shared circuit breaker

- **Before** — Authentication, model selection, RPM limits, budgets, downgrade rules, and cost events made their own Redis calls.
- **Problem** — Sequential round trips added up, and a slow Redis connection could repeat timeouts across layers. Treating a business error as a connectivity failure could degrade unrelated requests.
- **Solution** — Rate-limit configuration reads are pipelined and locally cached, and registered Lua scripts reuse EVALSHA. When a Redis infrastructure failure opens the shared breaker, callers promptly take their own degraded paths. The former RL-specific breaker settings are no-ops. Fallback RPM is configurable by user, team, and global scope. The implementation commit records approximately 35 to 27 sequential trips on a representative path. Measure live values for the actual traffic and cache state.

Evidence `623547cc` · `045e84fd` · `bd914f76` · [hot-path guard](../../../gateway-proxy/src/app/services/hot_path.py) · [Redis tests](../../../gateway-proxy/tests/unit/test_p1_hotpath_redis.py)

## Model catalog caching and instance warmup

- **Before** — Model and price resolution occurred on demand, and pool connections opened as traffic arrived.
- **Problem** — Users arriving after a rollout paid connection and catalog initialization costs. Fetching prices separately for each active model made warmup cost grow with catalog size.
- **Solution** — The Admin API publishes catalog invalidations and the proxy refreshes its process cache. Startup warms DB and Redis connections, model and budget caches, and a bounded set of recent VKs. A single PostgreSQL LATERAL query selects current effective prices for active models and preserves the validity-window rule. A local verification reduced queries from 129 to one for 128 active aliases.

Evidence `96e0177a` · `c12bb0eb` · `55429d2b` · [warmup](../../../gateway-proxy/src/app/services/startup_warmup.py) · [model cache](../../../gateway-proxy/src/app/services/model_cache.py)

## Policy and cross-account model routing

- **Before** — The baseline had model aliases, client types, Bedrock, and OpenAI-compatible routes.
- **Problem** — One client profile could not readily separate accounts or regions by model. Mixing the selected alias with the provider ID made authorization and failures hard to trace.
- **Solution** — App defaults and organization, team, and user access rules are resolved before dispatch. The model alias stays separate from the provider ID. Role selection uses model ARN, then app or client ARN, then workload IAM. Normal and compatible passthrough paths use corresponding account and region resolution. Check model access and the selected account's subscription and IAM together.

Evidence `53b0964e` · `17cb9f80` · `8d645e41` · [routing](../../../gateway-proxy/src/app/services/router_service.py) · [routing profiles](../../../gateway-proxy/src/app/services/routing_profile_loader.py)

## Budget reservation, app groups, and automatic downgrade

- **Before** — Budget controls checked user and team limits and recorded usage.
- **Problem** — Concurrent requests could consume the same remaining headroom. Separate Claude Code and Cowork policies also needed defined precedence between user app caps and integration overrides.
- **Solution** — Admission reserves estimated cost, and settlement uses metered cost. Rejects after partial reservation refund the scopes already reserved. Claude Code and Cowork each use the lower of the same-name group cap and the user app limit. Zero blocks access. Removing the group cap leaves the user app rule in effect. Enabled team downgrade rules consider usage thresholds, allowed model candidates, and their prices.

Evidence `682a40a9` · `8ad2016f` · `31ad882e` · [budget service](../../../gateway-proxy/src/app/services/budget_service.py) · [downgrade loader](../../../gateway-proxy/src/app/services/downgrade_loader.py)

## Redis Cluster invalidation and policy generations

- **Before** — The Admin API deleted cached policy after DB writes and the proxy reloaded on misses.
- **Problem** — A slow reader could republish a stale rule or missing-policy marker after deletion. A second update before retry could erase the evidence of absence and admit a reservation without the app cap.
- **Solution** — After a successful write, the Admin API advances the owner's policy generation and invalidates cached policy. Lua checks the generation in the same hash slot and on conflict allows a bounded DB reload and retry. Team-policy absence observed in the current generation preserves `team_budget_unset` 429. If proof is still missing after retry, committed reservations are refunded once and the request gets 503. Roll out generation-aware readers before writers.

Evidence `60c50d53` · `927174f1` · `a9ba24dc` · [generation regression tests](../../../gateway-proxy/tests/regression/test_budget_generation_coherence.py)

## Distinguishing backend failure from policy denial

- **Before** — The Redis limiter and budget cache evaluated traffic while their dependencies were healthy.
- **Problem** — A Redis failure could look like a real quota violation, and stale state could admit requests without a defensible budget decision.
- **Solution** — Deadlines and bounded last-known state constrain degraded behavior. The proxy returns 503 when it cannot obtain protected budget state. Actual cap exhaustion, known missing team policies, and RPM denial retain their specific 429 contracts. Operators use `error.type` and request ID to distinguish policy scope, backend health, and provider failures.

Evidence `103962ab` · `f17d6667` · [budget degraded behavior](../../../gateway-proxy/src/app/services/budget_degraded.py) · [rate-limit enforcement](../../../gateway-proxy/src/app/services/rate_limit_enforcement.py)

## Web-search tools and quotas

- **Before** — The baseline contained search-related fields and request data.
- **Problem** — Independent decisions for enablement, tool messages, search calls, and charges made search results and cost hard to predict.
- **Solution** — AgentCore search calls and results participate in the model tool loop, including mixed client-tool calls. It evaluates organization and team shared usage, user overrides, and a per-request maximum. Reaching the count limit soft-blocks web search. Token and search-call metering stay separate. Check provisioning, count quotas, and monetary caps independently.

Evidence `13912dbe` · `779eee20` · `d8bddad4` · [search loop](../../../gateway-proxy/src/app/services/web_search_loop.py) · [quota service](../../../gateway-proxy/src/app/services/web_search_quota.py)

## Provider streaming, isolation, and body logs

- **Before** — Baseline streaming and compatibility routes handled inference and logged usage.
- **Problem** — Executor saturation could block probes or fast requests. A mid-stream failure was hard to explain with one status code, and metadata alone limited tool and session troubleshooting.
- **Solution** — Bedrock executor inflight is measured and can feed optional EKS HPA scaling. Streaming usage and interruption state are recorded, with retries restricted where the provider may have processed the request. Opt-in body logging writes through Firehose to S3 and correlates request and session IDs. Body access enforces administrator, feature, and audit checks.

Evidence `11934592` · `fc96366c` · `b531f47e` · `19813278` · [streaming](../../../gateway-proxy/src/app/services/streaming.py) · [observability guide](../op-guide/monitoring/observability.md)

## Provider availability fallback and budget downgrades

- **Before** — The gateway selected a model for provider invocation and independently evaluated usage and policy.
- **Problem** — Conflating provider throttling with a gateway admission 429, or resending a request after a stream started, could bypass policy or introduce duplicate charges.
- **Solution** — Availability fallback for Anthropic-compatible `/v1/messages` uses approved candidates within the same provider and checks scope and rate limits for each. Provider throttling and selected availability errors can advance the chain. Gateway admission denials and failures after a stream begins retain their error path. Distinguish a team-budget downgrade from a provider-availability fallback in request logs.

Evidence `11934592` · `b38ea96d` · `61944939` · [fallback implementation](../../../gateway-proxy/src/app/services/fallback_loop.py)
