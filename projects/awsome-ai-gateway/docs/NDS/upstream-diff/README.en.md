# NDS Gateway change history

[한국어](README.md) · **English** · [NDS documentation index](../README.en.md) · [Operations handover](../op-guide/README.en.md)

This comparison follows **Before → Problem → Solution** for changes between the fixed upstream baseline and `nds/dev`. Operators can start from symptoms and checks. Developers can follow each change to representative commits, implementation files, and regression tests.

## Comparison scope

| Item | Basis |
|---|---|
| Start | `e3a3975745716bc7413c125a50a6bac3fcd94c95` · 2026-07-14 00:02 KST · upstream PR #17 merge |
| End | `5b58a469efbc9a00acd3972f14d2ba567b3c1a9e` · 2026-11-30 09:25 KST · the local `nds/dev` and remote-tracking `origin/nds/dev` refs observed during writing |
| Coverage | All reachable history after the baseline, including NDS changes and subsequently merged upstream and team branches |
| Deployment status | The endpoint is a source revision. Verify deployed tags, enabled features, and live ADFS sign-in through the handover procedures |

Each component identifies capabilities present at the baseline. For changes revised over multiple iterations, the solution describes the final behavior and the problem may refer to an intermediate implementation. Measurements from commit notes or local tests are labeled with their context.

## Detailed changes

| Document | What operators can find | What developers can verify |
|---|---|---|
| [Identity and VK issuance burst guards](identity.en.md) | Reauthentication, 429s, key replacement, first login and team assignment, ADFS and emergency access | Five-second dedup and effective expiry, exchange limiting, Redis repair, Cognito groups, and AICM activation |
| [Gateway Proxy, Redis, and budgets](gateway-proxy.en.md) | Latency and rollout, 429/503 responses, actual model and account, budget and search limits | Local caches, Redis pipeline/EVALSHA, shared breaker, SQL warmup, reservation and refund, policy generations |
| [Cost ledger, aggregates, and alerts](workers-aux.en.md) | Screen and ledger differences, web-search costs, estimates, and alerts | Price tiers, lifecycle events, replay, sweeper, bulk INSERT, hybrid rollups, and reconciliation |
| [Admin API, AICM, and data contracts](admin-api.en.md) | Policy inheritance, price approval, service-token issuance, audit, and rollback | The 26-operation mirror, protected targets, field ownership, post-commit caches, and schema |
| [Admin console](admin-ui.en.md) | Dashboard, users, models, apps, budgets, keys, agents, monitoring, analytics, BI, audit, and integration | The policy, reporting time, and cost shown by each screen and its API origin |
| [Deployment and AWS infrastructure](deployment.en.md) | Install, adoption, upgrades, DNS/TLS, Aurora and Redis capacity, and receivers | `gateway.yaml` and target outputs, state ownership, VPC CIDR smoke checks, offline release verification |
| [Clients and employee rollout](clients.en.md) | Claude Code, Cowork, Codex, user configuration, rollout and recovery | API key helper, credential files and cache, packaging, and policy delivery |

### Start from an operational symptom

| Symptom | First check | Implementation evidence |
|---|---|---|
| Login or inference 401/429 spike as clients start | Separate IdP login from VK exchange, reuse, and replacement. Correlate source limits with proxy authentication | [Identity and VKs](identity.en.md) |
| Latency or 503s after rollout | Inspect startup and readiness timing, catalog SQL, Redis breaker, DB and executor saturation, and provider errors | [Proxy](gateway-proxy.en.md) · [Deployment](deployment.en.md) |
| Inference 429/503 just after a policy change | Check team and app caps, the applicable generation, and whether an uncertain policy caused a refund or an actual cap was reached | [Proxy budgets](gateway-proxy.en.md) · [Admin API](admin-api.en.md) |
| Budget, Dashboard, and Analytics totals differ | Align reporting window, app, and user. Compare model and search charges, estimated rows, coverage, and last reconciliation | [Cost ledger](workers-aux.en.md) · [Console](admin-ui.en.md) |
| ADFS assigns no team or role, or AICM access fails | Trace assertion through Cognito, JWT groups, and gateway provisioning. Check activation gate and token grant independently | [Identity](identity.en.md) · [AICM contract](../aicm/README.en.md) |

## Comparison statistics

| Scope | Commits | Files | Insertions | Deletions |
|---|---:|---:|---:|---:|
| Entire repository | 1,661 | 2,151 | 402,991 | 16,855 |
| `projects/awsome-ai-gateway` | 1,575 | 1,865 | 338,925 | 16,855 |

The full range includes 97 merge commits. The project-only commit count is path-limited and subject to Git merge simplification. File and line statistics compare the endpoint trees with `-M` rename detection. Binaries count as files. The previous report's endpoint `98e825a0` is 23 reachable commits behind this one.

| Path within the gateway project | Files | Insertions | Deletions |
|---|---:|---:|---:|
| `docs/` | 360 | 71,156 | 1,202 |
| `admin-ui/` | 324 | 49,693 | 7,478 |
| `gateway-proxy/` | 253 | 61,981 | 2,878 |
| `admin-api/` | 238 | 61,606 | 2,574 |
| `installer/` and `cowork-installer/` | 156 | 31,676 | 0 |
| `deployment/` | 153 | 16,815 | 1,325 |
| Cost and notification workers | 120 | 19,950 | 511 |
| `db/` | 75 | 8,266 | 162 |
| `tasks/` | 73 | 7,630 | 0 |
| `gateway-cli/`, `gateway-clients/`, and `policy-helper/` | 53 | 4,246 | 395 |
| `admin-chat-agent/`, `litellm-pricing-lambda/`, `loadtest/`, and `mock/` | 39 | 2,911 | 182 |
| Project root files, `guides/`, `config/`, and `scripts/` | 21 | 2,995 | 148 |

## Reproduce the full history

The detailed pages group successive fixes to the same behavior. From the repository root, these commands show every individual commit and its path changes.

```bash
git merge-base --is-ancestor e3a39757 5b58a469
git log --topo-order --oneline e3a39757..5b58a469
git log --first-parent --oneline e3a39757..5b58a469
git rev-list --count e3a39757..5b58a469
git rev-list --count e3a39757..5b58a469 -- projects/awsome-ai-gateway
git diff --shortstat -M e3a39757 5b58a469
git diff --numstat -M e3a39757 5b58a469 -- projects/awsome-ai-gateway
```

[Upstream synchronization](upstream-sync.en.md) · [AWS infrastructure operations](../op-guide/aws-infrastructure-operations.en.md) · [Operations handover](../op-guide/README.en.md)
