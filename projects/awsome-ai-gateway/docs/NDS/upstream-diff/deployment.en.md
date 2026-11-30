# Deployment, AWS infrastructure, and environment lifecycle

[한국어](deployment.md) · **English** · [Comparison index](README.en.md)

This comparison covers declarative operations and AWS deployment safeguards built on the existing Terraform, Helm, and Compose stack. Use environment inventory for account, hostname, and secret values.

## Declarative install and adoption

- **Before** — The baseline had Terraform, Helm, Compose, and individual install scripts.
- **Problem** — Settings were duplicated across files and console changes. Existing environments lacked a clear way to decide which settings and resources adoption should preserve.
- **Solution** — `gateway.yaml` feeds `./deploy` init/configure, validate/render, bootstrap, apply and plan, doctor, and teardown. `doctor --capture` produces a draft from current state, subject to reviewing unverified values, retained resources, and ownership. Outputs include env files and Caddy for Compose, tfvars and Fargate for ECS, and Helm values and a managed Terraform overlay for EKS.

Evidence `5faffc30` · `9664a2c3` · [deploy CLI](../deploy/cli.py) · [schema (KO)](../install/gateway-yaml.md) · [schema (EN)](../install/gateway-yaml.en.md)

## Upgrade, rollback, and teardown scope

- **Before** — Baseline scripts performed installation and release changes.
- **Problem** — Changing Kubernetes platform and application releases together made failures harder to isolate. Teardown could affect existing VPCs, clusters, and volumes differently depending on ownership.
- **Solution** — EKS `upgrade eks` plans one minor version at a time and validates context, plan scope, add-ons, and workloads. App changes verify image tags and Helm or ECS rollout. Check DB compatibility before rollback. Store Compose backups off host and review volume removal settings. Validate ownership, state, and retention of AWS resources in the plan.

Evidence `81f8d8c6` · `7149956d` · [upgrade (KO)](../op-guide/runbooks/upgrade-eks-cluster.md) · [upgrade (EN)](../op-guide/runbooks/upgrade-eks-cluster.en.md)

## Ingress, DNS, ACM, and private-path smoke checks

- **Before** — Baseline used environment-specific ingress and TLS settings.
- **Problem** — Separate domain, certificate, and callback edits could drift. A private Bedrock DNS answer could belong to a different network, making a generic private-IP check inconclusive.
- **Solution** — Route 53 and ACM integration configure certificate validation, hostnames, and callbacks. Internal admin ingress annotation precedence is preserved. Bedrock DNS smoke checks IPv4 answers against actual primary and secondary VPC CIDRs and reports inconclusive results when CIDR evidence is missing. Tests cover mixed and unrelated private answers.

Evidence `535684f6` · `6e8d2417` · `384b0a42` · [smoke script](../../../deployment/scripts/smoke-test.sh) · [smoke tests](../../../deployment/scripts/tests/test_smoke_test.py)

## Cognito Managed Login, declarative ADFS, and drift

- **Before** — Baseline Cognito login used a user pool and app clients.
- **Problem** — Manual branding, SAML metadata, or provider detail changes could produce recurring Terraform drift. Callback edits could affect existing sign-in.
- **Solution** — Managed Login branding and ADFS providers join environment declaration. Capture and plan compare declared and deployed settings. Terraform owns SAML provider details. Verify audience, ACS, mapped-attribute writes, and emergency access before enabling the IdP.

Evidence `963e536b` · `399c0458` · `85f608a9` · `6d382cd4` · [Cognito module](../../../deployment/terraform/modules/cognito) · [identity (KO)](identity.md) · [identity (EN)](identity.en.md)

## Capacity bands, DB pools, and HPA

- **Before** — The baseline supported EKS and ECS with DB and Redis resources.
- **Problem** — Identical pool sizes across services or scaling pod count alone could exhaust Aurora connections, Redis connectivity, or the Bedrock executor.
- **Solution** — Initial pod and task bands and per-service `deploy.sizing` pool settings are wired to targets. Plan the connection ceiling and replicas for gateway, admin-api, scheduler, cost worker, and notification worker together. EKS can use Bedrock executor inflight as an optional HPA signal. Revisit the band using latency, saturation, and pool errors.

Evidence `a23e3932` · `92d64e0a` · `d340c221` · `3627db0b` · `b531f47e` · [sizing code](../deploy/tiers.py) · [load-test runbook (KO)](../op-guide/loadtest.md) · [load-test runbook (EN)](../op-guide/loadtest.en.md)

## Optional features and release verification

- **Before** — Baseline optional features needed environment-specific inputs and resources.
- **Problem** — A UI flag could imply that AgentCore, Firehose, Slack, or Lambda was ready even when its infrastructure was absent. Tests depending on AWS calls or credentials were difficult to reproduce offline.
- **Solution** — Web search, BI Insight, pricing Lambda, body logging, and infrastructure and business alerts have independent declarations and wiring. Render and doctor surface their prerequisites and resource state. Release fixtures exercise rendering, shutdown, and validation in isolation. The offline Helm-render exception is distinct from the platform guard for actual provisioning.

Evidence `01b4b8d3` · `3e036db6` · `0d2ecad7` · `85032653` · `da535d42` · [deploy fixtures](../deploy/tests) · [AWS operations (KO)](../op-guide/aws-infrastructure-operations.md) · [AWS operations (EN)](../op-guide/aws-infrastructure-operations.en.md)

## AWS private connectivity and workload IAM

- **Before** — The baseline provisioned core networking and IAM for its VPC, data stores, and containers.
- **Problem** — Internet egress for Bedrock and STS, or permissions shared across workloads, made regional incidents and authorization failures harder to diagnose. Ingress exposure alone cannot establish the provider egress path.
- **Solution** — VPC endpoints and private DNS are available, and AWS roles are associated with invocation accounts and workloads. Check endpoint policies, security groups, workload roles, and regional service availability. Validate ingress, Aurora and Valkey connectivity, and provider egress independently.

Evidence `0514911c` · `17cb9f80` · [VPC module](../../../deployment/terraform/modules/vpc) · [IRSA module](../../../deployment/terraform/modules/irsa)

## Aurora versions and environment ownership

- **Before** — The baseline Terraform Aurora module managed the engine and parameter groups.
- **Problem** — AWS automatic minor patching could leave a pinned declaration out of sync. New deployments' default major version could also differ from an existing parameter group family.
- **Solution** — The module supports AWS-managed engine versions and explicit versions where needed. New-family derivation and preserved existing-family settings follow separate paths. Inspect the actual engine and family, replacement actions in the plan, and recovery snapshots before upgrading.

Evidence `60e0c35d` · `880936cc` · `0a53d5af` · `27e8e4f6` · [Aurora module](../../../deployment/terraform/modules/aurora-postgresql)
