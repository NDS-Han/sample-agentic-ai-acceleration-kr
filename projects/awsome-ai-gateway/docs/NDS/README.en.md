# NDS Gateway documentation

[한국어](README.md) · **English**

NDS Gateway connects Claude Code, Cowork, and Codex to a managed model gateway. Declare the environment in `deployment/gateway.yaml` and deploy with `./deploy`.

## Installation and configuration

| Guide | English | 한국어 |
|---|---|---|
| Deployment host prerequisites | [English](install/install-prereq.en.md) | [한국어](install/install-prereq.md) |
| EKS installation and adoption | [English](install/install-eks.en.md) | [한국어](install/install-eks.md) |
| ECS Fargate installation | [English](install/install-ecs.en.md) | [한국어](install/install-ecs.md) |
| Docker Compose installation | [English](install/install-compose.en.md) | [한국어](install/install-compose.md) |
| Domains and TLS | [English](install/domain.en.md) | [한국어](install/domain.md) |
| `gateway.yaml` configuration reference | [English](install/gateway-yaml.en.md) | [한국어](install/gateway-yaml.md) |

## Identity and client setup

| Guide | English | 한국어 |
|---|---|---|
| ADFS SAML SSO setup | [English](guides/identity/adfs-sso.en.md) | [한국어](guides/identity/adfs-sso.md) |
| AD group mapping and user provisioning | [English](guides/identity/ad-sync.en.md) | [한국어](guides/identity/ad-sync.md) |
| Cognito Managed Login branding | [English](guides/identity/managed-login.en.md) | [한국어](guides/identity/managed-login.md) |
| Employee setup for Claude Code, Cowork, and Codex | [English](guides/clients/client-setup.en.md) | [한국어](guides/clients/client-setup.md) |
| Client distribution for administrators | [English](guides/clients/client-admin.en.md) | [한국어](guides/clients/client-admin.md) |
| Cowork installation and removal index | [English](cowork/README.en.md) | [한국어](cowork/README.md) |
| AICM API integration contract | [English](aicm/README.en.md) | [한국어](aicm/README.md) |

## Administrator console

| Guide | English | 한국어 |
|---|---|---|
| Administrator console index | [English](guides/README.en.md) | [한국어](guides/README.md) |
| Detailed administrator guide | [English HTML](guides/admin-guide.en.html) | [한국어](guides/admin-guide.ko.md) |
| Sign-in and password reset | [English](guides/admin-guide.en.html#access) | [한국어](guides/login.md) |
| Console features and screenshots | [English](guides/admin-guide.en.html#main) | [기능](guides/admin-ui.md) · [화면 모음](guides/admin-screens.md) |
| Model management | [English](guides/admin-guide.en.html#models) | [한국어](guides/models.md) |

## Operations and incident response

| Guide | English | 한국어 |
|---|---|---|
| Operations and deployment handover | [English](op-guide/README.en.md) | [한국어](op-guide/README.md) |
| Operations runbook | [English](op-guide/runbooks/operations.en.md) | [한국어](op-guide/runbooks/operations.md) |
| AWS infrastructure operations | [English](op-guide/aws-infrastructure-operations.en.md) | [한국어](op-guide/aws-infrastructure-operations.md) |
| Observability and alerts | [English](op-guide/monitoring/observability.en.md) | [한국어](op-guide/monitoring/observability.md) |
| Alertmanager receiver examples | [English](op-guide/monitoring/alerting-receivers.en.md) | [한국어](op-guide/monitoring/alerting-receivers.md) |
| Adoption, updates, and rollback | [English](op-guide/runbooks/update.en.md) | [한국어](op-guide/runbooks/update.md) |
| EKS and dependency upgrades | [English](op-guide/runbooks/upgrade-eks-cluster.en.md) | [한국어](op-guide/runbooks/upgrade-eks-cluster.md) |
| Disaster recovery | [English](op-guide/runbooks/dr-runbook.en.md) | [한국어](op-guide/runbooks/dr-runbook.md) |
| Load testing | [English](op-guide/loadtest.en.md) | [한국어](op-guide/loadtest.md) |
| BI Insight deployment | [English](op-guide/chat-agent.en.md) | [한국어](op-guide/chat-agent.md) |

## Design and change history

| Guide | English | 한국어 |
|---|---|---|
| Deployment design decisions | [English](reference/decisions.en.md) | [한국어](reference/decisions.md) |
| R7 external cost reconciliation design | [English](reference/cost-reconciliation-r7.en.md) | [한국어](reference/cost-reconciliation-r7.md) |
| NDS changes since upstream `e3a39757` | [English](upstream-diff/README.en.md) | [한국어](upstream-diff/README.md) |
| Upstream synchronization | [English](upstream-diff/upstream-sync.en.md) | [한국어](upstream-diff/upstream-sync.md) |
| Legacy EKS migration | [English](op-guide/runbooks/upgrade-eks-legacy.en.md) | [한국어](op-guide/runbooks/upgrade-eks-legacy.md) |

## Deployment at a glance

| Target | Typical use | Provisioned stack |
|---|---|---|
| Compose | Evaluation and proof of concept | Single EC2 instance with Docker Compose |
| ECS | Small to standard deployments | Fargate tasks with the supporting managed infrastructure |
| EKS | New Kubernetes deployments and larger workloads | EKS infrastructure and the gateway Helm release |

Use `./deploy bootstrap` for a new managed environment, `./deploy doctor --capture` to adopt an existing environment, and `./deploy apply --plan` to review a change before applying it.

Deploy CLI output is Korean by default. Add `--en` anywhere in the command
(`./deploy --en doctor`, or equivalently after the subcommand) or set
`DEPLOY_LANG=en` to show all screen output in English. Generated files and the
commands the deployer runs are identical in both language modes.

Confirmation prompts (`... [y/N]` / `[Y/n]`) accept English answers only, in
both language modes: `y`/`yes` to proceed, `n`/`no` to stop (case-insensitive,
surrounding spaces ignored), and Enter alone picks the capitalized default.
Korean answers (`예`/`아니오`/`ㅇ`/`ㄴ`) are not accepted: the prompt asks again,
or stops in the case of `upgrade eks`, and never treats them as yes. `-y`/`--yes`
still skips confirmation as before.
