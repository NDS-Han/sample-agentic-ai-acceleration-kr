# Copyright 2026 © Amazon.com and Affiliates: This deliverable is considered Developed Content as defined in the AWS Service Terms.
"""deploy CLI — init / configure / validate / render / bootstrap / apply / doctor / client-values / teardown.

  deploy init           대화형으로 gateway.yaml 생성
  deploy configure      기존 설정을 기본값으로 다시 물어보고 저장(+배포)
  deploy validate       gateway.yaml 스키마·조합 검증
  deploy render         산출물 생성 (gen/<env>/ 아래 backend 별 파일)
  deploy bootstrap      [최초 1회] 신규 설치 — 인프라·시크릿·이미지·Cognito 전체
  deploy apply          업데이트/동기화 — render → 확인 → 실제 배포 → doctor
  deploy doctor         배포 상태·드리프트 점검 (--capture: 기존 배포 → yaml 역생성)
  deploy client-values  직원에게 전달할 OIDC/URL env 4줄 출력
  deploy teardown       배포 삭제 — backend 별 소유 범위만
"""
from __future__ import annotations

import argparse
import os
import re
import sys
from pathlib import Path

import yaml
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from . import schema, tiers
from .i18n import canonical_text, configure_from_argv, confirm_yes_no, english_enabled, tr
from .render import compose as compose_render
from .render import ecs as ecs_render

console = Console()

REPO_ROOT = Path(__file__).resolve().parents[3]  # docs/NDS/deploy/cli.py → 프로젝트 루트
DEFAULT_CONFIG = REPO_ROOT / "deployment" / "gateway.yaml"
GEN_ROOT = REPO_ROOT / "deployment" / "gen"


def _disp_path(p) -> str:
    """붙여넣기용 표시 경로 — cwd 아래면 상대로 짧게, 아니면 절대."""
    try:
        return str(Path(p).relative_to(Path.cwd()))
    except ValueError:
        return str(p)


def _deploy_sh() -> str:
    """안내용 deploy 스크립트 호출 문자열 — `deploy` 처럼 슬래시 없는 상대
    경로는 PATH 해석돼 command not found 가 나므로 ./ 를 붙인다."""
    disp = _disp_path(REPO_ROOT / "deploy")
    return f"./{disp}" if "/" not in disp else disp


class Cancelled(Exception):
    pass


def _questionary():
    """questionary 가 없으면(런타임 의존 미설치) 설치법을 안내하고 종료."""
    try:
        import questionary
        return questionary
    except ImportError:
        from .capture import CaptureError
        raise CaptureError(
            tr('questionary 가 없습니다 — `pip install -r docs/NDS/deploy/requirements.txt` 또는 docs/NDS/.venv 생성 후 사용하십시오.', 'questionary is not installed — run `pip install -r docs/NDS/deploy/requirements.txt` or create docs/NDS/.venv first.'))


def _unwrap(v):
    if v is None:
        raise Cancelled
    return v


def _load_config(args):
    """gateway.yaml 로드 — 없으면 근처 캡처본/힌트를 찾아 다음 명령을 안내."""
    path = Path(args.config)
    if path.is_dir():
        console.print(tr('[red]{0} 는 디렉토리입니다 — gateway.yaml 파일 경로를 지정하세요', '[red]{0} is a directory — specify the path to the gateway.yaml file', path))
        raise SystemExit(1)
    if not path.exists():
        captured = sorted(path.parent.glob("gateway.captured-*.yaml"))
        hint = ""
        if captured:
            hint = (tr("\n캡처본이 있습니다 — 채택하거나 바로 쓸 수 있습니다:\n", "\nCaptured files exist — adopt one or use it directly:\n")
                    + "\n".join(f"  ./deploy validate --config {c}" for c in captured[:3])
                    + tr("\n  cp {0} {1}   # 채택", "\n  cp {0} {1}   # adopt", captured[0], path))
        console.print(tr('[red]{0} 가 없습니다.\n새 배포: ./deploy init   |   기존 배포 온보딩: ./deploy doctor --capture', '[red]{0} not found.\nNew deployment: ./deploy init   |   Onboard an existing deployment: ./deploy doctor --capture', path)
                      + hint)
        raise SystemExit(1)
    return schema.load(path)


def _aws_account_id(existing: str = "") -> str:
    """기존 값 우선 — 없으면 aws sts 로 조회. 실패 시 "" (backend.hcl 이 placeholder 로 안내)."""
    if existing:
        return existing
    import subprocess
    try:
        r = subprocess.run(["aws", "sts", "get-caller-identity",
                            "--query", "Account", "--output", "text"],
                           capture_output=True, text=True, timeout=15)
        acct = r.stdout.strip()
        if r.returncode == 0 and acct.isdigit():
            console.print(tr('  [cyan]ⓘ aws.account_id 를 sts 로 조회했습니다: {0}', '  [cyan]ⓘ Looked up aws.account_id via sts: {0}', acct))
            return acct
    except (OSError, subprocess.TimeoutExpired):
        pass  # FileNotFoundError(미설치)/PermissionError(실행불가) 등 — sts 조회는 선택사항
    return ""


def _atomic_write(path: Path, text: str) -> None:
    """tmp + rename — 중간 크래시가 source-of-truth 파일을 절반만 남기지 않게.

    gateway.yaml/.bak 등 시크릿이 들어갈 수 있는 파일 — umask(0644) tmp 를
    replace 하면 권한이 느슨한 창이 생긴다. 처음부터 0600 으로 열고,
    미리 심어둔 심링크를 쓰기로 따라가지 않게 NOFOLLOW 로 연다."""
    tmp = path.with_name(path.name + ".tmp")
    # O_EXCL 은 쓰지 않는다 — 이전 크래시의 잔여 .tmp 가 있으면 영구 거부된다.
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    flags |= getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(tmp, flags, 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
    except BaseException:
        # fchmod/fdopen 실패는 열린 fd 를 남긴다 — 정리 후 재전파
        try:
            os.close(fd)
        except OSError:
            pass  # fdopen 이 이미 닫았으면 EBADF — 무시
        raise
    tmp.replace(path)


_RELEASE_NOT_FOUND_RE = re.compile(
    # helm v3 'release: not found'·v2 'release "X" not found' 정확 패턴 —
    # 'release'+'not found' 단어 동시 존재로는 context "release-eu"
    # not found 류를 release 부재로 오판해 destroy/apply 를 진행한다.
    # 따옴표 없는 `release <word> not found` 는 받지 않는다 — "release lock
    # not found"/"release name not found" 류가 release 부재로 오인된다.
    r"release:\s*not found|release\s+\"[^\"\n]+\"\s+not found")


def _is_release_not_found(out: str) -> bool:
    return bool(_RELEASE_NOT_FOUND_RE.search((out or "").lower()))


def _g(d: dict, *path, default=""):
    cur = d or {}
    for p in path:
        if not isinstance(cur, dict):
            return default
        cur = cur.get(p)
    return cur if cur is not None else default


def _gd(d: dict, *path) -> dict:
    """_g + 리프가 매핑임을 보장 — 스칼라/리스트 잎이면 {} (깨진 yaml 방어)."""
    v = _g(d, *path, default={})
    return dict(v) if isinstance(v, dict) else {}


def _gl(d: dict, *path) -> list:
    """_g + 리프가 리스트임을 보장. 스키마는 스칼라→1항 리스트를 허용
    (_str_items)하므로 문자열 잎은 그대로 1항으로 감싼다 — [] 로 떨구면
    '현재 값 유지' Enter 가 선언된 CIDR/그룹을 조용히 지운다. 매핑 잎만 []."""
    v = _g(d, *path, default=[])
    if isinstance(v, list):
        return list(v)
    if isinstance(v, str) and v:
        return [v]
    return []


def _default_in(value, choices, fallback=""):
    """questionary.select 의 default — 선택지에 없는 값을 넘기면
    questionary 2.x 가 ValueError 로 죽어 wizard 전체 답변이 유실된다.
    이전 선언이 target 전환 등으로 유효 선택지 밖이면 fallback 을 쓴다."""
    vals = {getattr(c, "value", c) for c in choices}
    if value in vals:
        return value
    return fallback if fallback in vals else (choices[0].value if choices else "")


def _collect_doc(existing: dict | None = None) -> dict:
    """대화형으로 gateway.yaml doc 을 만든다. existing 이 있으면 각 질문의
    기본값으로 현재 설정을 넣는다 (configure = init 의 prefill 버전)."""
    questionary = _questionary()
    from questionary import Choice
    ex = existing or {}

    env = _unwrap(questionary.text(
        tr('환경 이름 (소문자·숫자·하이픈, 예: acme-small)', 'Environment name (lowercase letters, numbers, hyphens, e.g. acme-small)'),
        # 즉시 검증 — wizard 끝의 from_dict 실패로 답변 전체가 날아가지 않게
        validate=lambda t: bool(schema._ENV_RE.match(t.strip()))
        or tr('env 는 소문자로 시작하는 소문자·숫자·하이픈 2-31자', 'env is 2-31 lowercase letters, numbers, and hyphens starting with a lowercase letter.'),
        default=str(_g(ex, "env"))).ask())
    region = _unwrap(questionary.text(
        tr('AWS 리전', 'AWS Region'), default=str(_g(ex, "aws", "region")) or "ap-northeast-2").ask())

    target_choices = [
        Choice(tr('compose — 단일 호스트 Docker (평가·테스트용, 최저 티어로만 배포)', 'compose — single-host Docker (for evaluation/testing, lowest tier only)'), "compose"),
        Choice(tr('ecs — ECS Fargate (소규모~표준 권장)', 'ecs — ECS Fargate (recommended for small to standard)'), "ecs"),
        Choice(tr('eks — EKS Fargate (대규모·기존 프로덕션)', 'eks — EKS Fargate (large scale / existing production)'), "eks"),
    ]
    target = _unwrap(questionary.select(
        tr('배포 대상', 'Deployment target'), choices=target_choices,
        default=_default_in(_g(ex, "deploy", "target"), target_choices,
                            "compose")).ask())
    if target == "compose":
        console.print(tr('[dim]compose 형태는 최저 티어(t0)로만 배포 가능합니다 — 테스트·평가용 단일 호스트입니다.[/dim]', '[dim]compose can only be deployed at the lowest tier (t0) — a single host for testing and evaluation purposes.[/dim]'))

    same_target = target == _g(ex, "deploy", "target")
    tier_choices = [
        Choice(f"{t.name}: {t.label}  [{t.users}, {t.monthly_cost_usd}]", t.name)
        for t in tiers.TIERS.values() if t.backend == target
    ]
    prev_tier = _g(ex, "deploy", "size_tier")
    tier_vals = {c.value for c in tier_choices}
    # target 별 스키마 유효 tier — 보존 선택지에 넣을 수 있는지의 기준.
    # 무효한 기존 선언(eks yaml 의 t1 등)을 다시 제안하면 wizard 를 돌린 뒤
    # 저장 단계에서 SchemaError 로 전체 답변이 유실된다.
    _VALID_TIERS = {"compose": {"t0"}, "ecs": {"t1", "t2"},
                    "eks": {"t2", "t3"}}
    if (same_target and prev_tier and prev_tier not in tier_vals
            and prev_tier in _VALID_TIERS.get(target, ())):
        # 스키마가 허용하는 기존 선언(t2 eks 등)이 tier 목록엔 없을 수 있다 —
        # 선택지에 넣어 두면 default 로 살고, 빼면 첫 선택지로 덮어씌워진다.
        # target 전환이면 이전 tier 는 신 target 에 무효 — 기본값으로 쓰면
        # 스키마가 거부해 wizard 전체가 저장 불가가 된다.
        tier_choices.insert(0, Choice(
            tr('{0}: (기존 선언 — 목록에 없는 값, 유지)', '{0}: (existing value not in the list — kept)', prev_tier), prev_tier))
        tier_vals.add(prev_tier)
    size_tier = _unwrap(questionary.select(
        tr('규모 티어', 'Scale tier'), choices=tier_choices,
        default=prev_tier if prev_tier in tier_vals else tier_choices[0].value).ask())

    domain_choices = [
        Choice(tr('none — 도메인 없이 시작 (HTTP, Cowork 불가)', 'none — start without a domain (HTTP, no Cowork)'), "none"),
        Choice(tr('route53-acm — 도메인 확정 (자동 TLS)', 'route53-acm — domain ready (automatic TLS)'), "route53-acm"),
    ]
    if target == "eks":  # selfsigned-temp 는 ALB certificate-arn 기반 — eks 전용
        domain_choices.append(Choice(
            tr('selfsigned-temp — 도메인 없이 임시 https (EKS·self-signed, 브라우저 경고)', 'selfsigned-temp — Temporary https without domain (EKS·self-signed, browser warning)'),
            "selfsigned-temp"))
    domain_mode = _unwrap(questionary.select(
        tr('HTTPS 도메인', 'HTTPS domain'),
        choices=domain_choices,
        # target 전환으로 이전 mode 가 선택지 밖(selfsigned-temp on ecs 등)이면
        # questionary 가 ValueError 로 죽어 wizard 전체가 사라진다 — 게이트.
        default=_default_in(_g(ex, "domain", "mode"), domain_choices,
                            "none")).ask())
    domain_name, zone_id = "", ""
    if domain_mode == "route53-acm":
        domain_name = _unwrap(questionary.text(
            tr('베이스 도메인 (예: example.com → gateway./admin./admin-api. 자동)', 'Base domain (e.g. example.com → gateway./admin./admin-api. derived automatically)'),
            # route53-acm 은 domain.name 필수 — 빈값이면 저장 시 SchemaError 로
            # 답변 전체가 날아간다(env 이름과 같은 즉시검증).
            validate=lambda t: bool(t.strip()) or tr('route53-acm 은 도메인이 필수입니다', 'route53-acm requires a domain.'),
            default=str(_g(ex, "domain", "name"))).ask())
        # eks 도 zone_id 가 있어야 ACM 검증 CNAME/호스트 레코드 자동화가 돈다 —
        # ecs 전용으로 물으면 eks 경로는 기존 zone_id 가 "" 로 덮여 DNS 자동화가 죽는다
        zone_id = _unwrap(questionary.text(
            tr('Route53 hosted zone ID (예: Z0123456ABCD)', 'Route53 hosted zone ID (e.g. Z0123456ABCD)'),
            default=str(_g(ex, "domain", "zone_id"))).ask())
    else:
        # domain.name 은 acm 이 아니어도 쓰인다 — selfsigned-temp 의 ingress
        # 호스트 유도·mode none 에서 domain.hosts 앵커. 모드만 바꾼 configure 가
        # 선언된 도메인을 지우지 않게 묻지 않는 모드에서도 보존한다.
        domain_name = str(_g(ex, "domain", "name") or "")
        zone_id = str(_g(ex, "domain", "zone_id") or "")

    prev_notif = _gd(ex, "features", "notifications")
    notif_choices = [Choice(tr('mock — 발송 안 함(기본)', 'mock — no emails sent (default)'), "mock"),
                     Choice("ses — Amazon SES", "ses"),
                     Choice(tr('smtp — 외부 SMTP', 'smtp — External SMTP'), "smtp"),
                     Choice(tr('internal_api — 사내 메일 API', 'internal_api — Internal mail API'), "internal_api")]
    notif = _unwrap(questionary.select(
        tr('알림 provider', 'Notification provider'), choices=notif_choices,
        default=_default_in(prev_notif.get("provider"), notif_choices,
                            "mock")).ask())
    notif_extra = {}
    if notif == "ses":
        notif_extra["ses_from"] = _unwrap(questionary.text(
            tr('SES 발신 주소', 'SES sending address'), default=str(prev_notif.get("ses_from", ""))).ask())
    elif notif == "smtp":
        notif_extra["smtp_host"] = _unwrap(questionary.text(
            tr('SMTP 호스트', 'SMTP host'), default=str(prev_notif.get("smtp_host", ""))).ask())
        notif_extra["smtp_from"] = _unwrap(questionary.text(
            tr('발신 주소', 'From address'), default=str(prev_notif.get("smtp_from", ""))).ask())
        # 인증 Secret 은 백엔드별 취급이 달라(eks: k8s Secret 이름) 질문하지 않고 보존
        if prev_notif.get("smtp_credentials_secret"):
            notif_extra["smtp_credentials_secret"] = prev_notif["smtp_credentials_secret"]
    elif notif == "internal_api":
        notif_extra["internal_api_url"] = _unwrap(questionary.text(
            tr('사내 메일 API URL', 'In-house mail API URL'),
            default=str(prev_notif.get("internal_api_url", ""))).ask())
        notif_extra["internal_api_from"] = _unwrap(questionary.text(
            tr('발신 주소 (비우면 차트 기본)', 'From address (empty = chart default)'),
            default=str(prev_notif.get("internal_api_from", ""))).ask())
    # 질문하지 않는 알림 필드(smtp_port, sender_name 등)는 기존 값을 보존 —
    # configure 한 번에 수동 편집값이 조용히 사라지는 걸 막는다 (oidc 와 같은 규칙)
    for k, v in prev_notif.items():
        if k != "provider" and k not in notif_extra:
            notif_extra[k] = v

    prev_feat = _gd(ex, "features")
    feat_choices = [
        Choice(tr('web_search — AgentCore 웹검색 (us-east-1, apply 시 자동 프로비저닝)', 'web_search — AgentCore web search (us-east-1, auto-provisioned on apply)'), "web_search",
               checked=bool(prev_feat.get("web_search"))),
        Choice(tr('body_logging — 요청 본문 S3 로깅', 'body_logging — S3 logging of request body'), "body_logging",
               checked=bool(prev_feat.get("body_logging"))),
        Choice(tr('pricing_lambda — LiteLLM 단가 조회 Lambda (ecs/eks)', 'pricing_lambda — LiteLLM pricing lookup Lambda (ecs/eks)'), "pricing_lambda",
               checked=bool(prev_feat.get("pricing_lambda"))),
        Choice("observability — OTel/Prometheus/Grafana (compose)", "observability",
               checked=bool(prev_feat.get("observability"))),
    ]
    if target != "compose":
        # bi_insight 는 compose 에서 스키마 하드에러 — 제안 자체를 하지 않는다
        # (체크하면 wizard 완료 후 validation 실패로 답변 전부 유실)
        feat_choices.insert(2, Choice(
            tr('bi_insight — BI 어시스턴트 (AgentCore Runtime)', 'bi_insight — BI Assistant (AgentCore Runtime)'), "bi_insight",
            checked=bool(prev_feat.get("bi_insight"))))
    features = _unwrap(questionary.checkbox(
        tr('추가 기능 (기본 전부 off)', 'Additional features (all off by default)'), choices=feat_choices).ask())

    prev_oidc = _gd(ex, "oidc")
    oidc = {}
    oidc_on = False
    sel = ""
    # 배포가 만드는 Cognito 가 OIDC 소스인 경로(eks/ecs)에서는 issuer/client/
    # URL 을 묻는 게 오히려 오도 — 외부 IdP 를 쓸 때만 필요한 값이다.
    _OIDC_IDP_KEYS = ("issuer_url", "client_id", "authorize_url", "token_url",
                      "client_secret", "audience")
    if target == "ecs":
        # ecs 는 render 가 IdP 키를 아예 읽지 않는다(terraform Cognito 출력이
        # OIDC 소스) — 보조 필드만 보존하고 들어간 IdP 값은 제거한다.
        dropped = sorted(k for k in _OIDC_IDP_KEYS if prev_oidc.get(k))
        if dropped:
            console.print(tr('[yellow]ⓘ ecs 는 OIDC 엔드포인트를 배포가 자동 관리합니다 — {0} 은(는) 무시되므로 제거합니다[/yellow]', '[yellow]ⓘ On ecs the deployment manages OIDC endpoints automatically — {0} is ignored and will be removed[/yellow]', ', '.join(dropped)))
        oidc = {k: v for k, v in prev_oidc.items()
                if k not in _OIDC_IDP_KEYS and v}
    elif target == "eks":
        # eks 도 배포가 Cognito 생성 + apply 가 output 으로 자동 배선 — 기본은
        # 비워두는 게 맞다. 단 hosted UI 콜백은 https 전용이라 domain.name 필요.
        sel = _unwrap(questionary.select(
            tr('OIDC 로그인 방식', 'OIDC login method'),
            choices=[
                Choice(tr('배포가 Cognito 생성 — apply 시 자동 배선 (권장)', 'The deployment creates Cognito — wired automatically on apply (recommended)'), "auto"),
                Choice(tr('외부 OIDC IdP 연결 — issuer/client 수동 입력', 'External OIDC IdP connection — manually enter issuer/client'), "ext"),
                Choice(tr('OIDC 없음 — dev_login 경로만', 'No OIDC — only the dev_login path'), "none"),
            ],
            default=("ext" if prev_oidc.get("issuer_url")
                     else ("auto" if domain_name else "none"))).ask())
        if sel == "auto":
            if not domain_name:
                console.print(tr('[yellow]⚠ Cognito hosted UI 콜백은 https 전용이라 domain.name 없이는 OIDC 가 배선되지 않습니다 — dev_login 경로로 진행됩니다[/yellow]', '[yellow]⚠ Cognito hosted UI callbacks are https-only, so OIDC is not wired without domain.name — continuing with the dev_login path[/yellow]'))
            dropped = sorted(k for k in _OIDC_IDP_KEYS if prev_oidc.get(k))
            if dropped:
                console.print(tr('[yellow]ⓘ 외부 IdP 필드 {0} 제거 — 배포가 Cognito 를 자동 배선합니다[/yellow]', '[yellow]ⓘ Removing external IdP field {0} — the deployment wires Cognito automatically[/yellow]', ', '.join(dropped)))
            oidc = {k: v for k, v in prev_oidc.items()
                    if k not in _OIDC_IDP_KEYS and v}
        elif sel == "ext":
            oidc_on = True
        # none — oidc={} → 아래 제거확인 흐름으로
    else:  # compose — IdP 를 아무것도 만들지 않는다
        oidc_on = _unwrap(confirm_yes_no(questionary,
            tr('외부 OIDC IdP 가 있습니까? (없으면 No — 다음 질문에서 dev_login 여부를 묻습니다)', 'Do you have an external OIDC IdP? (If not, answer No — the next question asks about dev_login)'),
            default=bool(prev_oidc)).ask())
    # ecs 스트립과 eks-auto 는 선택 자체가 IdP 제거 동의 — 이중 확인 생략
    if (not oidc_on and prev_oidc and not oidc
            and target != "ecs" and sel != "auto"):
        if not _unwrap(confirm_yes_no(questionary,
                tr('기존 OIDC 설정이 있습니다 — 제거합니까?', 'An OIDC configuration already exists — remove it?'), default=False).ask()):
            oidc_on = True
            oidc = dict(prev_oidc)
    if oidc_on and not oidc:
        oidc["issuer_url"] = _unwrap(questionary.text(
            "OIDC issuer URL", default=str(prev_oidc.get("issuer_url", ""))).ask())
        oidc["client_id"] = _unwrap(questionary.text(
            "OIDC client id (admin-ui SSO)", default=str(prev_oidc.get("client_id", ""))).ask())
        oidc["authorize_url"] = _unwrap(questionary.text(
            "authorize URL", default=str(prev_oidc.get("authorize_url", ""))).ask())
        oidc["token_url"] = _unwrap(questionary.text(
            "token URL", default=str(prev_oidc.get("token_url", ""))).ask())
        # 질문하지 않는 OIDC 필드는 기존 값을 보존 — configure 한 번에
        # required_group/audience/client_secret 가 조용히 사라지는 걸 막는다
        for k in ("audience", "client_secret", "required_group", "provider_name",
                  "vk_ttl_hours", "groups_claim", "group_prefix",
                  "reject_unmatched_groups", "admin_groups", "admin_emails"):
            if prev_oidc.get(k) and k not in oidc:
                oidc[k] = prev_oidc[k]
        vk_ttl = _unwrap(questionary.text(
            tr('VK 수명(시간) — 비우면 차트 기본(1시간)', 'VK lifetime (hours) — leave empty for the chart default (1 hour)'),
            default=str(prev_oidc.get("vk_ttl_hours", ""))).ask())
        if vk_ttl:
            try:
                oidc["vk_ttl_hours"] = int(vk_ttl)
            except ValueError:
                console.print(tr('[yellow]vk_ttl_hours 가 숫자가 아닙니다 — 기존 값 유지', '[yellow]vk_ttl_hours is not a number — keeping the existing value'))
        grp_prefix = _unwrap(questionary.text(
            tr('그룹 prefix — <prefix><dept>_<team> 으로 부서/팀 파싱 (비우면 차트 기본 Claude_)', 'Group prefix — parse department/team as <prefix><dept>_<team> (if left blank, chart defaults to Claude_)'),
            default=str(prev_oidc.get("group_prefix", ""))).ask())
        if grp_prefix:
            oidc["group_prefix"] = grp_prefix
        admin_groups = _unwrap(questionary.text(
            tr('ADMIN 역할 부여 그룹 (쉼표 구분, 예: ClaudeAdmin — 비우면 없음)', 'Groups granted the ADMIN role (comma-separated, e.g. ClaudeAdmin — empty for none)'),
            default=",".join(str(x) for x in _gl(prev_oidc, "admin_groups"))).ask())
        if admin_groups:
            oidc["admin_groups"] = [g.strip()
                                    for g in admin_groups.split(",") if g.strip()]
        admin_emails = _unwrap(questionary.text(
            tr('ADMIN 이메일 (쉼표 구분 — 비우면 없음)', 'ADMIN emails (comma-separated — empty for none)'),
            default=",".join(str(x) for x in _gl(prev_oidc, "admin_emails"))).ask())
        if admin_emails:
            oidc["admin_emails"] = [e.strip()
                                    for e in admin_emails.split(",") if e.strip()]

    # 로그인 경로가 실제로 비는 경우만 dev_login 을 묻는다 — 인증 경로는
    # "외부 IdP issuer 가 입력됨" 또는 "배포가 Cognito 를 배선할 조합"
    # (ecs 항상, eks auto+domain). IdP 가 있다고 답하고 issuer 를 비운 경우는
    # 경로가 없는 것으로 판정 — schema 의 oidc.enabled 도 issuer 유무로 결정된다.
    has_auth_path = (bool(oidc.get("issuer_url")) or target == "ecs"
                     or (target == "eks" and sel == "auto" and domain_name))
    needs_login_path = target != "ecs" and not has_auth_path
    dev_login = bool(prev_feat.get("dev_login"))
    dev_login_set = needs_login_path
    if needs_login_path:
        dev_login = _unwrap(confirm_yes_no(questionary,
            tr('외부 로그인 경로가 없습니다 — features.dev_login 을 켭니까? (무인증 ADMIN 토큰 — 평가 전용, allowed_cidrs/SSH 터널로 제한 필수)', 'No external login path — enable features.dev_login? (unauthenticated ADMIN token — evaluation only; must be restricted with allowed_cidrs/SSH tunnel)'),
            default=dev_login).ask())
    elif dev_login and not oidc.get("issuer_url"):
        # Cognito 자동 배선(eks auto+domain / ecs)은 render 시점에 yaml 에
        # oidc 가 없어 oidc.enabled=false — 이전 dev_login:true 가 그대로
        # DEV_LOGIN_ENABLED=true 를 켜 무인증 ADMIN 경로가 잔존한다. 인증 경로가
        # 생겼으므로 명시 해제. yaml 에 issuer 가 있는 외부 IdP 경로는 render 가
        # dev_login 을 게이트하므로 보존해도 안전(SSO+dev fallback 의도 허용).
        console.print(tr('[yellow]ⓘ 인증 로그인 경로가 설정되어 이전 features.dev_login 을 끕니다 — 필요하면 yaml 에 다시 선언하세요[/yellow]', '[yellow]ⓘ A login path is now configured, so the old features.dev_login is turned off — declare it again in yaml if needed[/yellow]'))
        dev_login = False
        dev_login_set = True

    images = {}
    if target in ("ecs", "eks"):
        # target 이 바뀌면 이전 backend 의 이미지/tfstate 는 프리필하지 않는다
        prev_img = _gd(ex, "images") if same_target else {}
        images["registry"] = _unwrap(questionary.text(
            tr('외부 이미지 registry (비우면 ECR 자동 추론)', 'External image registry (empty = infer ECR automatically)'),
            default=str(prev_img.get("registry", ""))).ask())
        images["tag"] = _unwrap(questionary.text(
            tr('이미지 태그 (명시적 핀 필수)', 'Image tag (explicit pin required)'),
            default=str(prev_img.get("tag", ""))).ask())
        # 서비스별 tags 맵은 질문으로 다루지 않는다 — configure 재실행 시
        # 이전 값을 보존한다 (US-19 같은 멀티태그 릴리스가 지워지지 않게).
        # eks 전용 키 — ecs yaml 에 수작업으로 섞여 있어도 담으면 스키마 거부.
        if target == "eks" and prev_img.get("tags"):
            images["tags"] = prev_img["tags"]
    elif _gd(ex, "images"):
        # compose 도 images.registry/tag 의 prebuilt 핀을 지원한다 — 질문은
        # 안 하지만 선언된 값을 통째로 버리면 다음 render 가 소스빌드로 바뀐다.
        # images.tags(서비스별 맵)은 eks 전용 — 통째 복사하면 스키마 거부로
        # wizard 저장이 불가해지므로 compose 유효 키만 가져온다.
        images = {k: v for k, v in _gd(ex, "images").items()
                  if k in ("registry", "tag")}

    deploy_extra = {}
    if target in ("ecs", "eks"):
        prev_dep = _gd(ex, "deploy") if same_target else {}
        deploy_extra["tfstate_bucket"] = _unwrap(questionary.text(
            tr('Terraform state S3 bucket (비우면 llm-gateway-tfstate-<account>)', 'Terraform state S3 bucket (llm-gateway-tfstate-<account> if empty)'),
            default=str(prev_dep.get("tfstate_bucket", ""))).ask())
        deploy_extra["tfstate_table"] = _unwrap(questionary.text(
            tr('Terraform lock DynamoDB table (없으면 비움)', 'Terraform lock DynamoDB table (leave empty if none)'),
            default=str(prev_dep.get("tfstate_table", ""))).ask())
        if target == "eks":
            # release/namespace/tf_env_dir 는 eks 전용 — ecs 전환 시 죽은
            # 키를 문서에 심지 않는다
            deploy_extra["release"] = prev_dep.get("release") or "llm-gateway"
            deploy_extra["namespace"] = prev_dep.get("namespace") or "llm-gateway"
            deploy_extra["tf_env_dir"] = prev_dep.get("tf_env_dir") or ""
        # capacity_tier 는 ecs/eks 양쪽이 소비한다 — target 전환(eks↔ecs)으로
        # prev_dep 가 비어도 살려야 다음 apply 가 조용히 축소되지 않는다
        if not same_target and _gd(ex, "deploy").get("capacity_tier"):
            deploy_extra["capacity_tier"] = _gd(ex, "deploy")["capacity_tier"]
        # 질문하지 않는 deploy 필드는 전부 보존 — sizing 만 살리면
        # capacity_tier 같은 선언이 지워져 다음 apply 가 조용히 축소한다
        for k, v in prev_dep.items():
            if k not in ("target", "size_tier", "tfstate_bucket", "tfstate_table",
                         "release", "namespace", "tf_env_dir"):
                deploy_extra[k] = v
        if target != "eks":
            # 수동 선언 등으로 eks 전용 키가 섞여 있으면 ecs 문서에 옮기지 않는다
            for k in ("release", "namespace", "tf_env_dir"):
                deploy_extra.pop(k, None)

    prev_cidrs = _gl(ex, "network", "allowed_cidrs")
    allowed = _unwrap(questionary.text(
        tr('접근 허용 CIDR (쉼표, 비우면 전체 허용 — 경고 대상)', 'Allowed CIDRs (comma-separated; empty allows all — triggers a warning)'),
        default=",".join(str(c) for c in prev_cidrs)).ask())
    admin_internal = bool(_g(ex, "network", "admin_internal"))
    if target == "eks":
        admin_internal = _unwrap(confirm_yes_no(questionary,
            tr('admin 콘솔(admin-ui/admin-api)만 internal ALB 로 내립니까? (gateway 는 public 유지 — S2S VPN/사내망 전제)', 'Move only the admin console (admin-ui/admin-api) to an internal ALB? (gateway stays public — assumes S2S VPN/corporate network)'),
            default=admin_internal).ask())

    # infra.* 는 블록 통째 보존이 원칙 (bootstrap wizard 가 기록한 azs/cognito/
    # bedrock 등). ecs 경로에만 DB/캐시 크기 고급 분기를 연다 — 나머지 target
    # 에서는 기존 선언을 그대로 둔다(schema 가 ecs 전용을 강제).
    # infra.db/infra.cache 는 ecs 전용 — ecs→eks/compose 전환에서 통째 복사하면
    # 스키마 하드에러로 wizard 저장이 불가해진다.
    infra_doc = {k: v for k, v in _gd(ex, "infra").items()
                 if target == "ecs" or k not in ("db", "cache")}
    if target == "ecs":
        prev_db = infra_doc.get("db") or {}
        prev_cache = infra_doc.get("cache") or {}
        t = tiers.preset(size_tier)
        adv = _unwrap(confirm_yes_no(questionary,
            tr('DB/캐시 크기를 직접 정하시겠습니까? (기본: 티어 {0} 프리셋 — Aurora {1} {2}, cache {3})', 'Set the DB/cache size yourself? (default: tier {0} preset — Aurora {1} {2}, cache {3})', size_tier, t.db_mode, t.db_spec, t.cache_mode),
            default=bool(prev_db or prev_cache)).ask())
        if adv:
            db_choices = [Choice(tr('serverless — Aurora Serverless v2 (ACU 자동 스케일)', 'serverless — Aurora Serverless v2 (ACU autoscale)'),
                                 "serverless"),
                          Choice(tr('provisioned — 고정 인스턴스', 'provisioned — Fixed instance'), "provisioned")]
            db_mode = _unwrap(questionary.select(
                tr('DB 모드', 'DB mode'), choices=db_choices,
                default=_default_in(
                    prev_db.get("mode"), db_choices,
                    "serverless" if t.db_mode == "rds-serverless"
                    else "provisioned")).ask())
            db_doc: dict = {"mode": db_mode}
            if db_mode == "serverless":
                lo = _unwrap(questionary.text(
                    tr('serverless min ACU (비용 하한 — 0.5 단위, 0=일시정지)', 'serverless min ACU (cost floor — in 0.5 steps, 0 = auto-pause)'),
                    default=str(prev_db.get("min_acu", t.db_spec.get("min_acu", 0.5)))).ask())
                hi = _unwrap(questionary.text(
                    tr('serverless max ACU (스케일 천장 — DB 커넥션 한도와 연동)', 'serverless max ACU (scale ceiling — linked to DB connection limit)'),
                    default=str(prev_db.get("max_acu", t.db_spec.get("max_acu", 4.0)))).ask())
                try:
                    db_doc["min_acu"] = float(lo)
                    db_doc["max_acu"] = float(hi)
                except ValueError:
                    console.print(tr('[yellow]ACU 가 숫자가 아닙니다 — 기존 값 유지', '[yellow]ACU is not a number — keeping the existing value'))
                    db_doc.update({k: v for k, v in prev_db.items()
                                   if k in ("min_acu", "max_acu")})
            else:
                db_doc["instance_class"] = _unwrap(questionary.text(
                    tr('DB 인스턴스 클래스', 'DB instance class'),
                    default=str(prev_db.get("instance_class") or "db.r7g.large")).ask())
            # engine_version 은 기존 env 에서 사실상 필수 핀 — 재구성하는
            # db_doc 에 싣지 않으면 다음 plan 부터 family drift 가 뜬다
            if prev_db.get("engine_version"):
                db_doc["engine_version"] = prev_db["engine_version"]
            infra_doc["db"] = db_doc

            cache_choices = [Choice(tr('single — 단일 노드 (최소 비용)', 'single — Single node (minimum cost)'), "single"),
                             Choice(tr('replicated — replica 1대 failover', 'replicated — one replica for failover'), "replicated"),
                             Choice("cluster — cluster mode", "cluster")]
            cache_mode = _unwrap(questionary.select(
                tr('ElastiCache 토폴로지', 'ElastiCache topology'), choices=cache_choices,
                default=_default_in(
                    prev_cache.get("mode"), cache_choices,
                    "single" if t.cache_mode == "elasticache-single"
                    else "replicated")).ask())
            cache_doc: dict = {
                "mode": cache_mode,
                "node_type": _unwrap(questionary.text(
                    "ElastiCache node type",
                    default=str(prev_cache.get("node_type")
                                or t.cache_spec.get("node_type", "cache.t4g.small"))).ask()),
            }
            # 토폴로지는 mode 와 맞는 키만 — mode 전환 시 이전 mode 의 값을
            # 남기면 terraform 에서 조용히 무시되므로 다시 묻는다
            if cache_mode == "cluster":
                ng = _unwrap(questionary.text(
                    tr('cluster 샤드 수 (num_node_groups, 1~90 — 용량·비용 배수)', 'Number of cluster shards (num_node_groups, 1~90 — capacity/cost multiplier)'),
                    default=str(prev_cache.get(
                        "num_node_groups", 3))).ask())
                rp = _unwrap(questionary.text(
                    tr('샤드당 replica 수 (1~5, 2=zero-redundancy 제거)', 'Number of replicas per shard (1~5, 2=zero-redundancy removed)'),
                    default=str(prev_cache.get(
                        "replicas_per_node_group", 1))).ask())
                try:
                    cache_doc["num_node_groups"] = int(ng)
                    cache_doc["replicas_per_node_group"] = int(rp)
                except ValueError:
                    console.print(tr('[yellow]정수가 아닙니다 — 기존 값 유지', '[yellow]Not an integer — keeping the existing value'))
                    for k in ("num_node_groups", "replicas_per_node_group"):
                        if prev_cache.get(k) is not None:
                            cache_doc[k] = prev_cache[k]
            else:
                nc = _unwrap(questionary.text(
                    tr('노드 수 (single=1, replicated=2 이상 — primary+replica)', 'Number of nodes (single=1, replicated=2 or more — primary+replica)'),
                    default=str(prev_cache.get(
                        "num_clusters", 2 if cache_mode == "replicated" else 1))).ask())
                try:
                    cache_doc["num_clusters"] = int(nc)
                except ValueError:
                    console.print(tr('[yellow]정수가 아닙니다 — 기존 값 유지', '[yellow]Not an integer — keeping the existing value'))
                    if prev_cache.get("num_clusters") is not None:
                        cache_doc["num_clusters"] = prev_cache["num_clusters"]
            infra_doc["cache"] = cache_doc
        else:
            # 고급 분기를 끈 경우에도 기존 선언은 지우지 않는다 — 명시적 제거만
            if (prev_db or prev_cache) and _unwrap(confirm_yes_no(questionary,
                    tr('기존 infra.db/infra.cache 선언이 있습니다 — 제거합니까?', 'Existing infra.db/infra.cache declarations found — remove them?'),
                    default=False).ask()):
                infra_doc.pop("db", None)
                infra_doc.pop("cache", None)

    prev_aws = _gd(ex, "aws")
    doc = {
        "version": 1,
        "env": env,
        "aws": {"region": region,
                # account_id 는 tfstate 추론에 쓰인다 — 기존 값 보존, 없으면
                # ecs/eks 경로에서 aws sts 로 자동 조회 (없으면 비워두고
                # backend.hcl 이 placeholder + 경고를 낸다)
                **({"account_id": _aws_account_id(str(_g(ex, "aws", "account_id")))}
                   if (_g(ex, "aws", "account_id") or target in ("ecs", "eks")) else {}),
                # 질문하지 않는 aws 필드(allowed_roles 등 — 비면 로그인 전량
                # 403 인 fail-closed 키)는 보존 — configure 가 조용히 지우면
                # 다음 apply 가 잠금 상태를 만든다
                **{k: v for k, v in prev_aws.items()
                   if k not in ("region", "account_id")}},
        "deploy": {"target": target, "size_tier": size_tier, **deploy_extra},
        "network": {"mode": _g(ex, "network", "mode") or "public",
                    "allowed_cidrs": [c.strip() for c in allowed.split(",") if c.strip()],
                    "admin_internal": admin_internal,
                    # ports 는 질문이 다루지 않는 선언 키 — 보존 못하면 다음
                    # configure 가 기본 포트로 되돌린다
                    **({"ports": _gd(ex, "network", "ports")}
                       if _gd(ex, "network", "ports") else {})},
        # hosts 는 질문이 다루지 않는 선언 키 — 보존 못하면 재 configure 가
        # 파생 호스트로 되돌려 live URL 을 바꾼다 (이전 yaml 값 유지).
        "domain": {"mode": domain_mode, "name": domain_name, "zone_id": zone_id,
                   **({"hosts": _gd(ex, "domain", "hosts")}
                      if _gd(ex, "domain", "hosts") else {})},
        "features": {
            "notifications": {"provider": notif, **notif_extra},
            "web_search": "web_search" in features,
            # 체크 해제는 "관리 안 함"이지 "끄기"가 아니다 — eks managed overlay 는
            # false 를 적용하지 않으므로 명시 false 를 쓰면 경고만 나고 아무것도
            # 안 바뀐다. 선택됐을 때만 키를 쓴다 (tri-state 유지).
            **({"body_logging": True} if "body_logging" in features else {}),
            "bi_insight": "bi_insight" in features,
            "pricing_lambda": "pricing_lambda" in features,
            "observability": "observability" in features,
            # 체크박스가 다루지 않는 플래그(향후 추가 플래그)는 보존 —
            # configure 가 수동 선언을 조용히 지우는 걸 막는다
            **{k: v for k, v in prev_feat.items()
               if k not in ("notifications", "web_search", "body_logging",
                            "bi_insight", "pricing_lambda", "observability")},
            # dev_login 은 위에서 명시 처리했을 때만 덮어쓴다 — 질문/정리가
            # 안 돌았으면 이전 선언을 보존, No/강제해제면 false 를 명시해 끈다
            **({"dev_login": dev_login} if dev_login_set else {}),
        },
        "clients": _gd(ex, "clients") or {"models_profile": "global"},
    }
    if infra_doc:
        doc["infra"] = infra_doc
    if oidc:
        doc["oidc"] = oidc
    if images:
        doc["images"] = images
    return doc


def _write_config(out_path: Path, doc: dict) -> int:
    try:
        cfg = schema.from_dict(doc)
    except schema.SchemaError as exc:
        console.print(tr('[red]입력 조합이 유효하지 않습니다:\n{0}', '[red]Input combination is invalid:\n{0}', exc))
        return 1
    out_path.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write(
        out_path,
        "# gateway.yaml — 이 배포의 source of truth.\n"
        "# 변경 → `deploy configure`(대화형) 또는 직접 편집 → render → apply.\n"
        + yaml.safe_dump(doc, sort_keys=False, allow_unicode=True))
    out_path.chmod(0o600)  # oidc.client_secret 등이 들어갈 수 있어 소유자 전용
    console.print(tr('[green]저장: {0}', '[green]Saved: {0}', out_path))
    for w in cfg.warnings():
        console.print(f"[yellow]⚠ {w}")
    return 0


def cmd_init(args) -> int:
    out_path = Path(args.out) if args.out else DEFAULT_CONFIG
    if out_path.exists() and not args.force:
        console.print(tr('[yellow]{0} 가 이미 있습니다 — 덮어쓰려면 --force 를 붙이세요.', '[yellow]{0} already exists — add --force to overwrite it.', out_path))
        return 1
    console.print(Panel(tr('LLM Gateway 배포 설정 마법사 — 답하면 gateway.yaml 을 만듭니다', 'LLM Gateway deployment setup wizard — answer the questions to create gateway.yaml')))
    doc = _collect_doc()
    if _write_config(out_path, doc):
        return 1
    console.print(tr('다음: [bold]{0} render --config {1}', 'Next: [bold]{0} render --config {1}', _deploy_sh(), _disp_path(out_path)))
    return 0


def cmd_configure(args) -> int:
    """기존 gateway.yaml 을 기본값으로 다시 물어보고, 원하면 바로 배포까지."""
    questionary = _questionary()
    src_path = Path(args.config)  # 기본값 소스 — 사용자가 지명한 파일
    cfg_path = src_path           # 출력 경로 — 캡처본이면 DEFAULT_CONFIG 로 돌린다
    if cfg_path.name.startswith("gateway.captured-"):
        console.print(tr('[yellow]{0} 은 캡처 산출물입니다 — 검토본을 보존하기 위해 {1} 에 씁니다', '[yellow]{0} is a capture output — writing to {1} to preserve the review copy', cfg_path.name, DEFAULT_CONFIG))
        cfg_path = DEFAULT_CONFIG

    def _read_doc(p: Path) -> dict:
        try:
            doc = yaml.safe_load(p.read_text())
        except yaml.YAMLError as exc:
            raise schema.SchemaError(tr('{0} 의 YAML이 유효하지 않습니다: {1}', 'YAML for {0} is invalid: {1}', p, exc))
        except UnicodeDecodeError as exc:
            raise schema.SchemaError(tr('{0} 가 UTF-8 텍스트가 아닙니다: {1}', '{0} is not UTF-8 text: {1}', p, exc))
        if doc is None:
            return {}
        if not isinstance(doc, dict):
            raise schema.SchemaError(tr('{0} 가 매핑 문서가 아닙니다', '{0} is not a mapping document', p))
        return doc

    existing: dict = {}
    if src_path.exists():
        # 지명한 파일이 캡처본이어도 기본값은 그 파일에서 읽는다 — 출력 경로만
        # 리다이렉트하고 소스를 DEFAULT_CONFIG 로 바꾸면 다른 env 의 값이
        # 미리 채워져 잘못된 env 설정이 gateway.yaml 에 쓰인다
        existing = _read_doc(src_path)
        if src_path != cfg_path:
            console.print(Panel(
                tr('{0} 를 기본값으로 설정 — 결과는 {1} 에 저장됩니다', 'Using {0} as defaults — the result is saved to {1}', src_path, cfg_path)))
        else:
            console.print(Panel(
                tr('{0} 를 기본값으로 다시 설정합니다 — Enter 는 현재 값 유지', 'Reconfiguring with {0} as defaults — press Enter to keep the current value', cfg_path)))
    elif cfg_path.exists():
        existing = _read_doc(cfg_path)
        console.print(Panel(
            tr('{0} 를 기본값으로 다시 설정합니다 — Enter 는 현재 값 유지', 'Reconfiguring with {0} as defaults — press Enter to keep the current value', cfg_path)))
    else:
        captured = sorted(cfg_path.parent.glob("gateway.captured-*.yaml"))
        if captured:
            if len(captured) > 1:
                # 여러 env 의 캡처본이 있으면 알파벳 첫 번째가 아닐 수 있다 —
                # 어느 env 를 골랐는지 명시하고 --config 로 바로 지정하도록 안내
                console.print(tr('[yellow]캡처본이 {0}개 있습니다: ', '[yellow]Found {0} captures: ', len(captured))
                              + ", ".join(c.name for c in captured))
            console.print(tr('[yellow]{0} 없음 — 캡처본 {1} 을 기본값으로 씁니다 (다른 env 면 --config <파일> 로 지정)', '[yellow]{0} is missing — using capture {1} as defaults (for another env, pass --config <file>)', cfg_path, captured[0].name))
            existing = _read_doc(captured[0])
        else:
            console.print(tr('[yellow]{0} 없음 — 새로 만듭니다 (init 과 동일)', '[yellow]{0} is missing — creating a new one (same as init)', cfg_path))

    doc = _collect_doc(existing)
    if _write_config(cfg_path, doc):
        return 1

    # 마지막에 배포까지 — 확인 게이트는 그대로 (plan 출력 후 y)
    if args.no_apply:
        console.print(tr('다음: [bold]{0} render --config {1}', 'Next: [bold]{0} render --config {1}', _deploy_sh(), _disp_path(cfg_path)))
        return 0
    go = _unwrap(confirm_yes_no(questionary,
        tr('지금 배포 절차를 진행합니까? (render → plan 미리보기 → 확인 → apply)', 'Run the deployment now? (render → plan preview → confirm → apply)'),
        default=True).ask())
    if not go:
        console.print(tr('나중에: [bold]./deploy apply --config {0}', 'Later: [bold]./deploy apply --config {0}', cfg_path))
        return 0
    import types
    apply_args = types.SimpleNamespace(config=str(cfg_path), build=False,
                                       plan=False, yes=False,
                                       context=getattr(args, "context", "") or "")
    return cmd_apply(apply_args)


def cmd_validate(args) -> int:
    try:
        cfg = _load_config(args)
    except schema.SchemaError as exc:
        console.print(tr('[red]gateway.yaml 오류:\n{0}', '[red]gateway.yaml error:\n{0}', exc))
        return 1
    console.print(tr('[green]스키마 유효', '[green]Schema valid'))
    for w in cfg.warnings():
        console.print(f"[yellow]⚠ {w}")
    t = tiers.preset(cfg.deploy.size_tier)
    table = Table(title=f"{cfg.env} — {t.label}")
    table.add_column(tr('항목', 'Item')); table.add_column(tr('값', 'Value'))
    table.add_row("target / tier", f"{cfg.deploy.target} / {cfg.deploy.size_tier}")
    table.add_row("users", t.users)
    if cfg.deploy.target == "ecs":
        # infra.db/infra.cache override 가 반영된 실효 spec — tier 기본과
        # 다르면 그 사실을 표시한다
        db, cache = tiers.effective_db_spec(cfg), tiers.effective_cache_spec(cfg)
        # override 라벨은 infra.db 를 선언했을 때만 의미가 있다 — 미선언 시
        # effective 가 provisioned 기본 클래스를 채워 spec 비교가 항상 true
        # 가 돼 'override' 라벨이 상시로 뜬다
        db_over = bool(getattr(cfg.infra, "db", None)) and (
            db["mode"] != ("serverless" if t.db_mode == "rds-serverless"
                           else "provisioned")
            or db["min_acu"] != t.db_spec.get("min_acu")
            or db["max_acu"] != t.db_spec.get("max_acu")
            or db["instance_class"] != t.db_spec.get("instance_class", ""))
        table.add_row(tr('db (실효)', 'db (effective)'), f"{db['mode']} {db}"
                                  + ("  [infra.db override]" if db_over else ""))
        _ctopo = (f"{cache['num_node_groups']}sh×"
                  f"{1 + cache['replicas_per_node_group']}nodes"
                  if cache["mode"] == "cluster"
                  else f"{cache['num_clusters']}node")
        table.add_row(tr('cache (실효)', 'cache (effective)'),
                      f"{cache['mode']} {cache['node_type']} {_ctopo}")
    else:
        table.add_row("db", f"{t.db_mode} {t.db_spec}")
        table.add_row("cache", f"{t.cache_mode} {t.cache_spec}")
    table.add_row("ha", t.ha)
    table.add_row("monthly(est)", t.monthly_cost_usd)
    console.print(table)
    return 0


def cmd_render(args) -> int:
    try:
        cfg = _load_config(args)
    except schema.SchemaError as exc:
        console.print(tr('[red]gateway.yaml 오류:\n{0}', '[red]gateway.yaml error:\n{0}', exc))
        return 1
    for w in cfg.warnings():
        console.print(f"[yellow]⚠ {w}")

    if cfg.deploy.target == "compose":
        out = GEN_ROOT / cfg.env
        res = compose_render.render(cfg, out)
        console.print(tr('[green]생성 완료 ({0}):', '[green]Created ({0}):', out))
        for f in res["files"]:
            console.print(f"  {f}")
        if res["filled"]:
            console.print(tr('  [cyan]새로 생성된 시크릿: {0}', '  [cyan]Newly created secret: {0}', ', '.join(res['filled'])))
        if res.get("updated"):
            console.print(tr('  [cyan]선언에 맞게 갱신됨: {0}', '  [cyan]Updated to match declaration: {0}', ', '.join(res['updated'])))
        if res["preserved"]:
            console.print(tr('  [yellow]기존 시크릿 유지 — 선언값과 달라 적용하지 않았습니다. 이 시크릿을 바꾸면 기존 데이터나 발급된 키가 깨질 수 있으니 교체 절차로만 바꾸세요: {0}', '  [yellow]Existing secret kept: the declared value differs and was NOT applied. Changing this secret can break existing data or issued keys; rotate it only through the rotation procedure: {0}', ', '.join(res['preserved'])))
        for n in res.get("notes", []):
            console.print(f"  [yellow]ⓘ {n}")
        _conflicts = _compose_port_conflicts(cfg)
        if _conflicts:
            console.print(tr('  [yellow]⚠ 이 호스트에서 이미 사용 중인 포트: {0} — 실제 기동 호스트라면 gateway.yaml 의 network.ports 를 바꾸세요', '  [yellow]⚠ Ports already in use on this host: {0} — if this is the host that will run the stack, change network.ports in gateway.yaml', ', '.join(_conflicts)))
        # 붙여넣기용 — 절대경로 전체를 찍으면 터미널 폭에서 줄바꿈돼 -f 인자가
        # 잘린 채 실행된다. cwd 아래의 gen dir 이면 상대 경로로 짧게 찍는다.
        rel_out = _disp_path(out)
        console.print(
            tr('\n기동: [bold]docker compose --env-file {0}/.env -f {1}/docker-compose.yml up -d --build[/bold]\n  (--env-file 필수 — 없으면 ${{POSTGRES_PASSWORD}} 등이 repo 루트 .env 나\n   기본값으로 interpolate 되어 앱과 DB의 비밀번호가 어긋납니다)', '\nRun: [bold]docker compose --env-file {0}/.env -f {1}/docker-compose.yml up -d --build[/bold]\n  (--env-file is required — without it, ${{POSTGRES_PASSWORD}} etc. are interpolated from the repo-root .env or\n   defaults, and the app and DB passwords will not match)', rel_out, rel_out))
        return 0

    if cfg.deploy.target == "ecs":
        from . import ecs_apply
        out = GEN_ROOT / cfg.env / "ecs"
        # apply 가 extra-vars.json 을 합쳐 재렌더하므로 preview 도 같은
        # tfvars 를 봐야 '확인한 plan ≠ 적용된 plan' 이 되지 않는다
        res = ecs_render.render(cfg, out,
                                extra_vars=ecs_apply.effective_extra_vars(cfg, out))
        console.print(tr('[green]생성 완료 ({0}):', '[green]Created ({0}):', out))
        for f in res["files"]:
            console.print(f"  {f}")
        for n in res.get("notes", []):
            console.print(f"  [yellow]ⓘ {n}")
        console.print(
            tr('\n적용: [bold]terraform -chdir={0} init -backend-config={1} && terraform -chdir={2} apply -var-file={3}[/bold]\n  또는 ./deploy apply 가 이 절차를 실행합니다.', '\nApply: [bold]terraform -chdir={0} init -backend-config={1} && terraform -chdir={2} apply -var-file={3}[/bold]\n  Alternatively, ./deploy apply runs this procedure.', res['env_dir'], out/'backend.hcl', res['env_dir'], out/'terraform.tfvars'))
        return 0

    if cfg.deploy.target == "eks":
        from .render import eks as eks_render
        out = GEN_ROOT / cfg.env / "eks"
        res = eks_render.render(cfg, out)
        console.print(tr('[green]생성 완료 ({0}):', '[green]Created ({0}):', out))
        for f in res["files"]:
            console.print(f"  {f}")
        for n in res.get("notes", []):
            console.print(f"  [yellow]ⓘ {n}")
        console.print(tr('\n적용: [bold]./deploy apply[/bold] (helm upgrade --install, 확인 게이트 있음)', '\nApply: [bold]./deploy apply[/bold] (helm upgrade --install, with confirmation gate)'))
        return 0

    console.print(tr('[red]deploy.target={0} 렌더러는 아직 구현 전입니다 (compose, ecs, eks 지원).', '[red]No renderer for deploy.target={0} yet (supported: compose, ecs, eks).', cfg.deploy.target))
    return 1


def _confirm_apply(args, preview=None) -> bool:
    """실제 변경 전 확인 게이트. --yes/-y 또는 CI 가 아니면 preview 출력 후 y 확인."""
    if preview:
        # --yes 여도 dry-run diff 는 항상 실행한다 — 스킵하면 스테일 이미지 핀이
        # 조용히 live 를 다운그레이드할 수 있다(로그에 diff 가 남아야 추적 가능).
        try:
            preview()
        except SystemExit as exc:
            console.print(tr('[red]plan 실패 — 적용하지 않습니다: {0}', '[red]plan failed — not applying: {0}', exc))
            return False
    if getattr(args, "yes", False):
        return True
    if not sys.stdin.isatty():
        console.print(tr('[red]대화형이 아닙니다 — 확인 없이 적용하려면 --yes 를 쓰십시오', '[red]Not interactive — use --yes to apply without confirmation'))
        return False
    try:
        ok = _unwrap(confirm_yes_no(_questionary(),
            tr('위 계획을 실제 환경에 적용합니까?', 'Apply the plan above to the real environment?'), default=False).ask())
    except Exception as exc:  # questionary 미설치 등 — 적용 거부가 안전 쪽
        console.print(tr('[red]확인 프롬프트 실패 — 적용하지 않습니다: {0}', '[red]Confirmation prompt failed — not applying: {0}', exc))
        return False
    return bool(ok)


def cmd_apply(args) -> int:
    """render → 기동 → doctor 한 단계로 (backend 별 실행기)."""
    try:
        cfg = _load_config(args)
    except schema.SchemaError as exc:
        console.print(tr('[red]gateway.yaml 오류:\n{0}', '[red]gateway.yaml error:\n{0}', exc))
        return 1
    # 선언 위험 경고는 init/validate/render 에만 나오고 apply 에선 안 보였다 —
    # 채택 yaml 의 allowed_cidrs 공백·dev_login 같은 fail-open 신호가
    # 확인 게이트 전에 반드시 표시돼야 한다.
    for w in cfg.warnings():
        console.print(f"[yellow]⚠ {w}")

    if cfg.deploy.target == "ecs":
        from . import ecs_apply, doctor as doc
        out = GEN_ROOT / cfg.env / "ecs"
        # apply() 가 extra-vars.json 을 합쳐 재렌더한다 — 확인하는 plan 과
        # 실제 적용 plan 이 어긋나지 않게 preview 도 같은 tfvars 로 그린다
        res = ecs_render.render(cfg, out,
                                extra_vars=ecs_apply.effective_extra_vars(cfg, out))
        console.print(tr('[green]render 완료 ({0})', '[green]render completed ({0})', out))
        for n in res.get("notes", []):
            console.print(f"  [yellow]ⓘ {n}")
        if args.plan:
            try:
                ecs_apply.terraform_plan(cfg, out, REPO_ROOT)
            except SystemExit as exc:
                console.print(f"[red]{exc}")
                return 1
            console.print(tr('\n[cyan]plan 전용 — 아무것도 적용되지 않았습니다. 적용: ./deploy apply', '\n[cyan]plan only — nothing was applied. Apply: ./deploy apply'))
            return 0
        if not _confirm_apply(args, preview=lambda: ecs_apply.terraform_plan(cfg, out, REPO_ROOT)):
            return 130
        try:
            outputs = ecs_apply.apply(cfg, out, REPO_ROOT)
        except SystemExit as exc:
            console.print(f"[red]{exc}")
            return 1
        console.print(tr('\n[green]배포 완료 — 엔드포인트:', '\n[green]Deployment complete — Endpoints:'))
        for k in ("gateway_url", "admin_ui_url", "alb_dns_name"):
            if outputs.get(k):
                console.print(f"  {k}: {outputs[k]}")
        rep = doc.check_ecs(cfg, GEN_ROOT / cfg.env, REPO_ROOT)
        console.print(doc.format_report(cfg, rep))
        _post_apply_notes(cfg)
        return 0 if rep.worst != "HIGH" else 1

    if cfg.deploy.target == "eks":
        from . import eks_apply, doctor as doc
        from .render import eks as eks_render
        context = getattr(args, "context", "") or ""
        out = GEN_ROOT / cfg.env / "eks"
        if args.build or getattr(args, "build_all", False):
            from . import eks_build
            if args.plan:
                # --plan 은 읽기 전용 — 빌드/푸시/핀 갱신 없이 감지 결과만
                # 보고한다(아래 diff 는 현재 핀 기준이라 이 점을 명시).
                try:
                    want = eks_build.propagate_shared(
                        eks_build.detect_rebuilds(
                            cfg, REPO_ROOT,
                            bool(getattr(args, "build_all", False))))
                except SystemExit as exc:
                    console.print(f"[red]{exc}")
                    return 1
                if want:
                    console.print(
                        tr('[yellow]ⓘ --plan: 빌드 대상 — {0} (아래 diff 는 현재 핀 기준)', '[yellow]ⓘ --plan: Build target — {0} (diff below is based on current pin)', ', '.join(sorted(want))))
                else:
                    console.print(tr('[yellow]ⓘ --plan: 빌드 대상 없음', '[yellow]ⓘ --plan: No build target'))
            else:
                # 코드 배포 경로 — 변경분 감지 빌드+push 후 핀을 yaml 에 쓰고,
                # 재로드해 render 가 새 핀을 보게 한다 (--all 은 전체 강제).
                try:
                    eks_build.build_and_pin(
                        cfg, REPO_ROOT, Path(args.config),
                        build_all=bool(getattr(args, "build_all", False)))
                    cfg = _load_config(args)
                except (SystemExit, schema.SchemaError) as exc:
                    console.print(f"[red]{exc}")
                    return 1
        # render 가 deploy.yaml 을 덮어쓰기 전에 이전 배포 identity 를
        # 보존한다 — release/namespace 를 바꾼 apply 는 upgrade 가 아니라
        # '새 install + 구 release 고아화'가 된다 (같은 DB 를 공유하는
        # 두 스택이 병행 기동).
        prior_meta = {}
        prior_meta_path = out / "deploy.yaml"
        if prior_meta_path.exists():
            try:
                prior_meta = yaml.safe_load(
                    prior_meta_path.read_text()) or {}
            except yaml.YAMLError:
                prior_meta = {}
        res = eks_render.render(cfg, out)
        console.print(tr('[green]render 완료 ({0})', '[green]render completed ({0})', out))
        for n in res.get("notes", []):
            console.print(f"  [yellow]ⓘ {n}")
        if isinstance(prior_meta, dict) and (
                prior_meta.get("release"), prior_meta.get("namespace")
        ) != (cfg.deploy.release, cfg.deploy.namespace) and prior_meta.get(
                "release"):
            old_rel, old_ns = prior_meta["release"], prior_meta["namespace"]
            hs = eks_apply._run_quiet(
                ["helm", "status", old_rel, "-n", old_ns or "default",
                 *(["--kube-context", context] if context else [])])
            if hs.returncode == 0:
                console.print(
                    tr("[red]이전 배포 release '{0}'(ns={1})가 아직 클러스터에 있습니다 — release/namespace 를 '{2}'/'{3}' 로 바꾸면 upgrade 가 아니라 병행 install 이 되고 구 release 는 영구 고아가 됩니다. 의도한 변경이면 먼저 `helm uninstall {4} -n {5}` 로 정리하고 재시도하세요", "[red]Previous release '{0}' (ns={1}) is still in the cluster — if you change release/namespace to '{2}'/'{3}', it will be a parallel install rather than an upgrade, and the old release will be permanently orphaned. If the change was intentional, clean it up first with `helm uninstall {4} -n {5}` and try again.", old_rel, old_ns, cfg.deploy.release, cfg.deploy.namespace, old_rel, old_ns))
                return 1
            # rc!=0 은 '없음' 만 의미해야 한다 — context 단절/helm 부재/권한
            # 오류까지 '없음'으로 보면 apply 가 진행돼 두 release 가 같은
            # DB/Redis 를 공유하는 병행 설치가 된다. teardown 과 같은 계약으로
            # not-found 외 오류는 중단한다.
            # 'release: not found'/'release "X" not found' 정확 패턴만 부재
            # 판정 — context 단절/helm 부재/권한 오류까지 '없음'으로 보면
            # apply 가 진행돼 두 release 가 같은 DB/Redis 를 공유한다.
            if not _is_release_not_found((hs.stdout or "") + (hs.stderr or "")):
                console.print(
                    tr("[red]이전 release '{0}' 상태를 확인할 수 없습니다 ({1}) — kube context/helm 설치를 확인하고 재시도하세요. 확인 없이 apply 하면 구 release 고아화 위험이 있습니다", "[red]Could not determine the status of previous release '{0}' ({1}) — check the kube context/helm installation and retry. Applying without this check risks orphaning the old release.", old_rel, (hs.stderr or hs.stdout or '').strip()[:200]))
                return 1
            console.print(tr('ⓘ release 명칭이 {0} → {1} 로 바뀝니다 — 이전 release 는 클러스터에 없어 고아화 위험은 없습니다', 'ⓘ The release name changes from {0} → {1} — the previous release is not in the cluster, so there is no risk of it being orphaned.', old_rel, cfg.deploy.release))
        if args.plan:
            try:
                eks_apply.plan(cfg, out, REPO_ROOT, context)
            except SystemExit as exc:
                console.print(f"[red]{exc}")
                return 1
            console.print(tr('\n[cyan]plan 전용 — 적용되지 않았습니다. 적용: ./deploy apply', '\n[cyan]plan only — not applied. Apply: ./deploy apply'))
            return 0
        if not _confirm_apply(args, preview=lambda: eks_apply.plan(cfg, out, REPO_ROOT, context)):
            return 130
        try:
            result = eks_apply.apply(cfg, out, REPO_ROOT, context)
        except SystemExit as exc:
            console.print(f"[red]{exc}")
            return 1
        console.print(tr('\n[green]helm upgrade 완료 — {0} @ ns={1}', '\n[green]helm upgrade complete — {0} @ ns={1}', result['release'], result['namespace']))
        rep = doc.check_eks(cfg, GEN_ROOT / cfg.env, REPO_ROOT,
                            context=context)
        console.print(doc.format_report(cfg, rep))
        _post_apply_notes(cfg)
        return 0 if rep.worst != "HIGH" else 1

    if cfg.deploy.target != "compose":
        console.print(tr('[red]deploy.target={0} 의 apply 는 아직 구현 전입니다.', '[red]apply for deploy.target={0} is not implemented yet.', cfg.deploy.target))
        return 1

    import subprocess
    out = GEN_ROOT / cfg.env
    env_file_pre = out / ".env"
    # render 가 새 POSTGRES_PASSWORD 를 만들기 전에 .env 부재를 기록한다 —
    # 볼륨에 이미 비밀번호가 박힌 pgdata 가 남아 있는데 새 비밀번호로
    # 기동하면 모든 DB 접속이 실패한다.
    env_existed = env_file_pre.exists()
    res = compose_render.render(cfg, out)
    console.print(tr('[green]render 완료 ({0})', '[green]render completed ({0})', out))
    for n in res.get("notes", []):
        console.print(f"  [yellow]ⓘ {n}")

    env_file = out / ".env"
    compose_file = out / "docker-compose.yml"
    argv = ["docker", "compose", "--env-file", str(env_file), "-f", str(compose_file), "up", "-d"]
    if args.build:
        argv.append("--build")
    console.print(f"[cyan]$ {' '.join(argv)}")
    if args.plan:
        if cfg.features.web_search:
            from . import websearch
            url = websearch.status_url(cfg.env, REPO_ROOT)
            console.print("[cyan]web_search: AgentCore Gateway "
                          f"{url or tr('없음 — apply 시 프로비저닝', 'none — provisioned on apply')}")
        console.print(tr('[cyan]plan 전용 — 기동하지 않았습니다. 적용: ./deploy apply', '[cyan]plan only — nothing started. Apply: ./deploy apply'))
        return 0
    conflicts = _compose_port_conflicts(cfg)
    if conflicts:
        console.print(tr('[red]caddy 가 바인드할 호스트 포트가 이미 사용 중입니다: ', '[red]The host port that caddy will bind to is already in use: ')
                      + ", ".join(conflicts))
        console.print(tr('      gateway.yaml 의 network.ports 를 빈 포트로 바꾼 뒤 다시 apply 하거나, 점유 프로세스를 종료하십시오', '      Change network.ports in gateway.yaml to a free port and apply again, or stop the process holding the port.'))
        return 1
    if not _confirm_apply(args):
        return 130
    if not env_existed:
        # .env 를 잃고(pgdata 볼륨은 살아 있음) 새 시크릿으로 기동하면
        # postgres 가 옛 비밀번호를 요구해 DB 접속이 전부 잠긴다.
        try:
            v = subprocess.run(
                ["docker", "volume", "ls", "-q", "-f",
                 f"name=llm-gateway-{cfg.env}"],
                capture_output=True, text=True, timeout=15)
            if v.returncode == 0 and v.stdout.strip():
                console.print(
                    tr('[yellow]⚠ .env 가 없는데 기존 docker 볼륨이 남아 있습니다 — 새로 생성된 POSTGRES_PASSWORD 가 기존 pgdata 와 어긋나 DB 접속이 잠길 수 있습니다. 복구 방법: 이전 .env 복원, `deploy teardown --purge` 로 볼륨 삭제 후 재기동, 또는 ALTER USER 로 비밀번호 동기화', '[yellow]⚠ .env is missing but an existing docker volume remains — the newly generated POSTGRES_PASSWORD may not match the existing pgdata and lock you out of the DB. To recover: restore the previous .env, delete the volume with `deploy teardown --purge` and start again, or sync the password with ALTER USER'))
        except (OSError, subprocess.TimeoutExpired):
            pass
    if cfg.features.web_search:
        # install-guide §5-1/§5-2 자동화 — AgentCore Gateway(멱등) 생성 후 URL 을
        # .env 에 주입. merge_env 가 비관리 키를 보존하므로 다음 render 도 유지된다.
        from . import websearch
        url = websearch.ensure_gateway_url(cfg.env, REPO_ROOT)
        if url:
            websearch.upsert_env_file(env_file, {
                "AGENTCORE_GATEWAY_URL": url,
                "AGENTCORE_REGION": websearch.AGENTCORE_REGION,
                "AGENTCORE_TARGET_ID": websearch.TARGET_ID})
        else:
            console.print(tr('[yellow]⚠ web_search URL 을 얻지 못했습니다 — 플래그만 켜진 채로 기동합니다', '[yellow]⚠ Could not get the web_search URL — starting with only the flag enabled'))
    elif "WEB_SEARCH_ENABLED" in res.get("dropped", ()):
        # eks 의 off-수렴과 같은 계약 — 이전 .env 에 주입 흔적(실측 마커)이
        # 있으면 우리가 만든 AgentCore Gateway 를 멱등 정리한다. 유예 과금
        # 리소스가 선언 해제 뒤에도 영구히 남는 걸 막는다.
        from . import websearch
        websearch.teardown(cfg.env, REPO_ROOT)
    try:
        r = subprocess.run(argv)
    except FileNotFoundError:
        console.print(tr('[red]docker 명령을 못 찾았습니다 — Docker(compose plugin) 설치 필요', '[red]Docker command not found — Docker (compose plugin) installation required'))
        return 1
    if r.returncode != 0:
        console.print(tr('[red]compose up 실패 — 로그를 확인하십시오', '[red]compose up failed — check the logs'))
        return 1

    # 기동 직후 doctor — 완료된 것과 아직 준비 중인 것을 구분해 보고
    from . import doctor as doc
    rep = doc.check_compose(cfg, out)
    console.print(doc.format_report(cfg, rep))
    _post_apply_notes(cfg)
    return 0 if rep.worst != "HIGH" else 1


def _confirm_destroy(env: str, args) -> bool:
    """삭제 확인 — y/n 이 아니라 환경 이름을 그대로 타이핑하게 한다."""
    if getattr(args, "yes", False):
        return True
    if not sys.stdin.isatty():
        console.print(tr('[red]대화형이 아닙니다 — 확인 없이 삭제하려면 --yes 를 쓰십시오', '[red]Not interactive — use --yes to delete without confirmation'))
        return False
    try:
        typed = _unwrap(_questionary().text(
            tr("삭제를 확인하려면 환경 이름 '{0}' 를 그대로 입력하세요", "To confirm deletion, type the environment name '{0}' exactly", env)).ask())
    except Cancelled:
        raise
    except Exception as exc:
        console.print(tr('[red]확인 실패 — 삭제하지 않습니다: {0}', '[red]Confirmation failed — not deleting: {0}', exc))
        return False
    if typed != env:
        console.print(tr('[yellow]입력이 환경 이름과 다릅니다 — 취소됨', '[yellow]Input does not match the environment name — cancelled'))
        return False
    return True


def _post_apply_notes(cfg: schema.GatewayConfig) -> None:
    """apply/bootstrap 직후 운영자가 손으로 마무리할 항목 — DB 라우팅 프로필은
    배포 선언이 아니라 운영 데이터라 자동화하지 않는다."""
    console.print(tr('\n[cyan]다음 단계 (수동):\n  · 앱 경로 스모크: bash deployment/scripts/smoke-test.sh --env {0}\n  · 크로스계정 라우팅 — 시드의 claude-code/cowork 행은 account_role_arn 이 비어 있어 기본 in-account 입니다. 크로스계정이 필요하면 실제 ARN 을 입력하세요 (/apps → 크로스 계정 라우팅 카드, 또는 SQL — docs/NDS/op-guide/runbooks/operations.md §3)', '\n[cyan]Next steps (manual):\n  · App-path smoke test: bash deployment/scripts/smoke-test.sh --env {0}\n  · Cross-account routing — the seeded claude-code/cowork rows have an empty account_role_arn, so they default to in-account. If you need cross-account, enter the real ARN (/apps → cross-account routing card, or SQL — docs/NDS/op-guide/runbooks/operations.md §3)', cfg.env))


def _teardown_compose(cfg: schema.GatewayConfig, args) -> int:
    import subprocess
    out = GEN_ROOT / cfg.env
    compose_file = out / "docker-compose.yml"
    if not compose_file.exists():
        console.print(tr('[red]{0} 없음 — render 산출물이 없습니다 (기동 중인 스택은 `docker compose ls` 로 확인)', '[red]{0} is missing — No render output (check running stack with `docker compose ls`)', compose_file))
        return 1
    env_file = out / ".env"
    if not env_file.exists():
        console.print(tr('[red]{0} 없음 — `deploy render` 후 재시도하거나, 수작업으로 올린 배포면 그 디렉토리에서 compose down 하십시오', '[red]{0} is missing — run `deploy render` and retry; if the stack was brought up manually, run compose down in that directory.', env_file))
        return 1
    purge = getattr(args, "purge", False)
    console.print(Panel(
        tr('삭제: compose 프로젝트 llm-gateway-{0} 의 컨테이너 + 네트워크\n', 'Delete: containers + network of compose project llm-gateway-{0}\n', cfg.env)
        + (tr('[red]+ 볼륨 전부(--volumes) — postgres DB 데이터가 영구 삭제됩니다[/red]', '[red]+ All volumes (--volumes) — postgres DB data will be permanently deleted[/red]')
           if purge else
           tr('볼륨(pgdata 등)은 보존됩니다 — 함께 지우려면 --purge', 'Volumes (pgdata, etc.) are kept — add --purge to delete them too'))
        + tr('\n남는 것: {0}/ 산출물(.env 시크릿 포함), 빌드된 이미지', '\nWhat remains: {0}/ artifacts (including .env secrets), built images', out)
        + (tr('\n+ LiteLLM pricing Lambda — compose 경로는 apply 가 만들지 않아 teardown 도 건드리지 않습니다. ops/NDS-01 로 수동 생성했다면 aws lambda delete-function 으로 직접 정리하세요', '\n+ LiteLLM pricing Lambda — on the compose path apply does not create it, so teardown does not touch it either. If you created it manually with ops/NDS-01, delete it yourself with aws lambda delete-function')
           if cfg.features.pricing_lambda else ""),
        title=f"teardown — {cfg.env} (compose)", expand=False))
    if not _confirm_destroy(cfg.env, args):
        return 130
    argv = ["docker", "compose", "--env-file", str(env_file),
            "-f", str(compose_file), "down", "--remove-orphans"]
    if purge:
        argv.append("--volumes")
    console.print(f"[cyan]$ {' '.join(argv)}")
    try:
        r = subprocess.run(argv)
    except FileNotFoundError:
        console.print(tr('[red]docker 명령을 못 찾았습니다 — Docker(compose plugin) 설치 필요', '[red]Docker command not found — Docker (compose plugin) installation required'))
        return 1
    if r.returncode != 0:
        console.print(tr('[red]compose down 실패 — 로그를 확인하십시오', '[red]compose down failed — check logs'))
        return 1
    # yaml 에서 끄고 곧바로 teardown 하면 플래그가 꺼져 Gateway 가 새나간다 —
    # .env 의 주입 흔적(AGENTCORE_GATEWAY_URL)으로도 정리한다.
    from .render.common import parse_env_file
    env_evidence = parse_env_file(env_file)
    if cfg.features.web_search or env_evidence.get("AGENTCORE_GATEWAY_URL"):
        # env 규칙명의 AgentCore Gateway — 우리가 만든 외부 리소스라 함께 정리
        from . import websearch
        websearch.teardown(cfg.env, REPO_ROOT)
    console.print(tr('[green]삭제 완료 — 산출물 디렉토리는 남아 있습니다: {0}', '[green]Deletion complete — output directory remains: {0}', out))
    return 0


def _teardown_ecs(cfg: schema.GatewayConfig, args) -> int:
    from . import ecs_apply
    out = GEN_ROOT / cfg.env / "ecs"
    env_dir = REPO_ROOT / ecs_apply.ENV_DIR
    # destroy 도 required 변수(environment/aws_region/image_tag)가 필요 —
    # 현재 선언으로 tfvars 를 재생성한다
    ecs_render.render(cfg, out, extra_vars=ecs_apply.effective_extra_vars(cfg, out))
    ecs_apply._run(["terraform", "init", "-input=false", "-reconfigure",
                    f"-backend-config={out / 'backend.hcl'}"], cwd=env_dir)
    sl = ecs_apply._run(["terraform", "state", "list"], cwd=env_dir,
                        capture=True)
    if not sl.stdout.strip():
        # 다른 backend(tfstate 선언 변경/재작성 yaml)로 init 하면 빈 state 가
        # 나와 destroy 가 '삭제 완료' 를 거짓 보고하고 진짜 인프라는 계속 돈다
        console.print(tr('[red]terraform state 가 비어 있습니다 — backend 가 이 배포의 것이 아닐 가능성이 있습니다 (deploy.tfstate_* 선언 확인). 파괴를 중단합니다', '[red]terraform state is empty — the backend may not belong to this deployment (check the deploy.tfstate_* declarations). Aborting teardown.'))
        return 1
    if cfg.features.bi_insight:
        # plan -destroy 도 archive_file data source 를 평가한다 — build/
        # 트리가 없으면 missing directory 로 실패.
        from . import chatagent
        chatagent.ensure_lambda_build(REPO_ROOT)
    console.print(tr('[bold]삭제 미리보기 (terraform plan -destroy):[/bold]', '[bold]Preview of deletion (terraform plan -destroy):[/bold]'))
    ecs_apply._run(["terraform", "plan", "-destroy", "-input=false",
                    f"-var-file={out / 'terraform.tfvars'}"], cwd=env_dir)
    safeguards_on = tiers.preset(cfg.deploy.size_tier).ha != "none"
    console.print(Panel(
        tr('삭제: 위 plan 의 모든 AWS 리소스 — VPC/Aurora/ElastiCache/ALB/ECS/Cognito/Secrets Manager/ECR(repo+이미지)\n[red]이 배포의 데이터는 영구 삭제됩니다.[/red]', 'Delete: All AWS resources in the above plan — VPC/Aurora/ElastiCache/ALB/ECS/Cognito/Secrets Manager/ECR (repo+image)\n[red]Data from this deployment will be permanently deleted.[/red]')
        + (tr('\n+ AgentCore WebSearch Gateway(us-east-1) — terraform 관리 밖의 프로비저닝 리소스', '\n+ AgentCore WebSearch Gateway (us-east-1) — provisioned resource outside terraform management') if cfg.features.web_search else "")
        + (tr('\n+ LiteLLM pricing Lambda llm-gateway-{0}-litellm-pricing (+role) — boto3 프로비저닝 리소스', '\n+ LiteLLM pricing Lambda llm-gateway-{0}-litellm-pricing (+role) — boto3 provisioning resources', cfg.env) if cfg.features.pricing_lambda
           else "")
        + (tr('\n+ AgentCore chat-agent Runtime (llm_gateway_{0}_admin_chat_agent) — 프로비저너 리소스', '\n+ AgentCore chat-agent Runtime (llm_gateway_{0}_admin_chat_agent) — Provisioner resource', cfg.env) if cfg.features.bi_insight else "")
        + (tr('\n[yellow]db_safeguards(deletion protection)가 켜져 있어 먼저 해제 apply 후 destroy 합니다 — Aurora 최종 스냅샷 없이 완전 삭제됩니다. 보존이 필요하면 지금 중단하고 `aws rds create-db-cluster-snapshot` 으로 수동 스냅샷을 먼저 만드세요.[/yellow]', '\n[yellow]db_safeguards (deletion protection) is on, so an apply first turns it off, then destroy runs — Aurora is deleted permanently without a final snapshot. If you need to keep the data, stop now and take a manual snapshot first with `aws rds create-db-cluster-snapshot`.[/yellow]') if safeguards_on else ""),
        title=f"teardown — {cfg.env} (ecs)", expand=False))
    if not _confirm_destroy(cfg.env, args):
        return 130
    # destroy 후엔 outputs 가 비어 읽을 수 없다 — 사람이 project 변수를 바꾼
    # env 의 실측 Runtime 이름을 미리 확보한다 (eks teardown 과 같은 계약).
    # 플래그가 꺼져 있어도 extra-vars 의 ARN 흔적이 있으면 teardown 이 발동
    # 하므로 같은 증거로 프리패치한다 — 도출 이름이 어긋난 채 '없음' 수렴하면
    # 유료 Runtime 이 누수되고 마지막 증거(ARN 키)까지 지워진다.
    extra_pre = ecs_apply.load_extra_vars(out)
    chat_name = ""
    if cfg.features.bi_insight or extra_pre.get("agentcore_runtime_arn"):
        try:
            chat_name = ecs_apply.tf_outputs(env_dir).get(
                "chat_agent_name", "")
        except SystemExit:
            # output 조회 실패(state lock·미초기화)로 teardown 자체를 멈추면
            # 안 된다 — 이름을 못 얻으면 도출값으로 teardown 이 진행된다.
            pass
    try:
        if safeguards_on:
            ecs_render.render(cfg, out, extra_vars={
                **ecs_apply.effective_extra_vars(cfg, out),
                "db_safeguards": False})
            ecs_apply._run(["terraform", "apply", "-auto-approve", "-input=false",
                            f"-var-file={out / 'terraform.tfvars'}"], cwd=env_dir)
        ecs_apply._run(["terraform", "destroy", "-auto-approve", "-input=false",
                        f"-var-file={out / 'terraform.tfvars'}"], cwd=env_dir)
    except SystemExit:
        raise SystemExit(tr('teardown 중간 실패 — 일부 리소스가 남았을 수 있습니다. 잔여는 `terraform -chdir={0} plan -destroy` 로 확인하십시오', 'Failed mid-teardown — some resources may be left. Check the remainder with `terraform -chdir={0} plan -destroy`', env_dir))
    # 프로비저너 소유 리소스는 '현재 플래그'가 아니라 '과거 apply 흔적'으로
    # 정리한다 — yaml 에서 끄고 곧바로 teardown 하면 플래그가 꺼져 있어
    # AgentCore Gateway/Lambda/Runtime 이 영구 누수된다.
    extra = ecs_apply.load_extra_vars(out)
    if cfg.features.web_search or extra.get("agentcore_gateway_url"):
        # terraform 관리 밖의 프로비저닝 리소스 — 마지막에 정리
        from . import websearch
        if websearch.teardown(cfg.env, REPO_ROOT):
            extra.pop("agentcore_gateway_url", None)
    if cfg.features.pricing_lambda or extra.get("litellm_pricing_lambda"):
        # boto3 프로비저닝 리소스 — invoke 정책은 모듈 소유라 destroy 가 정리
        from . import pricinglambda
        if pricinglambda.teardown(cfg, detach_invoke=False):
            extra.pop("litellm_pricing_lambda", None)
    if cfg.features.bi_insight or chat_name or extra.get("agentcore_runtime_arn"):
        # 프로비저너 소유 Runtime — terraform 모듈 밖이라 destroy 가 못 지운다
        from . import chatagent
        if chatagent.teardown(REPO_ROOT, cfg.env, region=cfg.aws.region,
                              chat_agent_name=chat_name, env_dir=env_dir):
            extra.pop("agentcore_runtime_arn", None)
    ecs_apply._save_extra_vars(out, extra)
    console.print(tr('[green]teardown 완료 — AWS 리소스가 삭제됐습니다', '[green]teardown complete — AWS resources deleted'))
    return 0


def _teardown_eks(cfg: schema.GatewayConfig, args) -> int:
    from . import eks_apply
    context = getattr(args, "context", "") or ""
    meta = eks_apply.load_meta(GEN_ROOT / cfg.env / "eks", REPO_ROOT)
    infra = getattr(args, "infra", False)
    env_dir = REPO_ROOT / meta["env_dir"] if meta.get("env_dir") else None
    if infra and (not env_dir or not env_dir.is_dir()):
        console.print(tr('[red]terraform env 디렉토리가 없습니다: {0} — 인프라 삭제는 해당 env 디렉토리에서 terraform destroy 하십시오', '[red]terraform env directory does not exist: {0} — To delete infrastructure, run terraform destroy in the env directory', meta.get('env_dir') or tr('(deploy.yaml 에 미기록)', '(not recorded in deploy.yaml)')))
        return 1

    lines = [tr("삭제: helm release '{0}' (ns={1}) — 게이트웨이 앱", "Delete: helm release '{0}' (ns={1}) — gateway app", meta['release'], meta['namespace'])]
    if cfg.features.web_search:
        lines.append(tr('+ AgentCore WebSearch Gateway(us-east-1) — helm/terraform 관리 밖의 프로비저닝 리소스', '+ AgentCore WebSearch Gateway (us-east-1) — provisioned resource outside helm/terraform management'))
    if cfg.features.pricing_lambda:
        lines.append(tr('+ LiteLLM pricing Lambda llm-gateway-{0}-litellm-pricing (+role, admin-api invoke 정책) — boto3 프로비저닝 리소스', '+ LiteLLM pricing Lambda llm-gateway-{0}-litellm-pricing (+role, admin-api invoke policy) — boto3-provisioned resource', cfg.env))
    if cfg.features.bi_insight:
        lines.append(tr('+ AgentCore chat-agent Runtime (llm_gateway_{0}_admin_chat_agent) — 프로비저너 리소스', '+ AgentCore chat-agent Runtime (llm_gateway_{0}_admin_chat_agent) — provisioner-managed resource', cfg.env))
    if infra:
        lines.append(
            tr('[red]+ 인프라 — terraform destroy {0}:\n    EKS 클러스터·Aurora·ElastiCache·Cognito·Secrets Manager·VPC·IRSA·ALB controller 전부[/red]\n    ⚠️ Aurora deletion protection(prod/provisioned)이 켜져 있으면 destroy 가 실패합니다 — env 디렉토리 설정으로 먼저 해제하세요. 최종 스냅샷 여부도 그쪽이 결정합니다.\n    ⚠️ 비어 있지 않은 리소스도 destroy 를 중간에 멈춥니다 — chat staging/body-log 버킷(force_destroy=false), 이미지가 있는 agentcore/앱 ECR repo.\n남는 것: terraform state backend, llm-gateway/* ECR repo·이미지, NDS 생성 ACM 인증서·Route53 레코드(도메인 사용 시), Secrets 복구 유예기간(~7일), 수동 생성 리소스\n자동 정리: ESO SecretStore, seed 된 secrets ({{env}}/app·/redis)', '[red]+ infrastructure — terraform destroy {0}:\n    all of EKS cluster·Aurora·ElastiCache·Cognito·Secrets Manager·VPC·IRSA·ALB controller[/red]\n    ⚠️ destroy fails if Aurora deletion protection (prod/provisioned) is on — turn it off first in the env directory settings. Those settings also decide whether a final snapshot is taken.\n    ⚠️ Non-empty resources also stop destroy midway — chat staging/body-log buckets (force_destroy=false), agentcore/app ECR repos that still contain images.\nWhat remains: terraform state backend, llm-gateway/* ECR repos·images, NDS-created ACM certificates·Route53 records (if a domain is used), Secrets recovery window (~7 days), manually created resources\nCleaned up automatically: ESO SecretStore, seeded secrets ({{env}}/app·/redis)', meta['env_dir']))
    else:
        lines.append(
            tr('[yellow]남는 것: 인프라 전부 (EKS·Aurora·ElastiCache·Cognito·Secrets·IRSA) — terraform env({0}) 소유. 함께 지우려면 --infra[/yellow]\n참고: uninstall 후 ns 에 k8s secrets/pvc 잔여물이 남을 수 있습니다.', '[yellow]What remains: all infrastructure (EKS·Aurora·ElastiCache·Cognito·Secrets·IRSA) — owned by terraform env({0}). Add --infra to delete it too[/yellow]\nNote: after uninstall, k8s secrets/PVCs may remain in the namespace.', meta.get('env_dir', '?')))
    console.print(Panel("\n".join(lines),
                        title=f"teardown — {cfg.env} (eks)", expand=False))

    if infra:
        # 삭제 대상을 먼저 보여준다 (read-only). _tf_init 이 선언된 backend 를
        # 항상 -backend-config+-reconfigure 로 붙이므로 .terraform 캐시 유무나
        # 낡은 backend 와 무관하게 이 env 의 state 로 연결된다
        r_init = eks_apply._tf_init(cfg, env_dir)
        if r_init.returncode != 0:
            tail = (r_init.stderr or r_init.stdout or "").strip().splitlines()
            raise SystemExit(
                tr('{0} init 실패 — terraform state backend 를 확인하세요{1}', '{0} init failed — check terraform state backend{1}', env_dir, ' — ' + tail[-1] if tail else ''))
        if cfg.features.bi_insight:
            # plan -destroy 도 archive_file data source 를 평가한다.
            from . import chatagent
            chatagent.ensure_lambda_build(REPO_ROOT)
        console.print(tr('[bold]삭제 미리보기 (terraform plan -destroy):[/bold]', '[bold]Preview of deletion (terraform plan -destroy):[/bold]'))
        eks_apply._run(["terraform", "plan", "-destroy", "-input=false"], cwd=env_dir)

    confirm_name = cfg.env
    if infra:
        # 확인은 env 이름을 묻지만 terraform destroy 의 스코프는 env_dir 의
        # state 전체다 — tf_env_dir 로 다른 env/공유 state 를 가리키는 채택
        # yaml 이면 env 이름을 쳐도 범위 밖 리소스가 지워진다. env_dir 의
        # environment 선언이 cfg.env 와 다르면 명백한 오타겟이라 거부하고,
        # 판독 불가(공유/채택 env)면 확인 문자열을 디렉토리 이름으로 묶는다.
        # 스캔은 terraform 이 실제 읽는 전 채널 — tfvars/auto.tfvars/json
        # (terraform.tfvars 하나만 보면 선언을 놓쳐 dir-name 폴백으로 새어나간다)
        declared_env = eks_apply._declared_environment(env_dir)
        if declared_env and declared_env != cfg.env:
            console.print(tr("[red]{0} 의 environment 는 '{1}' 입니다 — yaml env '{2}' 와 다르므로 인프라 삭제를 거부합니다.\nhelm 만 내리려면 --infra 를 빼고, 삭제 대상이 맞다면 yaml 의 deploy.tf_env_dir 를 확인하세요", "[red]The environment in {0} is '{1}', which differs from yaml env '{2}' — refusing to delete the infrastructure.\nTo remove only the helm release, drop --infra; if this is the right target, check deploy.tf_env_dir in yaml.", env_dir, declared_env, cfg.env))
            return 1
        if not declared_env and env_dir.name != cfg.env:
            console.print(tr('[yellow]{0} 에서 environment 선언을 판독할 수 없습니다 — 삭제 스코프는 이 디렉토리의 terraform state 전체입니다', "[yellow]Could not read the environment declaration in {0} — the deletion scope is this directory's entire terraform state", env_dir))
            confirm_name = env_dir.name

    if not _confirm_destroy(confirm_name, args):
        return 130

    # outputs 유래 이름으로 out-of-band 리소스를 지우므로 env_dir 의 state 가
    # 이 env 의 것인지 먼저 검증한다 — 외부 state 의 chat_agent_name/admin_arn
    # 을 읽으면 남의 Runtime/role 정책을 지운다 (apply 의
    # _check_env_dir_declared 와 같은 보호, teardown 의 비-infra 경로에도 필요).
    outs: dict = {}
    if env_dir:
        declared = eks_apply._declared_environment(env_dir)
        if declared and declared != cfg.env:
            console.print(tr('[yellow]⚠ {0} 의 environment 선언({1})이 env({2})와 다릅니다 — output 유래 이름은 도출값으로 대체', '[yellow]⚠ The environment declaration ({1}) in {0} differs from env({2}) — names from terraform output are replaced with derived values', env_dir, declared, cfg.env))
        else:
            ini = eks_apply._tf_init(cfg, env_dir)
            if ini.returncode == 0:
                outs = eks_apply.tf_outputs(env_dir)
            else:
                console.print(tr('[yellow]⚠ terraform init 실패 — output 유래 이름은 도출값으로 대체합니다', '[yellow]⚠ terraform init failed — names from terraform output are replaced with derived values'))
    # teardown 는 update_kubeconfig 가 context 를 재지정하지 않는다 — helm 이
    # '그대로' 쓰는 context 가 backend 클러스터인지 먼저 확인한다. 같은 이름의
    # release 를 가진 남의 클러스터를 uninstall 하지 않게 (current-context 도
    # 검사 — teardown 에는 re-point 경로가 없으므로 빈 --context 도 위험하다).
    ctx_cluster = eks_apply._kube_context_cluster(context)
    tf_cluster = str(outs.get("cluster_name") or "")
    if ctx_cluster and tf_cluster and ctx_cluster != tf_cluster:
        console.print(tr("[red]kube context '{0}' 는 클러스터 '{1}' 를 가리키는데 terraform backend 의 클러스터는 '{2}' 입니다 — 다른 클러스터의 release 를 내리는 것을 막기 위해 중단합니다", "[red]kube context '{0}' points to cluster '{1}', but the terraform backend's cluster is '{2}' — aborting so a release on a different cluster is not removed", context or '(current-context)', ctx_cluster, tf_cluster))
        return 1
    if not tf_cluster:
        console.print(tr("[yellow]⚠ terraform output 에 cluster_name 이 없어 context↔클러스터 검증을 생략합니다 — helm 은 '{0}' 가 가리키는 클러스터에 그대로 실행됩니다. 대상이 이 env 의 클러스터인지 확인하고 진행하세요", "[yellow]⚠ terraform output has no cluster_name, so the context↔cluster check is skipped — helm will run against the cluster '{0}' points to. Make sure it is this env's cluster before proceeding.", context or '(current-context)'))
    elif tf_cluster and not ctx_cluster:
        # kubectl 이 context 를 못 읽으면(미설치/kubeconfig 손상) 검증이
        # 조용히 무력화된다 — helm 은 kubeconfig 를 독자 해석해 여전히 동작
        # 하므로, 다른 클러스터의 동명 release 를 지우는 사고를 막으려면
        # 검증 불가를 명시해야 한다.
        console.print(tr("[yellow]⚠ context '{0}' 의 클러스터를 확인할 수 없습니다(kubectl 오류?) — terraform 의 '{1}' 와 대조하지 못한 채 helm 을 실행합니다. 대상 클러스터를 확인하고 진행하세요", "[yellow]⚠ Could not resolve the cluster for context '{0}' (kubectl error?) — running helm without checking it against '{1}' from terraform. Verify the target cluster before proceeding", context or '(current-context)', tf_cluster))

    ctx_args = ["--kube-context", context] if context else []
    r = eks_apply._run_quiet(
        ["helm", "status", meta["release"], "-n", meta["namespace"], *ctx_args],
        cwd=REPO_ROOT)
    uninstalled = False
    if r.returncode == 0:
        # 앱을 먼저 내려야 ALB controller 가 만든 ALB/타겟그룹이 정리되고
        # --infra 의 VPC destroy 가 의존성에 막히지 않는다
        eks_apply._run(["helm", "uninstall", meta["release"], "-n",
                        meta["namespace"], "--wait", *ctx_args], cwd=REPO_ROOT)
        eks_apply._invalidate_manifest_cache(meta, context)
        uninstalled = True
        # teardown 후 같은 env 이름 재배포 시 gen 의 stale ALB dimension 이
        # bootstrap env_apply 에 적용돼 죽은 ALB 를 가리키는 알람이 생긴다.
        alb_dims = GEN_ROOT / cfg.env / "eks" / "alerts-dims.tfvars"
        alb_dims.unlink(missing_ok=True)
    elif r.returncode == 127:
        # helm 부재를 release 부재와 혼동하면 앱을 안 내리고 인프라만 지워
        # ALB 잔여물이 destroy 를 멈추게 한다
        console.print(tr('[red]helm 명령을 못 찾았습니다 — helm 설치 후 재시도하십시오', '[red]helm command not found — please install helm and retry'))
        return 1
    elif _is_release_not_found(f"{r.stdout}{r.stderr}"):
        # 'release: not found' 정확 매칭 — "context was not found"/"executable
        # aws not found" 같은 접속·자격 오류를 release 부재로 오인해 외부
        # 리소스 정리/terraform destroy 를 돌리지 않는다.
        console.print(tr('ⓘ release 가 없습니다 — helm 단계 생략', 'ⓘ There is no release — helm step is skipped'))
        # release 부재도 dims 는 stale — 재배포 시 죽은 ALB 알람 방지
        (GEN_ROOT / cfg.env / "eks" / "alerts-dims.tfvars"
         ).unlink(missing_ok=True)
    else:
        # 클러스터 접속 실패·잘못된 context 도 rc=1 — release 부재로 착각해
        # 건너뛰면 --infra 가 살아있는 앱 아래에서 인프라를 지운다
        tail = (r.stderr or r.stdout or "").strip().splitlines()
        console.print(tr('[red]helm status 실패 (rc={0}){1}\n클러스터 접속·kubeconfig context(--context)를 확인하세요. 앱이 살아있는 상태로 인프라 삭제는 진행하지 않습니다.', '[red]helm status failed (rc={0}){1}\nCheck the cluster connection/kubeconfig context (--context). Infrastructure is not deleted while the app is still running.', r.returncode, ' — ' + tail[-1] if tail else ''))
        return 1
    if cfg.features.web_search or outs.get("cluster_name"):
        # helm/terraform 관리 밖의 프로비저닝 리소스 — 멱등 teardown.
        # yaml 에서 끄고 곧바로 teardown 하면 플래그가 꺼져 Gateway 가 새므로
        # '인프라가 있었다(outputs)'는 증거로도 정리한다 — 이름 스코프라
        # 한 번도 안 켠 env 에선 no-op 이다.
        from . import websearch
        websearch.teardown(cfg.env, REPO_ROOT)
    if cfg.features.bi_insight or outs.get("chat_agent_name"):
        # 프로비저너 소유 Runtime — helm/terraform 관리 밖, 멱등 teardown.
        # env destroy 전이라 outputs 가 읽힌다 — 사람이 project 변수를 바꾼
        # env 에선 도출 이름과 실측이 어긋나 Runtime 이 새어나가므로 실측 우선.
        from . import chatagent
        chatagent.teardown(REPO_ROOT, cfg.env, region=cfg.aws.region,
                           chat_agent_name=outs.get("chat_agent_name", ""),
                           env_dir=env_dir)
    # 플래그가 현재 꺼져 있어도 detach 는 시도한다 — 켰다 끈 env 의
    # LitellmPricingInvoke 인라인 정책이 admin-api IRSA role(terraform 소유)에
    # 남아 있으면 terraform destroy 의 role 삭제가 DeleteConflict 로 중간에
    # 죽는다. 함수/role 은 결정적 이름의 프로비저너 소유 — 한 번도 안 켠
    # env 에선 NotFound no-op 이다.
    admin_arn = outs.get("admin_api_role_arn", "")
    if cfg.features.pricing_lambda or admin_arn:
        from . import pricinglambda
        pricinglambda.teardown(cfg, admin_role_arn=admin_arn)
        if infra and cfg.features.pricing_lambda and not admin_arn:
            # admin_api_role_arn 출력을 못 읽으면 detach 가 건너뛰어진다 —
            # role 에 남은 인라인 정책이 destroy 의 role 삭제를 DeleteConflict
            # 로 멈추게 한다는 사실을 숨기지 않는다.
            console.print(tr('[yellow]⚠ admin_api_role_arn 출력을 못 읽어 invoke 정책 detach 를 건너뛰었습니다 — terraform destroy 가 admin role 에서 멈추면 `aws iam delete-role-policy --role-name <role> --policy-name LitellmPricingInvoke` 로 수동 제거하세요', '[yellow]⚠ admin_api_role_arn output was not read, so invoke policy detach was skipped — if terraform destroy stops at admin role, remove it manually with `aws iam delete-role-policy --role-name <role> --policy-name LitellmPricingInvoke`'))
    if not infra:
        if uninstalled:
            console.print(tr('[green]helm uninstall 완료 — 인프라는 남아 있습니다 (--infra 로 함께 삭제 가능)', '[green]helm uninstall complete — infrastructure remains (can be deleted with --infra)'))
        return 0
    try:
        eks_apply._run(["terraform", "destroy", "-auto-approve", "-input=false"],
                       cwd=env_dir)
    except SystemExit:
        raise SystemExit(tr('terraform destroy 가 중간에 실패했습니다 — 일부 리소스가 남았을 수 있습니다. 잔여는 `terraform -chdir={0} plan -destroy` 로 확인하십시오', 'terraform destroy failed partway — some resources may be left behind. Check the remainder with `terraform -chdir={0} plan -destroy`', env_dir))
    _teardown_eks_oob(cfg, meta, context)
    console.print(tr('[green]teardown 완료 — helm release 와 terraform env 인프라가 삭제됐습니다', '[green]teardown complete — helm release and terraform env infrastructure have been removed'))
    return 0


def _teardown_eks_oob(cfg: schema.GatewayConfig, meta: dict, context: str) -> None:
    """terraform state 밖이라 destroy 가 못 지우는 NDS 생성 리소스 정리
    (best-effort — 실패해도 teardown 결과를 뒤집지 않고 경고만 남긴다).

    - ESO SecretStore/ClusterSecretStore: kubectl 으로 apply 한 out-of-band
      리소스라 helm uninstall·terraform destroy 모두 안 잡는다.
    - bootstrap seed secrets ({prefix}{env}/app·/redis): aws CLI 직접 생성이라
      state 에 없다 — 그대로 두면 같은 env 재설치 시 오래된 VK DEK/세션 키를
      조용히 재사용한다(기존 시크릿 보존 계약의 역효과). 7일 복구 유예로 삭제.
    ECR repo+이미지·ACM 인증서·Route53 레코드는 삭제 범위가 크거나 소유가
    모호해(사람이 만든 동명/도메인 리소스 가능) 패널 공시로 남긴다."""
    from . import eks_apply
    base = ["kubectl"] + (["--context", context] if context else [])
    name, kind = eks_apply._secret_store_ref(meta, REPO_ROOT)
    if kind.lower() == "clustersecretstore":
        # ClusterSecretStore 만 NDS 생성 — namespaced SecretStore 는 apply 측이
        # '사람 소유'로 생성을 거부하는 kind 다. 공유/채택 env 에서 지우면 같은
        # ns 의 ExternalSecret 전부가 깨지므로 삭제하지 않고 공시만 한다.
        eks_apply._run_quiet(
            base + ["delete", kind.lower(), name, "--ignore-not-found"],
            cwd=REPO_ROOT, timeout=60)
    elif name:
        console.print(tr("ⓘ namespaced SecretStore '{0}' 는 사람 소유로 취급해 삭제하지 않습니다 — 필요하면 수동 삭제하세요", "ⓘ namespaced SecretStore '{0}' is treated as human-owned and will not be deleted — delete it manually if necessary", name))
    from .bootstrap import secret_prefix
    prefix = secret_prefix(cfg, REPO_ROOT)
    for suffix in ("app", "redis"):
        r = eks_apply._run_quiet(
            ["aws", "secretsmanager", "delete-secret", "--secret-id",
             f"{prefix}{cfg.env}/{suffix}", "--recovery-window-in-days", "7",
             "--region", cfg.aws.region, "--output", "json"],
            cwd=REPO_ROOT, timeout=30)
        if r.returncode != 0:
            console.print(tr('[yellow]⚠ secret {0}{1}/{2} 삭제 실패 — 재설치 시 오래된 키를 재사용할 수 있으니 수동 삭제하세요 ({3})', '[yellow]⚠ Secret {0}{1}/{2} deletion failed — Old keys may be reused during reinstallation, so please delete them manually ({3})', prefix, cfg.env, suffix, (r.stderr or '').strip()[:120]))


def cmd_bootstrap(args) -> int:
    """신규 설치 — install-guide §3 전체를 한 명령으로.

    흐름: (yaml 없으면 init 통합 — 배포 방식 선택) → 대화형 인프라 wizard
    (tfstate 이름/AZ/Cognito suffix·groups/bedrock ARNs/web-search, 답변은
    gateway.yaml 의 infra.* 에 영속화) → backend 별 실행. 각 단계는 멱등 —
    실패 시 고친 뒤 bootstrap 을 다시 실행하면 이어간다."""
    from . import bootstrap

    # ① 초기 배포 상태 — gateway.yaml 이 없으면 배포 방식 선택부터 (init 통합)
    cfg_path = Path(args.config)
    if not cfg_path.exists():
        if not sys.stdin.isatty() or getattr(args, "yes", False):
            console.print(tr('[red]{0} 가 없습니다 — ./deploy init 또는 --config 를 지정하십시오', '[red]{0} is missing — run ./deploy init or pass --config', cfg_path))
            return 1
        console.print(Panel(tr('초기 배포 상태입니다 — 배포 방식을 선택해 주세요', 'No deployment yet — choose a deployment method')))
        if _write_config(cfg_path, _collect_doc()):
            return 1
    try:
        cfg = _load_config(args)
    except schema.SchemaError as exc:
        console.print(tr('[red]gateway.yaml 오류:\n{0}', '[red]gateway.yaml error:\n{0}', exc))
        return 1

    if cfg.deploy.target == "compose":
        console.print(tr('[cyan]compose 는 신규=업데이트 동일 — apply 로 진행합니다', '[cyan]for compose, a new install and an update are the same — running apply'))
        args.build = getattr(args, "build", False)   # bootstrap 파서엔 --build 없음
        return cmd_apply(args)

    if cfg.deploy.target not in ("ecs", "eks"):
        console.print(tr('[red]deploy.target={0} 의 bootstrap 은 구현 전입니다.', '[red]bootstrap for deploy.target={0} is not implemented yet.', cfg.deploy.target))
        return 1
    eks = cfg.deploy.target == "eks"

    # --plan 은 미리보기 — wizard(yaml 영속화 포함)와 AWS 변경 모두 생략
    interactive = (sys.stdin.isatty()
                   and not getattr(args, "yes", False) and not args.plan)

    def _tfstate_with_retry(bucket: str, table: str) -> tuple[str, str]:
        while True:
            try:
                return bootstrap.ensure_tfstate(
                    cfg, REPO_ROOT, eks=eks, bucket=bucket, table=table)
            except SystemExit as exc:
                if not sys.stdin.isatty() or getattr(args, "yes", False):
                    raise
                console.print(tr('[red]tfstate 생성 실패 — {0}', '[red]Failed to create tfstate — {0}', exc))
                questionary = _questionary()
                bucket = _unwrap(questionary.text(
                    tr('TFSTATE_BUCKET (다른 이름으로 재시도)', 'TFSTATE_BUCKET (Retry with a different name)'),
                    default=bucket).ask())
                table = _unwrap(questionary.text(
                    "TFLOCK_TABLE", default=table).ask())
                # 바뀐 값을 gateway.yaml 에도 반영 — 재실행 때 같은 실패를
                # 반복하지 않도록. 저장에 실패하면 in-memory 신이름으로
                # backend 를 만들고 이후 reload 가 구선언으로 되돌아가는
                # split-brain 이 된다 — 저장 가능할 때만 재시도한다.
                try:
                    saved = bootstrap.persist_bootstrap_answers(
                        cfg_path, {"tfstate": (bucket, table)})
                except OSError as exc:
                    raise SystemExit(
                        tr('tfstate 이름 변경을 gateway.yaml 에 저장하지 못했습니다 ({0}) — 수동으로 deploy.tfstate_bucket/table 을 고친 뒤 재시도하세요', 'Failed to save tfstate name change to gateway.yaml ({0}) — Manually fix deploy.tfstate_bucket/table and retry', exc))
                if not saved:
                    raise SystemExit(
                        tr('tfstate 이름 변경이 gateway.yaml 검증을 통과하지 못했습니다 — yaml 을 고친 뒤 재시도하세요', 'tfstate rename failed gateway.yaml validation — fix yaml and retry'))

    if not eks:
        if args.plan:
            console.print(tr('[cyan]ecs bootstrap 계획: ① tfstate bucket/table 보장 → ② apply(terraform 이 전부 생성 + 이미지 push)', '[cyan]ecs bootstrap plan: ① ensure tfstate bucket/table → ② apply (terraform creates everything + image push)'))
            return 0
        bucket = table = ""
        if interactive:
            ans = bootstrap.wizard_infra(cfg, eks=False)
            if ans is None:
                return 130
            saved = bootstrap.persist_bootstrap_answers(cfg_path, ans)
            if saved:
                console.print(tr('[green]설정 저장: {0} (infra.* 기록)', '[green]Settings saved: {0} (infra.* recorded)', cfg_path))
            cfg = schema.load(cfg_path)
            # eks 와 같은 계약 — persist 스킵 시 저장된 선언/기본으로 수렴
            bucket, table = bootstrap.default_tfstate_names(cfg, eks=False)
            if (bucket, table) != tuple(ans["tfstate"]):
                console.print(tr('[yellow]ⓘ tfstate 이름은 저장된 선언({0})을 사용합니다 — 커스텀 이름이 필요하면 gateway.yaml 의 deploy.tfstate_* 를 고치고 다시 실행하세요', '[yellow]ⓘ Using the saved tfstate names ({0}) — to use custom names, edit deploy.tfstate_* in gateway.yaml and run again', bucket))
        console.print(Panel(
            tr('신규 설치 (ecs — {0}):\n① tfstate bucket/lock table 보장 (bootstrap-tfstate.sh)\n② apply — terraform 이 VPC/Aurora/ElastiCache/Cognito/Secrets/ECR 생성 + 이미지 build/push + services', 'New installation (ecs — {0}):\n① Ensure tfstate bucket/lock table (bootstrap-tfstate.sh)\n② apply — terraform creates VPC/Aurora/ElastiCache/Cognito/Secrets/ECR + image build/push + services', cfg.env),
            title=f"bootstrap — {cfg.env}", expand=False))
        if not _confirm_apply(args):
            return 130
        _tfstate_with_retry(bucket, table)
        return cmd_apply(args)

    # ── eks ──
    from .render import eks as eks_render
    from . import eks_apply, doctor as doc
    context = getattr(args, "context", "") or ""
    out = GEN_ROOT / cfg.env / "eks"

    if args.plan:
        console.print(tr('[cyan]eks bootstrap 계획: ① tfstate 보장 → ② env terraform apply ({0}) → ③ SM 시크릿 시드 → ④ ECR 이미지 build/push → ⑤ helm apply → ⑥ Cognito admin 생성', '[cyan]eks bootstrap plan: ① ensure tfstate → ② env terraform apply ({0}) → ③ seed SM secrets → ④ ECR image build/push → ⑤ helm apply → ⑥ create Cognito admin', bootstrap.env_dir(cfg)))
        return 0

    # 로컬 파일만 생성 — 신규 env 는 tfvars 검토를 위해 여기서 멈춘다 (AWS 변경 전)
    env_target = bootstrap.scaffold_eks_env(cfg, REPO_ROOT, cfg.aws.region)

    # wizard 는 render 전에 — infra.* 답변이 managed overlay tfvars 로 들어간다
    bucket = table = ""
    if interactive:
        ans = bootstrap.wizard_infra(cfg, eks=True)
        if ans is None:
            return 130
        saved = bootstrap.persist_bootstrap_answers(cfg_path, ans)
        if saved:
            console.print(tr('[green]설정 저장: {0} (infra.* 기록)', '[green]Settings saved: {0} (infra.* recorded)', cfg_path))
        cfg = schema.load(cfg_path)
        # persist 가 스킵되면 wizard 의 커스텀 tfstate 이름은 yaml 에 없다 —
        # 그 이름으로 state 를 만들면 다음 deploy apply 가 yaml 선언(기본명)
        # 의 다른 backend 로 reconfigure 해 split-brain 이 된다. 재로드한
        # 선언/기본값으로 수렴해 bootstrap↔update backend 를 일치시킨다.
        bucket, table = bootstrap.default_tfstate_names(cfg, eks=True)
        if (bucket, table) != tuple(ans["tfstate"]):
            console.print(tr('[yellow]ⓘ tfstate 이름은 저장된 선언({0})을 사용합니다 — 커스텀 이름이 필요하면 gateway.yaml 의 deploy.tfstate_* 를 고치고 다시 실행하세요', '[yellow]ⓘ Using the saved tfstate names ({0}) — to use custom names, edit deploy.tfstate_* in gateway.yaml and run again', bucket))

    res = eks_render.render(cfg, out)
    for n in res.get("notes", []):
        console.print(f"  [yellow]ⓘ {n}")
    console.print(Panel(
        tr('신규 설치 (eks — {0}):\n① tfstate bucket/lock table 보장\n② terraform env apply — {1}\n   (EKS·Aurora·ElastiCache·Cognito·Secrets·IRSA — 수십 분)\n③ Secrets Manager 시드 (/app 랜덤 + /redis 복사 + /db 검증)\n④ ECR repo 생성 + 이미지 build/push\n⑤ helm apply (cmd_apply 와 동일)\n⑥ Cognito 첫 admin 사용자 생성 (adminBootstrap.emails[0])', 'New install (eks — {0}):\n① Ensure tfstate bucket/lock table\n② terraform env apply — {1}\n   (EKS·Aurora·ElastiCache·Cognito·Secrets·IRSA — tens of minutes)\n③ Seed Secrets Manager (/app random + /redis copy + /db verification)\n④ Create ECR repos + build/push images\n⑤ helm apply (same as cmd_apply)\n⑥ Create the first Cognito admin user (adminBootstrap.emails[0])', cfg.env, env_target),
        title=f"bootstrap — {cfg.env} (eks)", expand=False))
    if not _confirm_apply(args):
        return 130

    backend = _tfstate_with_retry(bucket, table)
    # 재시도가 gateway.yaml 의 tfstate 이름을 고쳐썼을 수 있다 — 메모리 cfg 는
    # 구 이름이라 eks_apply._tf_init 이 폐기된 backend 로 reconfigure 해 managed
    # apply/outputs 가 다른 state 에 쓰인다. 영속화된 최신 값으로 다시 읽는다.
    try:
        cfg = schema.load(cfg_path)
    except (OSError, schema.SchemaError):
        pass
    outs = bootstrap.env_apply(env_target, out, backend)
    # 새 클러스터를 kubeconfig 에 등록 — 없으면 helm 이 컨텍스트 부재로
    # 실패하거나 다른 클러스터에 배포된다
    # --context 가 backend 와 다른 클러스터로 해석되면 update-kubeconfig 의
    # --alias 가 그 context 를 덮어써 hijack — apply 의 동명 검사보다 먼저 막는다
    eks_apply._check_context_cluster(outs, context, hard=True)
    bootstrap.update_kubeconfig(outs, cfg.aws.region, context)
    for n in bootstrap.seed_secrets(cfg, REPO_ROOT, outs):
        console.print(f"  ⓘ {n}")
    bootstrap.push_images_eks(cfg, outs, REPO_ROOT, cfg.aws.region)
    try:
        result = eks_apply.apply(cfg, out, REPO_ROOT, context)
    except SystemExit as exc:
        console.print(f"[red]{exc}")
        return 1
    console.print(tr('\n[green]helm upgrade 완료 — {0} @ ns={1}', '\n[green]helm upgrade complete — {0} @ ns={1}', result['release'], result['namespace']))
    # helm 까지 끝난 최신 output 으로 온보딩 (ensure_infra 가 추가했을 수 있음)
    for n in bootstrap.onboard_admin(
            cfg, REPO_ROOT, eks_apply.tf_outputs(env_target), cfg.aws.region):
        console.print(f"  ⓘ {n}")
    rep = doc.check_eks(cfg, GEN_ROOT / cfg.env, REPO_ROOT, context=context)
    console.print(doc.format_report(cfg, rep))
    _post_apply_notes(cfg)
    return 0 if rep.worst != "HIGH" else 1


def cmd_teardown(args) -> int:
    """배포 삭제 — 각 backend 가 소유하는 범위만 지운다 (apply 와 같은 경계)."""
    try:
        cfg = _load_config(args)
    except schema.SchemaError as exc:
        console.print(tr('[red]gateway.yaml 오류:\n{0}', '[red]gateway.yaml error:\n{0}', exc))
        return 1
    if cfg.deploy.target == "compose":
        return _teardown_compose(cfg, args)
    if cfg.deploy.target == "ecs":
        return _teardown_ecs(cfg, args)
    if cfg.deploy.target == "eks":
        return _teardown_eks(cfg, args)
    console.print(tr('[red]deploy.target={0} 의 teardown 은 구현 전입니다.', '[red]teardown for deploy.target={0} is not implemented yet.', cfg.deploy.target))
    return 1


def _detect_gen_dir(args) -> tuple[Path, str]:
    """캡처 대상 산출물 디렉토리를 찾는다 — 명시 > 기존 config 의 env > gen/ 탐색.

    gen/ 밖 디렉토리(수작업 compose 프로젝트 등)도 --gen-dir 로 가리키면 된다.
    """
    if getattr(args, "gen_dir", ""):
        return Path(args.gen_dir), ""
    cfg_path = Path(args.config)
    if cfg_path.exists():
        try:
            env = schema.load(cfg_path).env
            return GEN_ROOT / env, env
        except schema.SchemaError:
            pass
    found = sorted([d for d in GEN_ROOT.iterdir() if d.is_dir()] if GEN_ROOT.exists() else [])
    if len(found) == 1:
        return found[0], found[0].name
    if found and sys.stdin.isatty():
        try:
            questionary = _questionary()
        except Exception:
            questionary = None  # 선택 UI 없으면 아래 힌트로 빠진다
        if questionary:
            pick = _unwrap(questionary.select(
                tr('캡처할 배포를 선택하세요', 'Select the deployment you want to capture'),
                choices=[d.name for d in found]).ask())
            return GEN_ROOT / pick, pick
    from .capture import CaptureError
    hint = "\n".join(f"    --gen-dir {d}" for d in found) or tr("    (gen/ 에 산출물 없음)", "    (no artifacts in gen/)")
    raise CaptureError(
        tr('캡처 대상이 여러 개이거나 없습니다 — 대상을 지정하세요:\n', 'Multiple or no capture targets — please specify targets:\n') + hint +
        tr('\n  EKS 배포: --target eks [--namespace --release --context]\n  이 도구로 만들지 않은 배포는 --gen-dir <compose 파일이 있는 디렉토리>', '\n  EKS deployment: --target eks [--namespace --release --context]\n  For deployments not created with this tool, --gen-dir <directory containing the compose files>'))


# 캡처 yaml 의 키별 주석 — "왜 이 값이 명시됐는지/어긋나면 뭐가 깨지는지"만 단다.
# 일반 스키마 설명은 docs/NDS/install/gateway-yaml.md 에서 다룬다.
_CAPTURE_COMMENTS: dict[str, str] = {
    "deploy.release": "캡처된 실제 릴리스 — 기본값과 다른 배포도 이 대상을 가리킨다",
    "deploy.namespace": "캡처된 실제 네임스페이스",
    "deploy.tf_env_dir": "terraform env 디렉토리(repo 상대경로) — outputs·managed overlay 의 정보원",
    "deploy.tfstate_bucket": "캡처된 실제 state backend — eks 기본 추론(llm-gateway-vanilla-*)과\n다르면 이 명시가 없으면 init 404 로 실패한다",
    "deploy.capacity_tier": "eks 용량 밴드 — Claude Code형 인터랙티브 프로파일(동시 스트림 ≈ N×0.075)\n프리셋: \"500\" | \"1000\" | \"3000\" | \"6000\" | \"6000+\"",
    "deploy.sizing": "capacity_tier 프리셋의 개별 오버라이드 — 명시 키만 적용된다",
    "aws.account_id": "allowedAwsAccounts 첫 계정 — STS VK 발급 허용 계정 경계",
    "domain.hosts": "캡처된 실제 호스트 — 파생 규칙(gateway./admin./admin-api.{name})과 다르면\n이 값이 우선한다. 비우면 파생명으로 바뀌어 발급된 클라이언트 URL 이 깨진다",
    "images.tags": "서비스별 핀 — images.tag 와 다른 서비스만 기록. 나머지는 images.tag 를 따른다",
    "branding.name": "admin-ui 사이드바·탭 제목 (ADMIN_BRAND_NAME)",
    "infra.eks_version": "라이브 EKS 버전 — 목표가 다르면 `deploy upgrade eks --to 1.<minor>`\n(apply 는 클러스터 버전을 바꾸지 않는다 — 홉 단위 절차는 upgrade 전용)",
}


def _annotate_capture_yaml(body: str, doc: dict) -> str:
    """safe_dump 결과에 _CAPTURE_COMMENTS 를 키별로 주입한다.

    들여쓰기(2칸/단계)로 경로 스택을 추적해 `deploy.tfstate_bucket` 같은
    dotted path 로 매칭 — 같은 키명이 다른 섹션에 있어도 오매칭이 없다.
    allowed_cidrs 의 0.0.0.0/0 경고처럼 값에 따라 다는 주석만 doc 을 본다."""
    comments = dict(_CAPTURE_COMMENTS)
    cidrs = _gd(doc, "network").get("allowed_cidrs") or []
    if any(str(c) in ("0.0.0.0/0", "::/0") for c in cidrs):
        comments["network.allowed_cidrs"] = (
            "⚠ 0.0.0.0/0 · ::/0 포함 — 사실상 인터넷 전체 오픈. "
            "실사용 전 실제 IP 대역으로 좁히세요")
    out: list[str] = []
    stack: list[str] = []
    for line in body.splitlines():
        m = re.match(r"^(\s*)([A-Za-z_][\w-]*):", line)
        if m:
            depth = len(m.group(1)) // 2
            stack = stack[:depth] + [m.group(2)]
            text = comments.get(".".join(stack))
            if text:
                pad = m.group(1)
                out += [f"{pad}# {cl}" for cl in text.splitlines()]
        out.append(line)
    return "\n".join(out) + "\n"


def _captured_to_yaml(path: Path, doc: dict, notes: list[str]) -> None:
    body = yaml.safe_dump(doc, sort_keys=False, allow_unicode=True)
    body = _annotate_capture_yaml(body, doc)
    if notes:
        body += "\n# --- capture notes ---\n" + "".join(f"# {canonical_text(n)}\n" for n in notes)
    path.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write(
        path,
        "# captured by deploy doctor --capture — 검토 후 gateway.yaml 로 채택하세요.\n"
        "# 빈 값과 notes 는 캡처가 못 읽은 부분입니다.\n" + body)
    path.chmod(0o600)


def _set_path(doc: dict, dotted: str, value) -> None:
    cur = doc
    parts = dotted.split(".")
    for p in parts[:-1]:
        nxt = cur.get(p)
        # 기존 yaml 의 중간 경로가 스칼라/리스트면 setdefault 가 그 값을 돌려
        # 인덱스 대입이 TypeError 로 죽는다 — 깨진 노드는 dict 로 교체한다.
        if not isinstance(nxt, dict):
            nxt = {}
            cur[p] = nxt
        cur = nxt
    cur[parts[-1]] = value


def cmd_capture(args) -> int:
    """기존 배포 → gateway.yaml 후보 역생성 + 기존 config 와 diff."""
    from . import capture

    try:
        cfg_path = Path(args.config)
        existing: dict = {}
        if cfg_path.exists():
            try:
                existing = yaml.safe_load(cfg_path.read_text()) or {}
            except (yaml.YAMLError, UnicodeDecodeError) as exc:
                console.print(tr('[yellow]{0} 읽기 실패 — 캡처본과 비교는 건너뜁니다: {1}', '[yellow]Failed to read {0} — skipping comparison with the capture: {1}', cfg_path, exc))
        if not isinstance(existing, dict):
            console.print(tr('[yellow]{0} 이 매핑 문서가 아닙니다 — 비교는 건너뜁니다', '[yellow]{0} is not a mapping document — skipping comparison', cfg_path))
            existing = {}
        existing_target = _gd(existing, "deploy").get("target", "")

        # eks/ecs 는 gen 디렉토리가 필요 없다 — helm·kubectl·terraform 이 정보원
        if args.target in ("eks", "ecs"):
            gen_dir, target = Path(""), args.target
        else:
            gen_dir, _ = _detect_gen_dir(args)
            target = args.target or existing_target or (
                "compose" if (gen_dir / "docker-compose.yml").exists()
                else "ecs" if (gen_dir / "ecs").is_dir() else "")
        unknown: set[str] = set()
        if target == "compose":
            doc, notes = capture.capture_compose(gen_dir, unknown)
        elif target == "ecs":
            region = args.region or _gd(existing, "aws").get("region", "ap-northeast-2")
            env_dir = Path(args.env_dir) if getattr(args, "env_dir", "") else \
                REPO_ROOT / "deployment/terraform/environments/gateway-ecs"
            doc, notes = capture.capture_ecs(env_dir, region, unknown)
        elif target == "eks":
            # --env-dir > 기존 yaml 의 deploy.tf_env_dir > capture 내부 env명 탐지
            env_dir = Path(args.env_dir) if getattr(args, "env_dir", "") else \
                (REPO_ROOT / _gd(existing, "deploy").get("tf_env_dir", "")
                 if _gd(existing, "deploy").get("tf_env_dir") else None)
            doc, notes = capture.capture_eks(
                # 채택 배포의 custom release/namespace 는 기존 yaml 에 실려 있다
                # — 기본값 "llm-gateway" 로 물으면 다른 릴리스를 캡처하거나
                # 없는 릴리스를 찾는다.
                namespace=args.namespace
                or _gd(existing, "deploy").get("namespace", "llm-gateway"),
                release=args.release
                or _gd(existing, "deploy").get("release", "llm-gateway"),
                context=args.context or "",
                env_dir=env_dir, unknown=unknown)
        else:
            console.print(tr('[red]캡처 대상을 판별 못 했습니다 — --target compose|ecs|eks 또는 --gen-dir 지정', '[red]Could not determine capture target — specify --target compose|ecs|eks or --gen-dir'))
            return 1

        # 캡처 결과가 스키마를 통과하는지 — 안 되는 필드는 사람이 채워야 함
        try:
            schema.from_dict(doc)
            console.print(tr('[green]캡처 결과 스키마 유효', '[green]Capture result schema is valid'))
        except schema.SchemaError as exc:
            console.print(tr('[yellow]캡처 결과에 미완성 필드가 있습니다:\n{0}', '[yellow]There are incomplete fields in the capture result:\n{0}', exc))

        # 기존 config 와 diff — 파일을 쓰기 전에 계산해야 "채택하면 삭제되는 키"
        # 를 notes/패널에 심을 수 있다. 캡처본을 통째로 cp 하면 캡처가 라이브에서
        # 못 읽는 yaml 전용 선언(infra.* 정책, images.tags.migration 등)이
        # 침묵 삭제된다 — 비교표엔 나오지만 채택 경로가 막지 않았다.
        diffs: list = []
        dropped: list = []
        if existing and cfg_path.exists():
            # 스키마로 정규화해 비교 — 미기재 키 vs 기본값 캡처는 차이가 아니다
            try:
                from dataclasses import asdict
                diffs = capture.diff_docs(
                    asdict(schema.from_dict(existing)), asdict(schema.from_dict(doc)))
            except schema.SchemaError:
                diffs = capture.diff_docs(existing, doc)
            dropped = capture.dropped_keys(diffs, doc, unknown)
            if dropped:
                notes.append(
                    tr('⚠ 채택(cp)하면 삭제되는 yaml 전용 키 — 캡처가 라이브에서 못 읽습니다. cp 전 이 파일에 복원하거나 --interactive 로 병합 채택하세요: {0}', '⚠ yaml-only keys that adopting (cp) would delete — capture cannot read them from the live deployment. Restore them in this file before cp, or merge with --interactive: {0}', ", ".join(k for k, _ in dropped)))

        # env 는 helm global.environment 등 라이브 자유 입력값 — 경로 구분자·
        # traversal 이 들어가면 파일명이 깨진다. 스키마 env 형식만 파일명에 쓴다
        _cap_env = str(doc.get("env") or "env")
        if not schema._ENV_RE.match(_cap_env):
            _cap_env = "env"
        out_path = Path(args.out) if args.out else \
            cfg_path.parent / f"gateway.captured-{_cap_env}.yaml"
        if out_path == cfg_path:
            console.print(tr('[yellow]⚠ --out 이 --config 와 같습니다 — 실제 config 위에 캡처본을 씁니다 (이전본은 .bak 으로 보존)', '[yellow]⚠ --out is the same as --config — writes a capture over the actual config (preserves the previous version as .bak)'))
        if out_path.exists():
            # 생성물이라 덮어도 안전 — 대신 이전본을 백업해 둔다.
            # 캡처본엔 계정 ID·호스트 등이 들어 있어 원본(0600)과 같은 권한을 유지한다.
            backup = out_path.with_suffix(out_path.suffix + ".bak")
            backup.write_text(out_path.read_text())
            backup.chmod(0o600)
            console.print(tr('[yellow]기존 캡처본을 {0} 으로 백업하고 덮어씁니다', '[yellow]Backing up the existing capture to {0} and overwriting it', backup.name))
        _captured_to_yaml(out_path, doc, notes)
        console.print(tr('[green]캡처됨: {0}', '[green]Captured: {0}', out_path))
        for n in notes:
            console.print(f"  [yellow]ⓘ {n}")

        rel = out_path.relative_to(REPO_ROOT) if out_path.is_relative_to(REPO_ROOT) else out_path
        rel_cfg = cfg_path.relative_to(REPO_ROOT) if cfg_path.is_relative_to(REPO_ROOT) else cfg_path
        adopt_step = (
            tr("  2. 채택 — ⚠ 캡처본에 없는 yaml 전용 키가 {0}개 있습니다 (위 notes).\n"
               "       cp 전 복원하거나 --interactive 로 병합 채택하세요\n"
               "       cp {1} {2}\n",
               "  2. Adopt — ⚠ the capture is missing {0} yaml-only keys (see notes above).\n"
               "       Restore them before cp, or merge them with --interactive\n"
               "       cp {1} {2}\n", len(dropped), rel, rel_cfg)
            if dropped else
            tr("  2. 채택 — gateway.yaml 로 승격하거나 --config 로 바로 사용\n"
               "       cp {0} {1}\n",
               "  2. Adopt — promote it to gateway.yaml or use it directly with --config\n"
               "       cp {0} {1}\n", rel, rel_cfg))
        console.print(Panel(
            tr('[bold]다음 단계[/bold]\n  1. 검토 — 위 notes 의 빈칸/주의사항을 채우세요\n       vi {0}\n', '[bold]Next steps[/bold]\n  1. Review — fill in the blanks and check the warnings in the notes above\n       vi {0}\n', rel)
            + adopt_step +
            tr('  3. 검증 + 산출물 생성\n       ./deploy render --config {0}\n  4. 변경 미리보기 (아무것도 안 바뀜)\n       ./deploy apply --plan --config {1}\n  5. 적용 + 상태 확인\n       ./deploy apply --config {2}\n       ./deploy doctor --config {3}', '  3. Validate + generate artifacts\n       ./deploy render --config {0}\n  4. Preview changes (nothing is changed)\n       ./deploy apply --plan --config {1}\n  5. Apply + check status\n       ./deploy apply --config {2}\n       ./deploy doctor --config {3}', rel, rel, rel, rel),
            title=tr('capture 완료', 'capture completed'), expand=False))

        # 기존 config 와 diff → interactive 흡수 (diffs 는 위에서 계산됨)
        if diffs or (existing and cfg_path.exists()):
            if not diffs:
                console.print(tr('\n[green]기존 gateway.yaml 과 일치 — 드리프트 없음', '\n[green]Matches existing gateway.yaml — no drift'))
                return 0
            table = Table(title=tr('기존 gateway.yaml ←→ 배포 상태 차이', 'Existing gateway.yaml ←→ deployed state differences'))
            table.add_column(tr('키', 'Key')); table.add_column("yaml"); table.add_column(tr('캡처(실제)', 'Capture (actual)'))
            for k, dv, cv in diffs:
                table.add_row(k, str(dv), str(cv))
            console.print(table)
            unreadable = {k for k, _ in dropped}
            if unreadable:
                console.print(
                    tr('[yellow]⚠ {0}개 키는 캡처가 못 읽습니다 — 캡처본을 cp 로 덮으면 삭제됩니다: ', '[yellow]⚠ The capture cannot read {0} keys — overwriting with the capture via cp deletes them: ', len(unreadable))
                    + ", ".join(sorted(unreadable)))
            if args.interactive:
                questionary = _questionary()
                from questionary import Choice
                adopted = 0
                for k, dv, cv in diffs:
                    if k in unreadable:
                        # 캡처 불가 키 — absorb 는 no-op 이므로 제시하지 않는다
                        c = _unwrap(questionary.select(
                            tr('{0}: yaml={1} / 캡처 불가 — yaml 유지 권장', '{0}: yaml={1} / cannot be captured — keeping yaml is recommended', k, dv), choices=[
                                Choice(tr('keep — yaml 유지 (권장)', 'keep — keep yaml (recommended)'), "keep"),
                                Choice(tr('skip — 지금은 건너뜀', 'skip — skip for now'), "skip"),
                            ]).ask())
                        continue
                    c = _unwrap(questionary.select(tr('{0}: yaml={1} / 실제={2}', '{0}: yaml={1} / actual={2}', k, dv, cv), choices=[
                        Choice(tr('absorb — 실제 값을 yaml 에 채택', 'absorb — adopt actual values into yaml'), "absorb"),
                        Choice(tr('keep — yaml 유지 (나중에 apply 로 되돌림)', 'keep — keep yaml (the next apply reverts the live value)'), "keep"),
                        Choice(tr('skip — 지금은 건너뜀', 'skip — skip for now'), "skip"),
                    ]).ask())
                    if c == "absorb" and cv is not None:
                        _set_path(existing, k, cv)
                        adopted += 1
                    elif c == "absorb":
                        console.print(tr('  [dim]{0}: 캡처 값이 없습니다 — keep 과 동일[/dim]', '  [dim]{0}: No capture value — same as keep[/dim]', k))
                if adopted:
                    # 흡수 결과가 스키마를 통과해야 저장 — 깨진 yaml 을 쓰지 않는다
                    try:
                        schema.from_dict(existing)
                    except schema.SchemaError as exc:
                        console.print(tr('[red]흡수 결과가 유효하지 않아 저장하지 않았습니다:\n{0}', '[red]Absorption result was invalid and not saved:\n{0}', exc))
                        return 1
                    # live config 를 덮어쓰므로 백업 — 0600 파일은 gitignore 대상이
                    # 될 수 있어 '원본은 git 에서 확인'이 복구 수단이 못 된다
                    backup = cfg_path.with_suffix(cfg_path.suffix + ".bak")
                    _atomic_write(backup, cfg_path.read_text())
                    backup.chmod(0o600)
                    body = yaml.safe_dump(
                        existing, sort_keys=False, allow_unicode=True)
                    # 표준 안전 주석(tfstate·hosts·0.0.0.0/0 등)은 캡처본과 같은
                    # 세트로 복원한다 — 수작업 주석만 .bak 에 남는다
                    _atomic_write(cfg_path, _annotate_capture_yaml(body, existing))
                    # 흡수된 값에 시크릿성 키가 섞일 수 있다 — _write_config 와
                    # 같은 소유자 전용 권한으로 조인다(사용자가 만든 0644 유지 금지)
                    cfg_path.chmod(0o600)
                    console.print(tr('[green]{0} 개 필드를 {1} 에 흡수했습니다 (표준 주석은 복원됩니다 — 수작업 주석은 이전본 {2} 참조)', '[green]Absorbed {0} fields into {1} (standard comments are restored — hand-written comments are in the previous copy {2})', adopted, cfg_path, backup.name))
            else:
                console.print(tr('[yellow]--interactive 로 각 항목의 채택/유지를 선택할 수 있습니다', '[yellow]Use --interactive to choose adopt/keep for each item'))
        return 0
    except capture.CaptureError as exc:
        console.print(f"[red]{exc}")
        return 1


def cmd_doctor(args) -> int:
    if getattr(args, "capture", False):
        return cmd_capture(args)
    # capture 전용 플래그를 --capture 없이 주면 조용히 무시된다 — 안내로 드러낸다
    if any([getattr(args, "target", ""), getattr(args, "interactive", False),
            getattr(args, "out", ""), getattr(args, "env_dir", ""),
            getattr(args, "region", ""), getattr(args, "gen_dir", ""),
            getattr(args, "namespace", ""), getattr(args, "release", ""),
            getattr(args, "context", "")]):
        console.print(tr('[dim]--target/--interactive/--out/--env-dir/--region/--gen-dir/--namespace/--release/--context 는 --capture 와 함께 쓰입니다[/dim]', '[dim]--target/--interactive/--out/--env-dir/--region/--gen-dir/--namespace/--release/--context are used with --capture[/dim]'))
    from . import doctor as doc
    try:
        cfg = _load_config(args)
    except schema.SchemaError as exc:
        console.print(tr('[red]gateway.yaml 오류:\n{0}', '[red]gateway.yaml error:\n{0}', exc))
        return 1
    if cfg.deploy.target == "compose":
        rep = doc.check_compose(cfg, GEN_ROOT / cfg.env)
        console.print(doc.format_report(cfg, rep))
        return 0 if rep.worst != "HIGH" else 1
    if cfg.deploy.target == "ecs":
        rep = doc.check_ecs(cfg, GEN_ROOT / cfg.env, REPO_ROOT)
        console.print(doc.format_report(cfg, rep))
        return 0 if rep.worst != "HIGH" else 1
    if cfg.deploy.target == "eks":
        rep = doc.check_eks(cfg, GEN_ROOT / cfg.env, REPO_ROOT,
                            context=getattr(args, "context", ""))
        console.print(doc.format_report(cfg, rep))
        return 0 if rep.worst != "HIGH" else 1
    console.print(tr('[yellow]이 backend 의 doctor 는 아직 구현 전입니다.', '[yellow]doctor is not implemented for this backend yet.'))
    return 0


def cmd_upgrade(args) -> int:
    """deploy upgrade eks — EKS 버전 홉 단위 업그레이드 (apply 가 안 건드리는
    절차형 작업 전담)."""
    try:
        cfg = _load_config(args)
    except schema.SchemaError as exc:
        console.print(tr('[red]gateway.yaml 오류:\n{0}', '[red]gateway.yaml error:\n{0}', exc))
        return 1
    if cfg.deploy.target != "eks":
        console.print(tr('[red]deploy.target={0} — upgrade eks 는 eks 배포 전용입니다', '[red]deploy.target={0} — upgrade eks applies to eks deployments only', cfg.deploy.target))
        return 1
    env_dir = _tf_env_dir(cfg)
    if not env_dir.is_dir():
        console.print(tr('[red]terraform env 디렉토리가 없습니다: {0} — deploy.tf_env_dir 을 확인하세요', '[red]terraform env directory does not exist: {0} — check deploy.tf_env_dir', env_dir))
        return 1
    from . import eks_upgrade
    try:
        return eks_upgrade.cmd_upgrade_eks(
            cfg, env_dir, GEN_ROOT / cfg.env / "eks",
            Path(args.config).resolve(),
            to=args.to or "", yes=args.yes, plan=args.plan,
            context=args.context or "")
    except eks_upgrade.UpgradeError as exc:
        console.print(f"[red]{exc}")
        return 1


def _tf_env_dir(cfg) -> Path:
    if cfg.deploy.target == "ecs":
        return REPO_ROOT / "deployment" / "terraform" / "environments" / "gateway-ecs"
    rel = cfg.deploy.tf_env_dir or f"deployment/terraform/environments/llm-gateway-{cfg.env}"
    return REPO_ROOT / rel


def _tf_outputs_soft(env_dir: Path) -> dict:
    """terraform output best-effort — init/state 없으면 {} (값 추출은 선택 사항)."""
    if not env_dir.exists():
        return {}
    try:
        from .capture import _tf_outputs
        return _tf_outputs(env_dir)
    except Exception:
        return {}


def _eks_ingress_hosts(cfg) -> dict:
    """env overlay values 의 ingress host — eks 의 실제 서비스 주소."""
    from .render import eks as eks_render
    p = eks_render.env_values_file(cfg)
    if not p:
        return {}
    try:
        data = yaml.safe_load(p.read_text()) or {}
    except Exception:
        return {}
    if not isinstance(data, dict):
        return {}
    ing = data.get("ingress") or {}
    if not isinstance(ing, dict):
        return {}
    return {k: (ing.get(k) or {}).get("host", "")
            for k in ("gateway", "adminApi", "adminUi")
            if isinstance(ing.get(k), dict)}


def _public_ip() -> str:
    import subprocess
    try:
        r = subprocess.run(["curl", "-s", "--max-time", "4",
                            "https://checkip.amazonaws.com"],
                           capture_output=True, text=True, timeout=6)
        ip = r.stdout.strip()
        return ip if r.returncode == 0 and "." in ip else ""
    except Exception:
        return ""


def _our_caddy_holds_port(env: str, port: int) -> bool:
    """포트를 잡고 있는 컨테이너가 우리 프로젝트의 caddy 인지 — 재적용 시 기존
    caddy 가 이미 바인드 중인 건 정상(compose up 이 같은 컨테이너를 갱신)."""
    import subprocess
    try:
        r = subprocess.run(
            ["docker", "ps", "--filter", f"publish={port}", "--format",
             '{{.Label "com.docker.compose.project"}}\t'
             '{{.Label "com.docker.compose.service"}}'],
            capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return False
    if r.returncode != 0:
        return False
    for line in r.stdout.splitlines():
        proj, _, svc = line.partition("\t")
        if proj.strip() == f"llm-gateway-{env}" and svc.strip() == "caddy":
            return True
    return False


def _compose_port_conflicts(cfg: GatewayConfig) -> list[str]:
    """선언된 caddy 호스트 포트 중 외부 프로세스가 이미 점유한 것 — 그대로
    두면 compose up 이 'Bind ... port is already allocated' 로 실패한다."""
    p = cfg.network.ports
    if cfg.domain.mode == "none":
        wanted = {"gateway": p.gateway, "admin_api": p.admin_api,
                  "admin_ui": p.admin_ui}
    else:
        wanted = {"http": p.http, "https": p.https}
    import socket
    bad = []
    for key, port in wanted.items():
        busy = False
        for fam, addr in ((socket.AF_INET, "127.0.0.1"),
                          (socket.AF_INET6, "::1")):
            try:
                with socket.socket(fam) as s:
                    s.settimeout(0.3)
                    if s.connect_ex((addr, port)) == 0:
                        busy = True
                        break
            except OSError:
                continue  # 해당 패밀리 미지원 호스트
        if busy and not _our_caddy_holds_port(cfg.env, port):
            bad.append(f"network.ports.{key}={port}")
    return bad


def cmd_client_values(args) -> int:
    """직원에게 전달할 env 4줄 출력 — gateway.yaml + 라이브 산출물에서 추출."""
    cfg = _load_config(args)
    target = cfg.deploy.target
    notes: list[str] = []

    gw = adm = ""
    if target == "eks":
        hosts = _eks_ingress_hosts(cfg)
        # env overlay 파일의 호스트는 사람 소유 값 — 선언된 domain.hosts 가
        # 렌더에 이기므로 그쪽을 우선해야 안내 주소가 어긋나지 않는다.
        gw_h = (cfg.domain.hosts.get("gateway") or hosts.get("gateway")
                or (f"gateway.{cfg.domain.name}" if cfg.domain.name else ""))
        adm_h = (cfg.domain.hosts.get("admin_api") or hosts.get("adminApi")
                 or (f"admin-api.{cfg.domain.name}" if cfg.domain.name else ""))
        # scheme 은 실제 리스너를 따라야 한다 — route53-acm 만 gateway/
        # admin-api 에 TLS 를 단다. selfsigned-temp 의 인증서는 adminUi 전용이라
        # 이 둘은 HTTP 리스너뿐 — https:// 를 안내하면 죽은 주소를 쥐어준다.
        scheme = "https" if cfg.domain.mode == "route53-acm" else "http"
        gw = f"{scheme}://{gw_h}" if gw_h else ""
        adm = f"{scheme}://{adm_h}" if adm_h else ""
        if not gw_h:
            notes.append(tr('eks ingress host 를 못 찾았습니다 — values-eks-*.local.yaml 의 ingress.gateway.host 또는 `kubectl -n {ns} get ingress`로 확인', 'eks ingress host not found — check ingress.gateway.host in values-eks-*.local.yaml or run `kubectl -n {ns} get ingress`'))
    elif (cfg.domain.name
          and ((target == "compose" and cfg.domain.mode != "none")
               or (target == "ecs" and cfg.domain.mode == "route53-acm"))):
        # DNS/호스트 라우팅이 실제로 만들어지는 mode 만 도메인 주소를 안내한다 —
        # ecs 의 none/cloudfront-temp 는 domain_name="" 으로 수렴해 레코드가
        # 없고, compose 의 none 은 caddy 가 포트 라우팅만 연다 → ALB DNS/
        # 공인 IP 폴백으로 떨어진다. compose 의 host 블록은 caddy auto-HTTPS,
        # ecs route53-acm 은 ACM+443 — 이 분기는 전부 https 가 맞다.
        # compose 에서 https 호스트 포트를 바꿨으면 URL 에도 붙는다(ecs 는
        # ports 미적용이라 443 고정)
        https_sfx = ""
        if target == "compose" and cfg.network.ports.https != 443:
            https_sfx = f":{cfg.network.ports.https}"
        gw = f"https://gateway.{cfg.domain.name}{https_sfx}"
        adm = f"https://admin-api.{cfg.domain.name}{https_sfx}"
    else:
        outs = _tf_outputs_soft(_tf_env_dir(cfg))
        dns = str(outs.get("alb_dns_name") or "")
        if target == "ecs" and dns:
            gw, adm = f"http://{dns}:8000", f"http://{dns}:8080"
        elif target == "compose":
            ip = _public_ip()
            if ip:
                p = cfg.network.ports
                gw, adm = f"http://{ip}:{p.gateway}", f"http://{ip}:{p.admin_api}"
                notes.append(tr('compose+도메인 없음: 공인 IP 자동 탐지 — 배포 EC2 외 머신에서 실행했다면 출력 IP 대신 EC2 퍼블릭 IP 로 교체하세요', 'compose+no domain: auto-detect public IP — if running on a machine other than the deployment EC2, replace the output IP with the EC2 public IP'))

    issuer, cid = cfg.oidc.issuer_url, cfg.oidc.client_id
    if not (issuer and cid) and target in ("ecs", "eks"):
        outs = _tf_outputs_soft(_tf_env_dir(cfg))
        issuer = issuer or str(outs.get("cognito_issuer_url") or "")
        cid = cid or str(outs.get("cognito_client_id") or "")
    if not (issuer and cid):
        notes.append(tr('OIDC 값이 비어 있습니다 — gateway.yaml oidc: 가 비활성(dev-login)이거나 terraform 미적용 상태입니다. 채운 뒤 다시 실행하세요', 'OIDC values are empty — gateway.yaml oidc: is disabled (dev-login) or terraform has not been applied yet. Fill them in and run again'))

    if cfg.domain.mode == "none":
        notes.append(tr('domain.mode=none → http 주소: Cowork(Claude Desktop)는 https 만 받으므로 이 설정으로는 연결 불가 (Claude Code·Codex는 됨)', 'domain.mode=none → http address: Cowork (Claude Desktop) accepts only https, so it cannot connect with this setting (Claude Code·Codex can)'))
    if not cfg.network.allowed_cidrs:
        notes.append(tr('network.allowed_cidrs 가 비어 있습니다 — 게이트웨이가 인터넷 전체에 열려 있을 수 있으니 직원 IP 대역을 넣는 것을 권장', 'network.allowed_cidrs is empty — the gateway may be open to the whole internet; adding your employee IP ranges is recommended'))

    def _v(x):  # 채워진 값 또는 placeholder
        return x if x else "<TODO>"

    console.print(Panel.fit(
        tr('직원에게 전달할 블록 — docs/NDS/guides/clients/client-setup.md §0 의 export 4줄\n\nexport OIDC_ISSUER_URL="{0}"\nexport OIDC_CLIENT_ID="{1}"\nexport ADMIN_API_URL="{2}"\nexport ANTHROPIC_BASE_URL="{3}"', 'Block to hand to employees — the four export lines in docs/NDS/guides/clients/client-setup.md §0\n\nexport OIDC_ISSUER_URL="{0}"\nexport OIDC_CLIENT_ID="{1}"\nexport ADMIN_API_URL="{2}"\nexport ANTHROPIC_BASE_URL="{3}"', _v(issuer), _v(cid), _v(adm), _v(gw)),
        title=f"client-values ({cfg.env} / {target})"))
    for n in notes:
        console.print(f"  [yellow]! {n}")
    return 0


def main(argv=None) -> int:
    argv = configure_from_argv(argv)
    p = argparse.ArgumentParser(
        prog="deploy",
        description=tr('gateway.yaml 기반 LLM Gateway 배포 도구 — 설정 파일 하나로 compose/ecs/eks에 배포', 'LLM Gateway deployment tool based on gateway.yaml — deploy to compose/ecs/eks with one configuration file'),
        epilog=(
            tr('사용 순서\n  첫 설치:   init → bootstrap            (한 번만)\n  변경:      configure                  (마법사)  또는  gateway.yaml 편집 → apply\n  상태 확인: doctor\n  EKS 버전:  upgrade eks --to 1.<minor>  (apply 는 버전을 바꾸지 않음)\n  삭제:      teardown\n\n상세: 각 명령 뒤에 --help (예: ./deploy apply --help)', 'Order of use\n  First install: init → bootstrap (once)\n  Change: configure (wizard) or edit gateway.yaml → apply\n  Status: doctor\n  EKS version: upgrade eks --to 1.<minor> (apply does not change the version)\n  Delete: teardown\n\nDetails: --help after each command (e.g. ./deploy apply --help)')
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--en", action="store_true",
                   help=(tr("모든 화면 출력을 영어로 표시 (DEPLOY_LANG=en 과 동일)",
                            "Show all screen output in English (same as DEPLOY_LANG=en)")
                         if english_enabled() else argparse.SUPPRESS))
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("init", help=tr('[처음 한 번] 질문에 답해 gateway.yaml 생성', '[First time] Answer questions to create gateway.yaml'))
    sp.add_argument("--out", default="")
    sp.add_argument("--force", action="store_true")
    sp.set_defaults(fn=cmd_init)

    sp = sub.add_parser("configure",
                        help=tr('[일상 변경] 항목을 골라 값을 물어보고 저장·배포까지 해주는 마법사', '[Daily changes] Wizard to review values, save them, and optionally deploy'))
    sp.add_argument("--config", default=str(DEFAULT_CONFIG))
    sp.add_argument("--no-apply", action="store_true",
                    help=tr('설정만 저장하고 배포는 안 함', 'Save settings only, do not deploy'))
    sp.add_argument("--context", default="",
                    help=tr('eks: apply 시 쓸 kubeconfig context', 'eks: kubeconfig context to use when applying'))
    sp.set_defaults(fn=cmd_configure)

    sp = sub.add_parser("validate", help=tr('[고급] yaml 검증만 — configure/apply도 시작 시 자동 검증하므로 보통 생략', '[Advanced] Validate yaml only — configure/apply already validate on startup'))
    sp.add_argument("--config", default=str(DEFAULT_CONFIG))
    sp.set_defaults(fn=cmd_validate)

    sp = sub.add_parser("render", help=tr('[고급] 배포 산출물(helm values/compose/tfvars)만 생성 — apply가 내부에서 호출하므로 보통 생략', '[Advanced] Generate deployment artifacts only (helm values/compose/tfvars) — apply renders internally'))
    sp.add_argument("--config", default=str(DEFAULT_CONFIG))
    sp.set_defaults(fn=cmd_render)

    sp = sub.add_parser("apply", help=tr('[변경 적용] gateway.yaml을 그대로 배포 — yaml을 직접 편집했거나 CI에서 쓰는 경로', '[Apply changes] Deploy gateway.yaml as written — for hand-edited yaml or CI'))
    sp.add_argument("--config", default=str(DEFAULT_CONFIG))
    sp.add_argument("--build", action="store_true",
                    help=tr('이미지 빌드 포함 — compose 는 compose --build, eks 는 변경분 서비스를 ECR 에 빌드+push 하고 핀 갱신', 'Include image builds — compose: compose --build; eks: build and push changed services to ECR and update image pins'))
    sp.add_argument("--all", dest="build_all", action="store_true",
                    help=tr('eks --build 와 함께 — 변경 감지 없이 전체 서비스 리빌드', 'With eks --build — rebuild all services without change detection'))
    sp.add_argument("--plan", action="store_true",
                    help=tr('변경 계획만 보여주고 적용하지 않음', 'Show the change plan without applying it'))
    sp.add_argument("-y", "--yes", action="store_true",
                    help=tr('적용 전 확인 프롬프트 생략 (CI/자동화)', 'Skip the apply confirmation prompt (CI/automation)'))
    sp.add_argument("--context", default="",
                    help=tr('eks: kubeconfig context (미지정 시 현재 context — 여러 클러스터가 있으면 명시 권장)', 'eks: kubeconfig context (defaults to the current context — set it explicitly if you have multiple clusters)'))
    sp.set_defaults(fn=cmd_apply)

    sp = sub.add_parser("bootstrap",
                        help=tr('[처음 한 번] 신규 설치 — 인프라·시크릿·이미지 빌드·Cognito까지 전체 순서 (이후 변경은 apply)', '[First time] New installation — infrastructure, secrets, image builds, and Cognito (use apply for later changes)'))
    sp.add_argument("--config", default=str(DEFAULT_CONFIG))
    sp.add_argument("--plan", action="store_true",
                    help=tr('단계 계획만 보여주고 실행하지 않음', "Show the step plan without running it"))
    sp.add_argument("-y", "--yes", action="store_true",
                    help=tr('확인 프롬프트 생략 (CI/자동화)', 'Skip confirmation prompt (CI/Automation)'))
    sp.add_argument("--context", default="",
                    help=tr('eks: kubeconfig context (미지정 시 현재 context)', 'eks: kubeconfig context (current context if not specified)'))
    sp.set_defaults(fn=cmd_bootstrap)

    sp = sub.add_parser("doctor", help=tr('[상태 확인] 배포가 살아있는지·yaml과 실제가 어긋났는지 점검 (--capture: 기존 배포를 읽어 yaml 역생성)', '[Status] Check deployment health and drift from yaml (--capture: reverse-generate yaml from an existing deployment)'))
    sp.add_argument("--config", default=str(DEFAULT_CONFIG))
    sp.add_argument("--capture", action="store_true",
                    help=tr('기존 배포 상태를 읽어 gateway.yaml 후보를 역생성', 'Read the existing deployment and reverse-generate a gateway.yaml candidate'))
    sp.add_argument("--target", choices=["compose", "ecs", "eks"], default="",
                    help=tr('capture 대상 backend (미지정 시 자동 판별)', 'Capture target backend (automatically determined if not specified)'))
    sp.add_argument("--namespace", default="", help=tr('eks capture 용 k8s namespace', 'k8s namespace for eks capture'))
    sp.add_argument("--release", default="", help=tr('eks capture 용 helm release 이름', 'helm release name for eks capture'))
    sp.add_argument("--context", default="", help=tr('eks capture 용 kubeconfig context', 'kubeconfig context for eks capture'))
    sp.add_argument("--gen-dir", default="", help=tr('capture 할 산출물 디렉토리', 'Output directory to capture'))
    sp.add_argument("--env-dir", default="",
                    help=tr('capture 할 terraform 환경 디렉토리 (ecs, 기본 gateway-ecs)', 'Terraform environment directory to capture (ecs, default gateway-ecs)'))
    sp.add_argument("--region", default="", help=tr('capture 용 AWS 리전 (ecs)', 'AWS Region (ecs) for capture'))
    sp.add_argument("--out", default="", help=tr('capture 결과 쓸 경로', 'Path to write capture results'))
    sp.add_argument("--interactive", action="store_true",
                    help=tr('기존 config 와 다른 항목을 absorb/keep/skip 선택', 'Choose absorb/keep/skip for each item that differs from the existing config'))
    sp.set_defaults(fn=cmd_doctor)

    sp = sub.add_parser("client-values",
                        help=tr('[직원 온보딩] 직원 PC에 붙여넣을 env 4줄을 출력해 전달', '[Employee onboarding] Print the four env lines employees paste into their PC'))
    sp.add_argument("--config", default=str(DEFAULT_CONFIG))
    sp.set_defaults(fn=cmd_client_values)

    sp = sub.add_parser("teardown",
                        help=tr('[위험] 배포 삭제 — 이 도구가 만든 범위만 지움 (실행 전 환경 이름을 직접 입력해야 함)', '[DANGER] Delete the deployment — only resources owned by this tool (requires typing the environment name)'))
    sp.add_argument("--config", default=str(DEFAULT_CONFIG))
    sp.add_argument("-y", "--yes", action="store_true",
                    help=tr('확인 생략 (CI/스크립트용 — 주의)', 'Skip confirmation (for CI/script — caution)'))
    sp.add_argument("--purge", action="store_true",
                    help=tr('compose: 볼륨까지 삭제 — postgres DB 데이터 영구 삭제', 'compose: also delete volumes — permanently deletes postgres DB data'))
    sp.add_argument("--infra", action="store_true",
                    help=tr('eks: terraform env 의 인프라까지 삭제 (EKS·Aurora·VPC 등 전부)', 'eks: Delete terraform env infrastructure (EKS, Aurora, VPC, etc.)'))
    sp.add_argument("--context", default="", help="eks backend: kubeconfig context")
    sp.set_defaults(fn=cmd_teardown)

    sp = sub.add_parser(
        "upgrade",
        help=tr('[위험] eks 클러스터/애드온 홉 단위 업그레이드 — apply 는 버전을 바꾸지 않음', '[DANGER] Upgrade the EKS cluster/add-ons one hop at a time — apply does not change versions'))
    sp.add_argument("component", choices=["eks"],
                    help=tr('업그레이드 대상 (현재 eks 만 지원)', 'Upgrade target (only eks is supported for now)'))
    sp.add_argument("--to", default="",
                    help=tr('목표 버전 1.<minor> — 미지정 시 gateway.yaml infra.eks_version', 'Target version 1.<minor> — defaults to gateway.yaml infra.eks_version'))
    sp.add_argument("--plan", action="store_true",
                    help=tr('홉 계획과 애드온 기본 버전만 출력 (변경 없음)', 'Print only the hop plan and default addon versions (no changes)'))
    sp.add_argument("-y", "--yes", action="store_true",
                    help=tr('홉 실행 확인 생략 (CI 용 — 파드 재생성이 홉마다 발생)', 'Skip the per-hop confirmation (for CI — pods are recreated on every hop)'))
    sp.add_argument("--context", default="",
                    help=tr('kubectl context — 파드 재생성 시 명시 지정', 'kubectl context — set it explicitly for pod recreation'))
    sp.add_argument("--config", default=str(DEFAULT_CONFIG))
    sp.set_defaults(fn=cmd_upgrade)

    args = p.parse_args(argv)
    try:
        return args.fn(args)
    except (Cancelled, KeyboardInterrupt):
        console.print(tr('\n[yellow]취소됨', '\n[yellow]Cancelled'))
        return 130
    except Exception as exc:
        # 사용자 대면용 오류는 traceback 없이 출력 — 나머지는 버그라 노출
        from .capture import CaptureError
        if isinstance(exc, (CaptureError, schema.SchemaError)):
            console.print(f"[red]{exc}")
            return 1
        if isinstance(exc, (ValueError, KeyError)):
            # render/스키마 경로의 데이터 오류 — traceback 보다 메시지가 낫다
            console.print(tr('[red]처리 실패: {0}', '[red]Failed: {0}', exc))
            return 1
        raise


if __name__ == "__main__":
    sys.exit(main())
