# Copyright 2026 © Amazon.com and Affiliates: This deliverable is considered Developed Content as defined in the AWS Service Terms.
"""compose backend 렌더러.

베이스 `docker-compose.yml`(로컬 개발용, 관측스택·mock 포함)을 읽어서
배포용 산출물을 *생성*한다 — 원본은 건드리지 않는다(generate, don't mutate).

산출물 (out_dir):
  docker-compose.yml   — 소규모 배포용 서비스 집합
  .env                 — 머지 방식(기존 시크릿 보존)
  Caddyfile            — 도메인/포트 라우팅 + IP allowlist
"""
from __future__ import annotations

import re
import yaml
from pathlib import Path

from ..schema import GatewayConfig
from . import common
from ..i18n import tr

REPO_ROOT = Path(__file__).resolve().parents[4]  # docs/NDS/deploy/render/compose.py → 루트

DROP_ALWAYS = {"mock-vllm"}
OBSERVABILITY = {"otel-collector", "prometheus", "loki", "tempo", "grafana"}
# 호스트에 포트를 열지 않는 서비스(Caddy 가 유일한 인입점)
APP_SERVICES = {
    "gateway-proxy", "admin-api", "admin-ui",
    "scheduler", "cost-recorder-worker", "notification-worker",
    "migration",
}
# images.registry/tag 가 있으면 build 대신 가져올 이미지 이름
IMAGE_NAMES = {
    "gateway-proxy": "gateway-proxy",
    "admin-api": "admin-api",
    "admin-ui": "admin-ui",
    "scheduler": "admin-api",
    "cost-recorder-worker": "cost-recorder-worker",
    "notification-worker": "notification-worker",
    # migration 은 db/ 전용 이미지 — admin-api 에는 run_migration.sh·psql·init SQL 이
    # 없어 서버가 떠서 service_completed_successfully 게이트가 영원히 안 열린다.
    "migration": "migration",
}
OTEL_ENV_RE = re.compile(r"^OTEL_")

WEB_PORTS = {"gateway-proxy": 8000, "admin-api": 8080, "admin-ui": 3000}


def _drop_env_keys(env: dict, keys) -> None:
    if isinstance(env, dict):
        for k in keys:
            env.pop(k, None)


def transform_services(base: dict, cfg: GatewayConfig) -> dict:
    services = base.get("services", {})
    drop = set(DROP_ALWAYS) | (set() if cfg.features.observability else OBSERVABILITY)
    out: dict = {}

    for name, svc in services.items():
        if name in drop:
            continue
        svc = dict(svc)

        # ① 관측스택이 빠지면 OTEL exporter env 도 같이 제거 (죽은 엔드포인트)
        if not cfg.features.observability and isinstance(svc.get("environment"), dict):
            _drop_env_keys(svc["environment"], [k for k in svc["environment"] if OTEL_ENV_RE.match(k)])

        # ② gateway 는 mock-vllm 이 없으므로 OPENMODEL_BASE_URL 제거
        if name == "gateway-proxy" and isinstance(svc.get("environment"), dict):
            svc["environment"].pop("OPENMODEL_BASE_URL", None)

        # ②-b gateway 의 ~/.aws 바인드는 dev 전용(STS 로그인 경로). 배포 호스트에
        #     ~/.aws/credentials 가 있으면 AWS SDK 체인에서 static creds 가
        #     instance profile(IMDS)보다 우선해 llm-gateway-host 역할 의도가
        #     조용히 무시된다 — t0 에서는 마운트를 제거해 IMDS 만 타게 한다.
        if name == "gateway-proxy" and isinstance(svc.get("volumes"), list):
            svc["volumes"] = [v for v in svc["volumes"]
                              if not (isinstance(v, str) and v.startswith("~/.aws:"))]
            if not svc["volumes"]:
                svc.pop("volumes")

        # ③ 명시 이미지 태그가 있으면 build → image 로 교체(핀 배포)
        if cfg.images.tag and cfg.images.registry and name in IMAGE_NAMES:
            svc.pop("build", None)
            svc["image"] = f"{cfg.images.registry}/{IMAGE_NAMES[name]}:{cfg.images.tag}"

        # ④ 배포용 재시작 정책 통일
        svc.setdefault("restart", "unless-stopped")

        # ④-b gateway 는 종료 시 스트림 drain 시간이 필요 — compose 기본 10s 의
        #     SIGKILL 은 과금 스풀/바디로그 drain 을 자른다. uvicorn graceful
        #     상한(기본 240s, 스트림 없으면 즉시 종료)+lifespan drain(40s)을 커버.
        if name == "gateway-proxy":
            svc.setdefault("stop_grace_period", "300s")

        # ⑤ 호스트 포트 제거 — 인입점은 Caddy 뿐
        if name in APP_SERVICES or name in ("postgres", "redis"):
            svc.pop("ports", None)

        # ⑤-a admin-ui 브랜드명 — 항상 명시값(gateway.yaml 이 단일 출처). '$' 는
        #     schema 가 거부하므로 compose 치환 escape 가 필요 없다.
        if name == "admin-ui":
            svc.setdefault("environment", {})["ADMIN_BRAND_NAME"] = \
                cfg.branding.effective_name

        # ⑤-b admin-ui 는 env_file 을 안 읽으므로 OIDC/외부 URL 을 environment 에 직접 주입
        if name == "admin-ui" and cfg.oidc.enabled:
            svc.setdefault("environment", {}).update({
                "OIDC_CLIENT_ID": cfg.oidc.client_id,
                "OIDC_AUTHORIZE_URL": cfg.oidc.authorize_url,
                "OIDC_TOKEN_URL": cfg.oidc.token_url,
                # confidential client(Cognito secret) — .env 에 보관하고 interpolate 만
                "OIDC_CLIENT_SECRET": "${OIDC_CLIENT_SECRET:-}",
                "OIDC_REDIRECT_URI": "${OIDC_REDIRECT_URI:-}",
                "SECURE_COOKIES": "${SECURE_COOKIES:-}",
                "ADMIN_GROUPS": "${ADMIN_GROUPS:-}",
                "ADMIN_EMAILS": "${ADMIN_EMAILS:-}",
                "OIDC_GROUPS_CLAIM": "${OIDC_GROUPS_CLAIM:-}",
            })
        if (name == "admin-ui" and cfg.domain.name
                and cfg.domain.mode != "none"):
            # 도메인이 없거나 mode=none(caddy 포트 라우팅 — 80번에 아무것도
            # 없다)이면 NEXTAUTH_URL 을 비워 Host 헤더로 유도 — 원격 호스트에서
            # localhost 단정이나 접근 불가 도메인 주소는 둘 다 죽은 URL 이다.
            _sfx = (f":{cfg.network.ports.https}"
                    if cfg.network.ports.https != 443 else "")
            svc.setdefault("environment", {})["NEXTAUTH_URL"] = \
                f"https://admin.{cfg.domain.name}{_sfx}"

        # ⑤-c 비즈니스 알림 — 기본 꺼짐. 켜면 env 를 명시하고, slack 은 .env 의
        #     SLACK_WEBHOOK_URL 을 interpolate 만 한다(.env 는 미커밋 운영자 소유 —
        #     비어 있으면 워커가 알림만 끄고 정상 기동한다).
        if name == "notification-worker":
            ba = cfg.features.business_alerts
            if ba.enabled or ba.reconciliation_mismatch or ba.dead_letter_growth \
                    or ba.pricing_missing or ba.slack:
                svc.setdefault("environment", {}).update({
                    "BUSINESS_ALERTS_ENABLED": "true" if ba.enabled else "false",
                    "BUSINESS_ALERT_RECONCILIATION_MISMATCH_ENABLED":
                        "true" if ba.reconciliation_mismatch else "false",
                    "BUSINESS_ALERT_DEAD_LETTER_GROWTH_ENABLED":
                        "true" if ba.dead_letter_growth else "false",
                    "BUSINESS_ALERT_PRICING_MISSING_ENABLED":
                        "true" if ba.pricing_missing else "false",
                })
                if ba.slack:
                    svc["environment"]["SLACK_WEBHOOK_URL"] = "${SLACK_WEBHOOK_URL:-}"

        # ⑥ env_file 은 생성 .env 를 가리키도록
        if "env_file" in svc:
            svc["env_file"] = [str(e) for e in
                               (svc["env_file"] if isinstance(svc["env_file"], list) else [svc["env_file"]])]

        # ⑦ 상대경로 bind mount·build context → 절대경로
        #   (생성 파일은 gen/<env>/ 에 있어 ./ 기준이 다름)
        if isinstance(svc.get("volumes"), list):
            svc["volumes"] = [_absolutize_mount(v) for v in svc["volumes"]]
        if isinstance(svc.get("build"), dict) and isinstance(svc["build"].get("context"), str):
            ctx = svc["build"]["context"]
            if ctx.startswith("./"):
                svc["build"]["context"] = str(REPO_ROOT / ctx[2:])

        out[name] = svc

    out["caddy"] = _caddy_service(cfg)
    return out


def _absolutize_mount(v) -> str:
    if not isinstance(v, str):
        return v
    src, sep, rest = v.partition(":")
    if src.startswith("./") and sep:
        return f"{REPO_ROOT}/{src[2:]}:{rest}"
    # compose 는 bind source 의 `~` 를 전개하지 않아 gen/<env>/ 아래에
    # 리터럴 `~` 디렉토리가 생긴다 — render 하는 사용자의 홈으로 확장
    if src.startswith("~/") and sep:
        return f"{Path.home()}/{src[2:]}:{rest}"
    return v


def _caddy_service(cfg: GatewayConfig) -> dict:
    p = cfg.network.ports
    ports = [f"{p.http}:80", f"{p.https}:443"]
    if cfg.domain.mode == "none":
        # 도메인이 없으면 포트별 HTTP 라우팅 — 호스트 측만 설정값, 컨테이너 측은
        # Caddyfile 리슨 포트(WEB_PORTS)와 고정
        host = {"gateway-proxy": p.gateway, "admin-api": p.admin_api,
                "admin-ui": p.admin_ui}
        ports = [f"{host[s]}:{cp}" for s, cp in WEB_PORTS.items()]
    return {
        "image": "caddy:2-alpine",
        "restart": "unless-stopped",
        "ports": ports,
        "volumes": [
            "./Caddyfile:/etc/caddy/Caddyfile:ro",
            "caddy_data:/data",
            "caddy_config:/config",
        ],
        "networks": ["data-plane", "control-plane", "shared"],
        # health 게이트 없이 started 만 기다리면 부팅 초기 502 가 나온다
        "depends_on": {s: {"condition": "service_healthy"} for s in WEB_PORTS},
    }


def _remote_ip_guard(cfg: GatewayConfig) -> str:
    """allowed_cidrs 가 있으면 Caddy 레벨 IP allowlist snippet."""
    if not cfg.network.allowed_cidrs:
        return ""
    cidrs = " ".join(cfg.network.allowed_cidrs)
    return f"""
\t@blocked not remote_ip {cidrs}
\trespond @blocked 403
"""


def render_caddyfile(cfg: GatewayConfig) -> str:
    """도메인 유무에 따라 host 기반 TLS 라우팅 또는 포트 기반 HTTP 라우팅."""
    if cfg.domain.mode == "none":
        blocks = []
        for svc, port in WEB_PORTS.items():
            blocks.append(f":{port} {{{_remote_ip_guard(cfg)}\n\treverse_proxy {svc}:{port}\n}}")
        return "# generated by deploy — 직접 수정하지 말 것 (deploy render 로 재생성)\n\n" + "\n\n".join(blocks) + "\n"

    base = cfg.domain.name
    host_map = {
        f"gateway.{base}": ("gateway-proxy", 8000),
        f"admin-api.{base}": ("admin-api", 8080),
        f"admin.{base}": ("admin-ui", 3000),
    }
    blocks = []
    for host, (svc, port) in host_map.items():
        blocks.append(f"{host} {{{_remote_ip_guard(cfg)}\n\treverse_proxy {svc}:{port}\n}}")
    return "# generated by deploy — 직접 수정하지 말 것 (deploy render 로 재생성)\n\n" + "\n\n".join(blocks) + "\n"


def desired_env(cfg: GatewayConfig) -> dict[str, str]:
    """gateway.yaml → .env 의 결정적 부분(시크릿 제외)."""
    n = cfg.features.notifications
    env = {
        "POSTGRES_USER": "gateway",
        "POSTGRES_DB": "gateway",
        "AWS_REGION": cfg.aws.region,
        "AWS_DEFAULT_REGION": cfg.aws.region,
        "ALLOWED_STS_REGIONS": cfg.aws.region,
        # R24-S9: CLI(STS 경로) VK 발급의 fail-closed allowlist. 비어 있으면
        # admin-api 가 로그인을 전량 403 거부한다 — EKS(install --set)·ECS(caller
        # account 폴백)와 달리 compose 는 아무것도 주입하지 않던 구멍.
        # aws.account_id 가 비어 있으면 키 자체를 두지 않고 노트로 경고한다.
        **({"ALLOWED_AWS_ACCOUNTS": cfg.aws.account_id} if cfg.aws.account_id else {}),
        **({"ALLOWED_IAM_ROLES": ",".join(cfg.aws.allowed_roles)} if cfg.aws.allowed_roles else {}),
        # eks 와 같은 fail-closed 계약 — dev_login 선언 + OIDC 미배선일 때만 켠다.
        # 선언 없이 무조건 true 면 oidc 없는 평가 호스트가 서명 없는 dev. ADMIN
        # 세션을 발급한다(가상키 발급 → Bedrock 비용)
        "DEV_LOGIN_ENABLED": "true" if (cfg.features.dev_login
                                        and not cfg.oidc.enabled) else "false",
        "EMAIL_SENDER_TYPE": n.provider,
        "EMAIL_SENDER_ADDRESS": (n.ses_from or n.smtp_from or n.internal_api_from
                                or "noreply@llm-gateway.local"),
        "LOG_LEVEL": "INFO",
    }
    if n.provider == "ses":
        env["AWS_SES_REGION"] = cfg.aws.region
    if n.provider == "smtp":
        env["SMTP_HOST"] = n.smtp_host
        env["SMTP_PORT"] = str(n.smtp_port)
    if n.provider == "internal_api":
        env["EMAIL_API_URL"] = n.internal_api_url
    if cfg.oidc.enabled:
        env.update({
            "OIDC_ISSUER_URL": cfg.oidc.issuer_url,
            "OIDC_AUDIENCE": cfg.oidc.audience or cfg.oidc.client_id,
            "OIDC_PROVIDER_NAME": cfg.oidc.provider_name,
            "OIDC_GROUPS_CLAIM": "cognito:groups" if "cognito" in cfg.oidc.provider_name else "groups",
            "OIDC_CLIENT_ID": cfg.oidc.client_id,
            "OIDC_AUTHORIZE_URL": cfg.oidc.authorize_url,
            "OIDC_TOKEN_URL": cfg.oidc.token_url,
            "OIDC_REQUIRED_GROUP": cfg.oidc.required_group,
        })
        if cfg.oidc.groups_claim:
            env["OIDC_GROUPS_CLAIM"] = cfg.oidc.groups_claim
        if cfg.oidc.group_prefix:
            env["OIDC_GROUP_PREFIX"] = cfg.oidc.group_prefix
        if cfg.oidc.reject_unmatched_groups is not None:
            env["OIDC_REJECT_UNMATCHED_GROUPS"] = \
                "true" if cfg.oidc.reject_unmatched_groups else "false"
        if cfg.oidc.admin_groups:
            env["ADMIN_GROUPS"] = ",".join(cfg.oidc.admin_groups)
        if cfg.oidc.admin_emails:
            env["ADMIN_EMAILS"] = ",".join(cfg.oidc.admin_emails)
        if cfg.oidc.vk_ttl_hours:
            env["OIDC_VK_TTL_HOURS"] = str(cfg.oidc.vk_ttl_hours)
        if cfg.oidc.client_secret:
            env["OIDC_CLIENT_SECRET"] = cfg.oidc.client_secret
    if cfg.features.web_search:
        # URL 은 AgentCore Gateway 수동 프로비저닝 결과물 — .env 에 추가하면 활성화됨
        env["WEB_SEARCH_ENABLED"] = "true"
    # 기본 꺼짐이라 항상 명시 — 미방출이면 admin-api 앱 기본 true 가 산다
    env["SERVICE_KEYS_ENABLED"] = "true" if cfg.features.service_keys else "false"
    return env


def feature_notes(cfg: GatewayConfig) -> list[str]:
    """compose backend 가 이 기능 플래그로 무엇을 하는지/못 하는지 — 침묵 드롭 금지.

    render 출력에 그대로 표시한다. 'env 를 써 넣었지만 인프라가 필요' 와
    '이 backend 미지원' 을 구분해 알린다."""
    notes: list[str] = []
    if not cfg.aws.account_id or not cfg.aws.allowed_roles:
        notes.append(
            tr('CLI 로그인(STS 경로): aws.account_id / aws.allowed_roles 가 비어 있어 ALLOWED_AWS_ACCOUNTS/ALLOWED_IAM_ROLES 를 주입하지 않았습니다 — gateway-cli 로그인이 fail-closed(403)로 전부 거부됩니다. 쓰려면 gateway.yaml 의 aws.account_id 와 aws.allowed_roles 를 채우거나 gen/<env>/.env 에 두 env 를 직접 추가하세요.', 'CLI login (STS path): aws.account_id / aws.allowed_roles are empty so ALLOWED_AWS_ACCOUNTS/ALLOWED_IAM_ROLES is not injected — gateway-cli login is completely rejected with fail-closed (403). To use it, fill in aws.account_id and aws.allowed_roles in gateway.yaml or add both envs directly to gen/<env>/.env.'))
    if cfg.features.web_search:
        notes.append(
            tr('web_search: .env 에 WEB_SEARCH_ENABLED=true 를 썼습니다 — apply 가 AgentCore Gateway(us-east-1)를 멱등 프로비저닝하고 AGENTCORE_GATEWAY_URL 을 .env 에 주입합니다(boto3 필요). routing_profiles.web_search_enabled DB 행도 필요합니다 — 없으면 조용히 off 입니다.', 'web_search: wrote WEB_SEARCH_ENABLED=true in .env — apply idempotently provisions AgentCore Gateway (us-east-1) and injects AGENTCORE_GATEWAY_URL into .env (requires boto3). A routing_profiles.web_search_enabled DB line is also required — if not present, it is quietly turned off.'))
    if cfg.features.body_logging:
        notes.append(
            tr('body_logging: compose 경로는 S3/Firehose 인프라를 만들지 않아 미지원입니다 — 플래그는 기록됐지만 로깅은 동작하지 않습니다.', 'The body_logging: compose path is not supported because it does not create an S3/Firehose infrastructure — the flag is logged but logging is not active.'))
    if cfg.features.pricing_lambda:
        notes.append(
            tr('pricing_lambda: compose 는 자동 프로비저닝 대상이 아닙니다 — ops/NDS-01 절차로 Lambda 를 별도 생성 후 .env 에 LITELLM_PRICING_LAMBDA=<함수이름> 을 추가하십시오 (ecs/eks 는 apply 가 자동 보장).', 'pricing_lambda: compose is not subject to automatic provisioning — Create Lambda separately using the ops/NDS-01 procedure and then add LITELLM_PRICING_LAMBDA=<function name> to .env (apply is automatically guaranteed for ecs/eks).'))
    if cfg.features.observability:
        notes.append(
            tr('observability: OTel/Prometheus/Loki/Tempo/Grafana 스택을 포함해 렌더했습니다. 관측 스택 포트는 전부 127.0.0.1 바인드라 SG 와 무관하게 외부에서 닿지 않습니다 — Grafana 접근은 `ssh -L 3001:localhost:3001 <호스트>` 터널로 하세요. admin 비밀번호는 gen/<env>/.env 의 GF_SECURITY_ADMIN_PASSWORD 에 있습니다.', 'observability: Rendered including OTel/Prometheus/Loki/Tempo/Grafana stack. All observation stack ports are 127.0.0.1 and cannot be accessed from the outside, regardless of the Bindra SG — access Grafana through the `ssh -L 3001:localhost:3001 <host>` tunnel. The admin password is in GF_SECURITY_ADMIN_PASSWORD in gen/<env>/.env.'))
    if cfg.oidc.enabled and cfg.domain.mode == "none":
        notes.append(
            tr('oidc + domain=none: OIDC_REDIRECT_URI 가 비어 있으면 Host/프록시 헤더로 콜백을 구성합니다 — 리버스 프록시/포트포워딩 뒤에서 접속하면 SSO 콜백 origin 이 어긋날 수 있습니다. 외부 HTTPS 프록시 사용 시 gen/<env>/.env 에 OIDC_REDIRECT_URI=https://<외부주소>/api/auth/callback 과 SECURE_COOKIES=true 를 설정하세요.', 'oidc + domain=none: If OIDC_REDIRECT_URI is empty, configure the callback with the Host/Proxy header — the SSO callback origin may be misaligned when connecting from behind a reverse proxy/port forwarding. When using an external HTTPS proxy, set OIDC_REDIRECT_URI=https://<external address>/api/auth/callback and SECURE_COOKIES=true in gen/<env>/.env.'))
    if not cfg.oidc.enabled and not cfg.features.dev_login:
        notes.append(
            tr('admin 로그인 경로 없음: oidc 비활성 + features.dev_login 미선언 — DEV_LOGIN_ENABLED=false 로 렌더됐습니다. admin-ui 는 뜨지만 로그인할 수 없습니다. 쓰려면 oidc 를 설정하거나 features.dev_login: true 를 선언하세요(무인증 dev 토큰 — 평가용으로만).', "No admin login path: oidc disabled + features.dev_login undeclared — rendered with DEV_LOGIN_ENABLED=false. admin-ui pops up, but I can't log in. To use it, set oidc or declare features.dev_login: true (unauthenticated dev token — for evaluation purposes only)."))
    if cfg.clients.models_profile == "regional":
        notes.append(tr('models_profile=regional: 시드 alias 는 마이그레이션 관리 — 리전별 프로필 추가는 마이그레이션/관리 UI 에서 진행하십시오.', 'models_profile=regional: Seed alias for migration management — Add regional profiles in the Migration/Management UI.'))
    return notes


def render(cfg: GatewayConfig, out_dir: Path, repo_root: Path = REPO_ROOT) -> dict:
    """산출물을 out_dir 에 생성한다. 반환: {"files": [...], "filled": [...], "preserved": [...]}"""
    out_dir.mkdir(parents=True, exist_ok=True)

    base_path = repo_root / "docker-compose.yml"
    try:
        base = yaml.safe_load(base_path.read_text())
    except FileNotFoundError:
        raise SystemExit(tr('{0} 없음 — compose 렌더링은 repo 의 기본 docker-compose.yml 이 필요합니다', '{0} None — compose rendering requires the default docker-compose.yml from the repo', base_path))
    except (yaml.YAMLError, UnicodeDecodeError) as exc:
        raise SystemExit(tr('{0} 파싱 실패: {1}', '{0} Parse failure: {1}', base_path, exc))
    if not isinstance(base, dict) or not base.get("services"):
        raise SystemExit(tr('{0} 에 services 가 없습니다 — 기본 compose 파일 확인 필요', '{0} does not have services — need to check the default compose file', base_path))
    services = transform_services(base, cfg)

    # 선언은 하되 아무 서비스도 안 쓰는 volume(grafana-data 등)은 싣지 않는다
    used = set()
    for svc in services.values():
        for v in svc.get("volumes") or []:
            if isinstance(v, str):
                src = v.split(":")[0]
                if not src.startswith("/") and not src.startswith("."):
                    used.add(src)
            elif isinstance(v, dict) and v.get("type") == "volume":
                used.add(v.get("source"))
    volumes = {k: v for k, v in base.get("volumes", {}).items() if k in used}
    volumes.update({"caddy_data": None, "caddy_config": None})

    composed = {
        "name": f"llm-gateway-{cfg.env}",
        "networks": base.get("networks", {}),
        "volumes": volumes,
        "services": services,
    }
    env_path = out_dir / ".env"
    existing = common.parse_env_file(env_path)
    merged, updated, differing, dropped = common.merge_env(existing, desired_env(cfg))
    filled = common.fill_generated(merged)
    # 개행 검증을 첫 파일 쓰기보다 먼저 — .env 에서만 실패하면 새
    # compose/Caddyfile 와 옛 .env 의 불일치 산출물이 남는다.
    for k, v in merged.items():
        if "\n" in str(v) or "\r" in str(v):
            raise SystemExit(tr('.env 키 {0} 의 값에 개행이 있습니다 — gateway.yaml 선언을 확인하세요', 'There is a newline in the value of .env key {0} — check the gateway.yaml declaration', k))

    compose_path = out_dir / "docker-compose.yml"
    compose_path.write_text("# generated by deploy — 직접 수정하지 말 것\n" + yaml.safe_dump(
        composed, sort_keys=False, allow_unicode=True, width=200))

    caddy_path = out_dir / "Caddyfile"
    caddy_path.write_text(render_caddyfile(cfg))

    notes = feature_notes(cfg)
    if dropped:
        notes.append(
            tr('선언에서 빠진 관리 키를 .env 에서 제거했습니다: {0}', 'Removed managed keys from .env that were missing from the declaration: {0}', ', '.join(dropped))
            + (tr(' — AgentCore Gateway(us-east-1)는 AWS 리소스라 남아 있을 수 있습니다. 삭제는 `deploy teardown` 또는 websearch teardown 절차를 따르세요.', ' — AgentCore Gateway (us-east-1) may remain as it is an AWS resource. For deletion, follow the `deploy teardown` or websearch teardown procedure.')
               if "WEB_SEARCH_ENABLED" in dropped else ""))
    common.write_env_file(env_path, merged, header=(
        "# generated by deploy — 시크릿은 재렌더해도 보존된다.\n"
        "# ⚠️ 이 파일을 잃으면 발급된 Virtual Key 를 전부 다시 만들어야 한다.\n"
        "#    VIRTUAL_KEY_ENCRYPTION_KEY 는 별도 안전한 곳에 백업할 것."))
    return {"files": [compose_path, caddy_path, env_path], "filled": filled,
            "updated": updated, "preserved": differing, "dropped": dropped,
            "notes": notes}
