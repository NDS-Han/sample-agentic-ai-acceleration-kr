# Copyright 2026 © Amazon.com and Affiliates: This deliverable is considered Developed Content as defined in the AWS Service Terms.
"""ecs backend 렌더러 — gateway.yaml → terraform.tfvars + backend.hcl.

설계 원칙은 EKS 경로와 같다: gateway.yaml 이 tfvars **만** 렌더하고, 인프라
배선은 `environments/gateway-ecs` 의 .tf 가 소유한다 (dual-render 금지 —
같은 키를 두 렌더러가 쓰면 drift 재발).

산출물 (out_dir):
  terraform.tfvars  — environments/gateway-ecs 에 -var-file 로 전달
  backend.hcl       — terraform init -backend-config 용 (계정별 bucket/table)
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

from .. import schema
from ..schema import GatewayConfig
from ..tiers import ecs_service_sizing as service_sizing
from ..tiers import effective_cache_spec, effective_db_spec, preset
from . import common
from ..i18n import tr


def _tf_value(v) -> str:
    """python 값 → HCL 리터럴."""
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return repr(v)
    if isinstance(v, str):
        return json.dumps(v, ensure_ascii=False)
    if isinstance(v, list):
        return "[" + ", ".join(_tf_value(x) for x in v) + "]"
    if isinstance(v, dict):
        # 키가 HCL identifier 가 아니면(콜론 포함 custom:groups 등) 따옴표 필요 —
        # bare 로 찍으면 tfvars 파싱 자체가 깨진다.
        inner = ", ".join(
            f"{k if re.fullmatch(r'[A-Za-z_][A-Za-z0-9_-]*', str(k)) else json.dumps(str(k), ensure_ascii=False)}"
            f" = {_tf_value(x)}" for k, x in v.items())
        return "{ " + inner + " }"
    raise TypeError(tr('tfvars 변환 미지원 타입: {0}', 'tfvars conversion not supported Type: {0}', type(v)))


def desired_tfvars(cfg: GatewayConfig, extra_vars: dict | None = None) -> dict:
    """gateway.yaml + tier preset → tfvars 값 map (결정적 부분).

    extra_vars: apply 후처리가 알아낸 동적 값 (domain=none 시 ALB DNS 기반
    NEXTAUTH_URL 등). tfvars 파일에 기록되므로 doctor 의 plan drift 에 걸리지 않는다."""
    t = preset(cfg.deploy.size_tier)
    n = cfg.features.notifications

    vars_: dict = {
        "project": "llm-gateway",
        "environment": cfg.env,
        "aws_region": cfg.aws.region,
        "image_tag": cfg.images.tag,
        "service_sizing": service_sizing(cfg),

        # 네트워크 — private 전환의 선행조건(VPN 경로)은 스키마가 아니라
        # docs/NDS 의 전환 런북이 강제한다
        "alb_internal": cfg.network.mode == "private",
        # 빈 리스트는 var 에 넣지 않는다 — 어떻게 넘겨도 모듈 기본 [] 이라
        # setproduct([], ports) 로 ALB 인그레스 규칙이 0개가 된다(fail-closed,
        # '전체 개방'이 아니라 '아무도 못 접속'). schema.warnings 가 같은
        # 의미로 경고한다. "아예 닫기" 는 빈 리스트가 아니라
        # network.mode=private 로 표현한다.
        **({"allowed_cidrs": cfg.network.allowed_cidrs}
           if cfg.network.allowed_cidrs else {}),

        # CLI(STS 경로) VK 발급 권한 범위 — compose 의 ALLOWED_IAM_ROLES/
        # ALLOWED_STS_REGIONS 와 같은 계약. env 는 allowed_sts_regions 를
        # aws_region 으로 폴백하지만 roles 는 비어 있으면 fail-closed 라
        # 선언을 그대로 넘겨야 한다.
        "allowed_sts_regions": [cfg.aws.region],
        "allowed_iam_roles": list(cfg.aws.allowed_roles),
    }

    # ── DB/캐시 토폴로지 — tier spec + infra.db/infra.cache override →
    #    모듈의 명시 모드 변수 (실효값은 tiers.effective_*_spec 이 정본)
    db = effective_db_spec(cfg)
    if db["mode"] == "serverless":
        vars_["db_mode"] = "serverless"
        vars_["serverless_min_acu"] = db["min_acu"]
        vars_["serverless_max_acu"] = db["max_acu"]
    else:
        vars_["db_mode"] = "provisioned"
        vars_["db_instance_class"] = db["instance_class"]
    vars_["db_safeguards"] = t.ha != "none"
    # parameter group family 핀 — 기존 클러스터 env 만 선언(미선언=AWS 기본
    # 메이저로 자동 맞춤 → 신규 env 는 비운다). env tfvars 를 전량 재생성하는
    # 경로라 수동 tfvars 핀은 다음 render 에 지워진다 — 반드시 이 키로.
    if cfg.infra.db.engine_version:
        vars_["aurora_engine_version"] = cfg.infra.db.engine_version

    cache = effective_cache_spec(cfg)
    vars_["cache_mode"] = cache["mode"]
    vars_["cache_node_type"] = cache["node_type"]
    # 토폴로지 — 안 쓰이는 쪽(mode 불일치)은 0 으로 내려 모듈 기본값과 같은
    # "무시됨" 의미로 만든다(env 변수 default 와 일치). 선언값은 항상 내려가서
    # mode 전환 시 이전 값이 잔존하지 않는다.
    vars_["cache_num_clusters"] = cache["num_clusters"] or 1
    vars_["cache_num_node_groups"] = cache["num_node_groups"] or 3
    vars_["cache_replicas_per_node_group"] = cache["replicas_per_node_group"] or 1
    vars_["nat_ha"] = t.ha == "multi-az"

    # ── 신규 설치 인프라 입력 (infra.*) — 비우면 모듈 기본값
    inf = cfg.infra
    if inf.vpc_cidr:
        vars_["vpc_cidr"] = inf.vpc_cidr
    if inf.azs:
        vars_["azs"] = inf.azs
    if inf.vpc_cidr or inf.azs:
        # azs 개수 ↔ 서브넷 cidr 리스트 길이는 같아야 한다 — 둘 다 함께 생성
        vars_.update(schema.subnet_cidrs(
            inf.vpc_cidr or "10.40.0.0/16", len(inf.azs) or 2))
    if inf.cognito_domain_suffix:
        vars_["cognito_domain_suffix"] = inf.cognito_domain_suffix
    if inf.cognito_groups:
        vars_["cognito_groups"] = list(
            dict.fromkeys([*inf.cognito_groups, "ClaudeAdmin"]))
    # SAML IdP — ecs 는 완전 tfvars 라 미선언이면 빈 맵을 명시한다 (모듈 기본값과 동일)
    vars_["cognito_saml_providers"] = inf.cognito_saml or {}
    # admin_groups 를 안 내리면 env 가 cognito_groups 전체로 폴백해
    # 팀 그룹 직원이 전부 ADMIN 이 된다 — eks 의 adminBootstrap.groups
    # (고정 ClaudeAdmin)와 같은 계약으로 명시한다.
    vars_["admin_groups"] = cfg.oidc.admin_groups or ["ClaudeAdmin"]
    if cfg.oidc.admin_emails:
        vars_["admin_emails"] = cfg.oidc.admin_emails
    if cfg.oidc.group_prefix:
        vars_["oidc_group_prefix"] = cfg.oidc.group_prefix
    if cfg.oidc.groups_claim:
        vars_["oidc_groups_claim"] = cfg.oidc.groups_claim
    if cfg.oidc.reject_unmatched_groups is not None:
        vars_["oidc_reject_unmatched_groups"] = \
            cfg.oidc.reject_unmatched_groups

    # ── 도메인 — cloudfront-temp 는 EKS 경로의 개념이라 ecs 에선 none 으로 수렴
    if cfg.domain.mode == "route53-acm":
        vars_["domain_name"] = cfg.domain.name
        vars_["hosted_zone_id"] = cfg.domain.zone_id
    elif cfg.domain.mode == "none" or cfg.domain.mode == "cloudfront-temp":
        vars_["domain_name"] = ""

    # ── 이미지 — 외부 registry 지정 시 ECR repo 생성 생략.
    # images.registry 의 정본 의미는 레지스트리 "호스트" (eks chart 의
    # global.imageRegistry 와 동일 — 차트가 뒤에 llm-gateway/<svc> 를 붙인다).
    # ecs 모듈은 image_registry/<svc> 로 조립하므로 bare host 이면 프로젝트
    # prefix 를 붙여 repo(host/llm-gateway/<svc>)와 일치시킨다. path 가 이미
    # 붙어 있으면 사용자가 repo prefix 까지 지정한 것으로 보고 그대로 둔다.
    if cfg.images.registry:
        reg = cfg.images.registry.rstrip("/")
        vars_["image_registry"] = reg if "/" in reg else f"{reg}/llm-gateway"

    # ── notifications
    vars_["email_sender_type"] = n.provider
    if n.sender_name:
        vars_["email_sender_name"] = n.sender_name
    if n.provider == "ses":
        vars_["email_sender_address"] = n.ses_from
        vars_["aws_ses_region"] = cfg.aws.region
    elif n.provider == "smtp":
        vars_["email_sender_address"] = n.smtp_from or "noreply@llm-gateway.local"
        vars_["smtp_host"] = n.smtp_host
        vars_["smtp_port"] = n.smtp_port
    elif n.provider == "internal_api":
        vars_["email_sender_address"] = n.internal_api_from or "noreply@llm-gateway.local"
        vars_["email_api_url"] = n.internal_api_url

    # ── 기능 플래그 — ecs 는 이 파일이 overlay 가 아닌 실제 tfvars 라
    #    구체값이 필요하다 (미선언 None 은 off 와 같다)
    vars_["enable_body_logging"] = bool(cfg.features.body_logging)
    # false 면 admin-api 가 서비스 계정 표지·장기키 발급을 전부 403 거부
    vars_["service_keys_enabled"] = cfg.features.service_keys
    # admin-ui 브랜드명 — 실제 tfvars 라 기본값도 명시한다
    vars_["admin_brand_name"] = cfg.branding.effective_name
    # Cognito Managed Login — 실제 tfvars 라 false 도 명시(기본과 같다)
    vars_["cognito_managed_login"] = cfg.branding.managed_login
    # alerting — eks 의 overlay 양산 방식과 달리 ecs 는 실제 tfvars 라 false 를
    # 명시한다. emails 는 enabled 게이트(schema 검증) 안에서만 발산.
    vars_["enable_alerting"] = cfg.features.alerting.enabled

    # 비즈니스 알림 — 기본 꺼짐. slack=true 면 app SM secret 의 json key
    # `slack_webhook_url` 을 valueFrom 으로 배선한다(활성화 전 key 생성이 선행 조건).
    ba = cfg.features.business_alerts
    vars_["business_alerts_enabled"] = ba.enabled
    vars_["business_alert_reconciliation_mismatch"] = ba.reconciliation_mismatch
    vars_["business_alert_dead_letter_growth"] = ba.dead_letter_growth
    vars_["business_alert_pricing_missing"] = ba.pricing_missing
    vars_["business_alerts_slack"] = ba.slack
    if cfg.features.alerting.enabled and cfg.features.alerting.emails:
        vars_["alert_emails"] = cfg.features.alerting.emails
    # litellm_pricing_lambda 는 extra_vars(update 아래) 경로로만 들어온다 —
    # ecs_apply 가 함수를 실제로 만든 뒤에만 기록한다. 선언만으로 이름을
    # 주입하면 함수가 없는 env 를 가리켜 graceful-off(미주입 503) 계약을 깬다.

    # ── OIDC — ecs 경로는 Cognito 를 만들고 그 출력이 OIDC 소스가 된다.
    #    required_group 만 tfvars 로 간다 (나머지 필드는 module output).
    if cfg.oidc.required_group:
        vars_["oidc_required_group"] = cfg.oidc.required_group
    if cfg.oidc.vk_ttl_hours:
        vars_["oidc_vk_ttl_hours"] = cfg.oidc.vk_ttl_hours

    # ── 모델 프로필 — global 기본 (리전 중립). regional 은 배포 리전 프리픽스.
    #    infra.bedrock_allowed_model_arns 가 있으면 이 매핑을 덮어쓴다.
    if cfg.infra.bedrock_allowed_model_arns:
        vars_["bedrock_allowed_model_arns"] = cfg.infra.bedrock_allowed_model_arns
    elif cfg.clients.models_profile == "global":
        vars_["bedrock_allowed_model_arns"] = [
            f"arn:aws:bedrock:{cfg.aws.region}::foundation-model/anthropic.*",
            "arn:aws:bedrock:::foundation-model/anthropic.*",
            "arn:aws:bedrock:*::inference-profile/global.anthropic.*",
            "arn:aws:bedrock:*:*:inference-profile/global.anthropic.*",
        ]
    else:
        vars_["bedrock_allowed_model_arns"] = [
            f"arn:aws:bedrock:{cfg.aws.region}::foundation-model/anthropic.*",
            f"arn:aws:bedrock:{cfg.aws.region}::inference-profile/*",
        ]

    # bi_insight — managed overlay(EKS)와 달리 ecs 는 env tfvars 로 바로 발산.
    # agentcore_runtime_arn 은 extra_vars 로 들어온다(apply 후처리가 기록).
    if cfg.features.bi_insight:
        vars_["enable_chat_agent"] = True
        vars_["enable_chat_db_tools"] = True
        # eks 경로(chatagent.resolved_region)와 같은 검증 — 무효 리전
        # 문자열이 tfvars 를 오염시키지 않게 형식을 확인한다.
        from ..chatagent import resolved_region
        vars_["chat_agent_region"] = resolved_region(cfg.aws.region)

    vars_.update(extra_vars or {})
    return vars_


def render_tfvars(cfg: GatewayConfig, extra_vars: dict | None = None) -> str:
    lines = [
        "# generated by deploy — 직접 수정하지 말 것 (gateway.yaml 을 고치고 render)",
        f"# source: gateway.yaml env={cfg.env} tier={cfg.deploy.size_tier}",
        "",
    ]
    for k, v in desired_tfvars(cfg, extra_vars).items():
        if isinstance(v, dict) and k == "service_sizing":
            lines.append("service_sizing = {")
            for svc, s in v.items():
                # min/max_count 는 있을 때만 출력 — 모듈은 optional 이라 생략 시
                # desired 로 폴백한다. desired 만 찍으면 capacity_tier/sizing 의
                # 오토스케일 상한이 조용히 유실된다.
                extras = "".join(
                    f', {k} = {s[k]}' for k in ("min_count", "max_count") if s.get(k))
                lines.append(
                    f'  {svc:<22} = {{ cpu = {s["cpu"]}, memory = {s["memory"]}, '
                    f'desired_count = {s["desired_count"]}{extras} }}')
            lines.append("}")
            lines.append("")
            continue
        lines.append(f"{k} = {_tf_value(v)}")
    return "\n".join(lines) + "\n"


def render_backend_hcl(cfg: GatewayConfig) -> str:
    """terraform init -backend-config 용. 값이 없으면 placeholder + 안내."""
    bucket = cfg.deploy.tfstate_bucket
    table = cfg.deploy.tfstate_table
    note = ""
    if not bucket:
        if cfg.aws.account_id:
            bucket = f"llm-gateway-tfstate-{cfg.aws.account_id}"
            note = ("# account_id 규칙으로 추론한 이름 — 실제 bucket 이 다르면 "
                    "deploy.tfstate_bucket 을 gateway.yaml 에 명시하십시오.\n")
        else:
            bucket = "YOUR_TFSTATE_BUCKET"
            table = table or "YOUR_TFLOCK_TABLE"
            note = ("# ⚠️ placeholder — deploy.tfstate_bucket / deploy.tfstate_table 을 "
                    "gateway.yaml 에 채운 뒤 다시 render 하십시오.\n")
    if not table and bucket != "YOUR_TFSTATE_BUCKET":
        # bootstrap(ensure_tfstate, ecs)이 만드는 기본 lock table — 생략하면
        # table 은 생성되는데 backend.hcl 이 참조하지 않아 state 가 unlock 된다
        table = "llm-gateway-vanilla-tflock"
        note += ("# dynamodb_table 은 bootstrap 기본 lock table — 커스텀 "
                 "table 이면 deploy.tfstate_table 을 선언하십시오.\n")
    return note + (
        f'bucket         = "{bucket}"\n'
        f'key            = "ecs/{cfg.env}/terraform.tfstate"\n'
        f'region         = "{cfg.aws.region}"\n'
        f'encrypt        = true\n'
        + (f'dynamodb_table = "{table}"\n' if table else "")
    )


def feature_notes(cfg: GatewayConfig) -> list[str]:
    """ecs backend 의 기능 플래그 실효성 — 침묵 드롭 금지 (compose 와 같은 규약)."""
    notes: list[str] = []
    sizing = service_sizing(cfg)
    scaled = [s for s, v in sizing.items()
              if v.get("max_count", v["desired_count"]) > v["desired_count"]]
    if scaled:
        notes.append(
            tr('service autoscaling: {0} 에 CPU 60%/Mem 70% target-tracking 정책이 붙습니다 (상한=max_count — deploy.sizing 으로 조정). 싱글톤 워커·admin-ui·scheduler 는 min=max=desired 로 핀됩니다.', 'service autoscaling: CPU 60%/Mem 70% target-tracking policy is attached to {0} (upper limit=max_count — adjusted with deploy.sizing). Singleton worker·admin-ui·scheduler is pinned with min=max=desired.', ', '.join(sorted(scaled))))
    t = preset(cfg.deploy.size_tier)
    eff_db, eff_cache = effective_db_spec(cfg), effective_cache_spec(cfg)
    t_db_mode = "serverless" if t.db_mode == "rds-serverless" else "provisioned"
    if eff_db["mode"] != t_db_mode:
        notes.append(
            tr('⚠ infra.db.mode={0} — tier 기본({1})과 다른 모드 전환은 리소스 재생성급 변경입니다. 기존 배포면 데이터 이관 절차를 먼저 확인하세요.', '⚠ infra.db.mode={0} — Switching to a mode different from the tier default ({1}) is a change in resource regeneration rate. If you have an existing deployment, check the data transfer procedure first.', eff_db['mode'], t_db_mode))
    ic = cfg.infra.cache
    if cfg.infra.db.min_acu is not None or cfg.infra.db.max_acu is not None or \
            cfg.infra.db.instance_class or cfg.infra.db.mode or ic.mode or \
            ic.node_type or ic.num_clusters is not None or \
            ic.num_node_groups is not None or ic.replicas_per_node_group is not None:
        _topo = (f"{eff_cache['num_node_groups']}sh×"
                 f"{1 + eff_cache['replicas_per_node_group']}nodes"
                 if eff_cache["mode"] == "cluster"
                 else f"{eff_cache['num_clusters']}node")
        notes.append(
            tr('infra.db/cache override 적용 — 실효: db={0} ({1}~{2} ACU 또는 {3}), cache={4} {5} {6}', 'Apply infra.db/cache override — Effective: db={0} ({1}~{2} ACU or {3}), cache={4} {5} {6}', eff_db['mode'], eff_db.get('min_acu'), eff_db.get('max_acu'), eff_db['instance_class'], eff_cache['mode'], eff_cache['node_type'], _topo))
    if not cfg.aws.allowed_roles:
        notes.append(
            tr('CLI 로그인(STS 경로): aws.allowed_roles 가 비어 있어 allowed_iam_roles=[] 으로 렌더했습니다 — gateway-cli 로그인이 fail-closed(403)로 전부 거부됩니다. 쓰려면 gateway.yaml 의 aws.allowed_roles 를 채우세요.', 'CLI login (STS path): aws.allowed_roles is empty, rendering allowed_iam_roles=[] — gateway-cli login is completely rejected with fail-closed (403). To use it, fill in aws.allowed_roles in gateway.yaml .'))
    if cfg.features.web_search:
        notes.append(
            tr('web_search: apply 시 AgentCore Gateway(us-east-1)를 멱등 프로비저닝하고 URL 을 agentcore_gateway_url 로 tfvars 에 기록합니다 — boto3 필요. routing_profiles.web_search_enabled DB 행은 별도로 필요합니다(admin-ui /models).', 'When web_search: apply, provision an AgentCore Gateway (us-east-1) idempotently and write the URL to tfvars as agentcore_gateway_url — boto3 required. The routing_profiles.web_search_enabled DB line is required separately (admin-ui /models).'))
    if cfg.features.pricing_lambda:
        notes.append(
            tr('pricing_lambda: apply 가 role+함수를 boto3 로 멱등 보장하고 litellm_pricing_lambda tfvars 로 task env·invoke 권한을 엽니다 — 함수 삭제만 terraform 범위 밖입니다 (teardown 이 별도 정리).', 'pricing_lambda: apply ensures role+function idempotency with boto3 and litellm_pricing_lambda opens task env·invoke permissions with tfvars — only function deletion is out of terraform scope (teardown is cleaned up separately).'))
    if cfg.features.bi_insight:
        notes.append(
            tr('bi_insight: apply 가 enable_chat_agent/db_tools tfvars 로 module.agentcore_runtime+chat-reader-pw task def 를 만들고 provision_agentcore_chatagent.py 로 Runtime·비밀번호를 멱등 동기화합니다 — ARN 은 agentcore_runtime_arn tfvars 로 기록됩니다 (boto3 agentcore/ecs/secretsmanager 권한 필요. Runtime 리전은 ECR 과 같아야 하므로 CHAT_AGENT_REGION 을 배포 리전과 정렬하십시오).', 'bi_insight: apply creates module.agentcore_runtime+chat-reader-pw task def with enable_chat_agent/db_tools tfvars and idempotent synchronize Runtime/password with provision_agentcore_chatagent.py — ARN is written as agentcore_runtime_arn tfvars (requires boto3 agentcore/ecs/secretsmanager permission. Runtime region must be the same as ECR, so align CHAT_AGENT_REGION with your deployment region).'))
    if cfg.domain.mode == "cloudfront-temp":
        notes.append(
            tr('domain.mode=cloudfront-temp: ecs 경로에 CloudFront 모듈이 없어 domain=none 으로 렌더했습니다 — 임시 HTTPS 는 route53-acm 또는 ALB DNS+HTTP 를 쓰십시오.', 'domain.mode=cloudfront-temp: There is no CloudFront module in the ecs path, so it was rendered as domain=none — For temporary HTTPS, use route53-acm or ALB DNS+HTTP.'))
    if cfg.oidc.enabled:
        notes.append(
            tr('oidc: ecs 경로는 Cognito user pool 을 생성하고 그 출력(issuer/client_id/hosted UI)을 OIDC 소스로 씁니다 — gateway.yaml 의 issuer_url/client_id 값은 무시됩니다. 외부 IdP 연동은 아직 미지원입니다.', 'The oidc: ecs route creates a Cognito user pool and writes its output (issuer/client_id/hosted UI) as the OIDC source — the issuer_url/client_id value in gateway.yaml is ignored. External IdP integration is not yet supported.'))
    return notes


def render(cfg: GatewayConfig, out_dir: Path, extra_vars: dict | None = None) -> dict:
    """산출물을 out_dir 에 생성."""
    out_dir.mkdir(parents=True, exist_ok=True)
    tfvars = out_dir / "terraform.tfvars"
    backend = out_dir / "backend.hcl"
    tfvars.write_text(render_tfvars(cfg, extra_vars))
    backend.write_text(render_backend_hcl(cfg))
    return {
        "files": [tfvars, backend],
        "notes": feature_notes(cfg),
        "env_dir": "deployment/terraform/environments/gateway-ecs",
    }
