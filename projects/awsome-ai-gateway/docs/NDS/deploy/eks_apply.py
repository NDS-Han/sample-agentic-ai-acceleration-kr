# Copyright 2026 © Amazon.com and Affiliates: This deliverable is considered Developed Content as defined in the AWS Service Terms.
"""eks backend apply — terraform output → helm upgrade --install.

install-eks.sh 와 같은 계약:
  values 레이어 = chart 기본 → env overlay → gen/<env>/eks/values.yaml(최종)
  --set 동적값 = terraform output(ecr/aurora/redis/IRSA/cognito/body-log)
  migration    = chart 의 pre-upgrade hook Job — 자동 실행, 실패 시 upgrade 실패
  rollback     = helm4 --rollback-on-failure / helm3 --atomic + --cleanup-on-fail

2-phase URL: domain=none 이면 첫 upgrade 후 live ingress 의 ALB hostname 을 읽어
adminUi.nextauthUrl 을 --set 으로 한 번 더 upgrade (install-eks.sh 의
phase-2 와 동일 — --set 은 릴리스 values 에 누적되지 않으므로 매번 주입).
"""
from __future__ import annotations

import difflib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import yaml

from .schema import GatewayConfig, _K8S_NAME_RE
from . import chatagent, pricinglambda, saml_email, websearch
from .i18n import tr


def _run(argv: list[str], *, cwd: Path | None = None, capture: bool = False) -> subprocess.CompletedProcess:
    print(f"$ {' '.join(str(a) for a in argv)}", file=sys.stderr)
    try:
        r = subprocess.run([str(a) for a in argv], cwd=cwd, capture_output=capture, text=True)
    except FileNotFoundError:
        raise SystemExit(tr('{0} 명령을 못 찾았습니다 — helm/kubectl/terraform 설치와 PATH 확인 필요', '{0} Command not found — Need to install helm/kubectl/terraform and check PATH', argv[0]))
    if r.returncode != 0:
        if capture:
            print(r.stdout)
            print(r.stderr, file=sys.stderr)
        raise SystemExit(tr('명령 실패 ({0}): {1}', 'Command failure ({0}): {1}', r.returncode, ' '.join(str(a) for a in argv)))
    return r


def load_meta(gen_dir: Path, repo_root: Path | None = None) -> dict:
    p = gen_dir / "deploy.yaml"
    if not p.exists():
        raise SystemExit(tr('{0} 없음 — 먼저 `deploy render` 를 실행하십시오', '{0} None — run `deploy render` first', p))
    meta = yaml.safe_load(p.read_text()) or {}
    if not isinstance(meta, dict):
        raise SystemExit(tr('{0} 가 매핑 문서가 아닙니다 — `deploy render` 로 재생성하십시오', '{0} is not a mapping document — recreate it with `deploy render`', p))
    missing = [k for k in ("release", "namespace", "chart") if not meta.get(k)]
    if missing:
        raise SystemExit(tr('{0} 가 불완전합니다({1} 없음) — `deploy render` 로 재생성하십시오', '{0} is incomplete (no {1}) — recreate it with `deploy render`', p, ', '.join(missing)))
    # gen 파일은 디스크와 변경 명령 사이의 유일한 경계다 — 손편집된
    # deploy.yaml 이 임의 chart/env_dir/이름으로 helm·terraform 을 돌리지
    # 못하게 값 형식을 검증한다.
    for key in ("release", "namespace"):
        if not _K8S_NAME_RE.fullmatch(str(meta[key])):
            raise SystemExit(tr("{0} 의 {1} '{2}' 이 DNS-1123 형식이 아닙니다 — `deploy render` 로 재생성하십시오", "{1} '{2}' in {0} is not in DNS-1123 format — regenerate with `deploy render`", p, key, meta[key]))
    if repo_root:
        # 최소 계약: chart 는 repo 안의 상대 경로 — 절대경로/../ 이탈은 거부.
        # deployment/charts 디렉터리가 있으면 그 아래로도 좁힌다(표준
        # 레이아웃을 벗어난 차트는 render 가 만들지 않는다).
        root = Path(repo_root).resolve()
        try:
            chart_abs = (root / str(meta["chart"])).resolve()
            chart_abs.relative_to(root)
            charts_root = (root / "deployment" / "charts").resolve()
            if charts_root.is_dir():
                chart_abs.relative_to(charts_root)
        except (ValueError, OSError):
            raise SystemExit(tr("{0} 의 chart '{1}' 이 repo/deployment/charts 밖을 가리킵니다 — `deploy render` 로 재생성하십시오", "Chart '{1}' in {0} points outside repo/deployment/charts — recreate it with `deploy render`", p, meta['chart'])) from None
    # values 레이어 파일이 실제 있는지 — 없으면 helm 이 apply 중간에 죽는다
    layers = meta.get("values_layers") or []
    if not isinstance(layers, list):
        raise SystemExit(tr('{0} 의 values_layers 가 리스트가 아닙니다 — `deploy render` 로 재생성하십시오', 'values_layers in {0} is not a list — recreate it with `deploy render`', p))
    for layer in layers:
        lp = Path(layer)
        if not lp.is_absolute() and repo_root:
            lp = repo_root / lp
        if not lp.exists():
            raise SystemExit(tr('values layer 없음: {0} — `deploy render` 로 재생성하십시오', 'No values \u200b\u200blayer: {0} — regenerate with `deploy render`', layer))
    return meta


def _run_quiet(argv: list[str], *, cwd: Path | None = None,
               timeout: int = 60) -> subprocess.CompletedProcess:
    """best-effort 조회용 — 바이너리 부재/타임아웃을 traceback 대신 rc≠0 으로."""
    try:
        return subprocess.run(argv, cwd=cwd, capture_output=True, text=True,
                              timeout=timeout)
    except FileNotFoundError:
        return subprocess.CompletedProcess(argv, 127, "",
                                           tr('{0} 명령을 못 찾았습니다', '{0} Command not found', argv[0]))
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(argv, 124, "",
                                           tr('{0} 응답 없음({1}s)', '{0} No response ({1}s)', argv[0], timeout))


_MANIFEST_CACHE: dict[tuple[str, str, str], list[dict]] = {}


def _release_manifest_docs(meta: dict, context: str = "") -> list[dict]:
    """helm release 에 기록된 매니페스트 — 라이브 오브젝트와 달리 네임스페이스
    쓰기 권한자가 위조할 수 없는 소유 증명이다. app.kubernetes.io/instance
    라벨은 공격자가 자유롭게 찍을 수 있어 '우리 release 소유' 판정엔 못 쓴다.
    한 apply 에서 여러 헬퍼가 부르므로 (release,ns,context) 단위로 캐시."""
    key = (str(meta.get("release") or ""), str(meta.get("namespace") or ""),
           context)
    if key in _MANIFEST_CACHE:
        return _MANIFEST_CACHE[key]
    docs: list[dict] = []
    argv = ["helm", "get", "manifest", key[0], "-n", key[1]]
    if context:
        argv += ["--kube-context", context]
    r = _run_quiet(argv, timeout=30)
    if r.returncode != 0:
        # 실패는 캐시하지 않는다 — fresh install(릴리스 부재)이나 일시적
        # context 단절을 [] 로 굳히면 upgrade 후 조회가 전부 빈 값을 돌려
        # 2-phase nextauthUrl·Route53 레코드·live env 보존이 통째로 스킵된다.
        return docs
    for chunk in (r.stdout or "").split("\n---"):
        try:
            d = yaml.safe_load(chunk)
        except Exception:
            continue
        if isinstance(d, dict) and isinstance(d.get("kind"), str):
            docs.append(d)
    _MANIFEST_CACHE[key] = docs
    return docs


def _invalidate_manifest_cache(meta: dict, context: str = "") -> None:
    """helm upgrade/uninstall 직후 — 기록이 바뀌었으니 다음 조회는 다시 읽는다."""
    _MANIFEST_CACHE.pop((str(meta.get("release") or ""),
                         str(meta.get("namespace") or ""), context), None)


def _pending_teardown_path(gen_dir: Path) -> Path:
    return gen_dir / ".pending-provisioner-teardown"


def _pending_teardown(gen_dir: Path) -> set[str]:
    """이전 apply 의 off-teardown 실패 마커 — upgrade 가 라이브 env 증거를
    지워도 다음 apply 가 유료 리소스를 재시도할 수 있게 하는 유일한 흔적."""
    try:
        return {l.strip() for l in _pending_teardown_path(gen_dir)
                .read_text().splitlines() if l.strip()}
    except OSError:
        return set()


def _mark_pending(gen_dir: Path, key: str, failed: bool) -> None:
    """off-teardown 실패/해제 기록 — 이 파일은 teardown 재시도의 유일한
    증거일 수 있으므로(live env 는 upgrade 가 지움) 기록 실패를 침묵시키면
    유료 Gateway/Lambda/Runtime 이 경고 없이 고아화된다."""
    p = _pending_teardown_path(gen_dir)
    cur = _pending_teardown(gen_dir)
    (cur.add if failed else cur.discard)(key)
    try:
        if cur:
            # 원자 교체 — 크래시/동시 apply 가 반쯤 쓴 파일을 읽지 않게.
            fd, tmp = tempfile.mkstemp(dir=str(gen_dir), prefix=".pending-",
                                       suffix=".tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.write("\n".join(sorted(cur)) + "\n")
                os.chmod(tmp, 0o600)
                os.replace(tmp, p)
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
        elif p.exists():
            p.unlink()
    except OSError as exc:
        print(tr('⚠ teardown 재시도 마커 {0} 기록 실패({1}) — 실패한 프로비저너 리소스가 추적되지 않습니다', '⚠ teardown retry marker {0} record failed ({1}) — failed provisioner resources are not tracked', p, exc), file=sys.stderr)


def _release_kind_names(meta: dict, kind: str, context: str = "") -> set[str]:
    return {((d.get("metadata") or {}).get("name") or "")
            for d in _release_manifest_docs(meta, context)
            if d.get("kind") == kind} - {""}


def _live_deploy_env(meta: dict, deploy_suffix: str, var: str,
                     context: str = "") -> str:
    """라이브 deployment 의 env 값 — 조회 실패·미설정 시 "".

    fullnameOverride 시 deployment 이름이 {override}-<svc> 라 release 이름
    고정 조회는 못 찾는다 — instance+component 라벨로 고른다 (차트가 둘 다
    찍는다). 라벨 없는 레거시는 이름 접미 폴백.

    라이브 deployment 라벨은 네임스페이스 쓰기 권한자가 위조할 수 있다 —
    instance 라벨을 찍은 공격자 deploy 가 --set 에 콤마 주입(env value 를
    두 번째 키로 갈라 차트 values 를 주조)하거나 외부 URL 을 심는다.
    release 매니페스트(helm 기록)에서만 읽는다 — 거기 없으면 신뢰 불가."""
    names = _release_kind_names(meta, "Deployment", context)
    # 같은 접미사의 deployment 가 둘 이상이면 set 순회가 비결정적 — 짧은
    # 이름(정규 {fullname}-svc)을 우선해 결정적으로 고른다.
    cands = sorted((n for n in names if n.endswith(f"-{deploy_suffix}")),
                   key=lambda n: (len(n), n))
    target_name = cands[0] if cands else ""
    if not target_name:
        return ""
    for d in _release_manifest_docs(meta, context):
        if d.get("kind") != "Deployment" or (
                (d.get("metadata") or {}).get("name") != target_name):
            continue
        containers = (((d.get("spec") or {}).get("template") or {})
                      .get("spec") or {}).get("containers") or []
        # 사이드카(otel 등)가 containers[0] 이면 앱 env 가 아니라 사이드카 env 를
        # 읽어 보존값이 빈다 — 논리 서비스명 컨테이너를 우선 고른다
        # (capture/doctor 와 같은 규칙)
        app = next((c for c in containers
                    if isinstance(c, dict)
                    and c.get("name") == deploy_suffix), None) \
            or (containers[0] if containers else {})
        env = app.get("env") or []
        return next((str(e.get("value") or "") for e in env
                     if isinstance(e, dict) and e.get("name") == var), "")
    return ""


def tf_outputs(env_dir: Path) -> dict:
    r = _run_quiet(["terraform", "output", "-json"], cwd=env_dir, timeout=120)
    if r.returncode != 0:
        return {}
    try:
        return {k: v.get("value") for k, v in json.loads(r.stdout or "{}").items()}
    except json.JSONDecodeError:
        return {}


def _aws_account_id(region: str) -> str:
    r = _run_quiet(["aws", "sts", "get-caller-identity", "--query", "Account",
                    "--output", "text", "--region", region], timeout=30)
    return r.stdout.strip() if r.returncode == 0 else ""


def _migration_image(cfg: GatewayConfig, meta: dict, gen_dir: Path,
                     repo_root: Path) -> str:
    """psql 이 든 migration 이미지의 풀 URI — helm values 레이어(base → overlay
    → gen, last-wins)를 그대로 병합해 실제 배포되는 이미지와 동일한 URI 를 만든다.
    레지스트리는 global.imageRegistry → images.registry → ECR 추론 순."""
    layers = [repo_root / "deployment/charts/llm-gateway/values.yaml"]
    for layer in meta.get("values_layers", []):
        lp = Path(layer)
        layers.append(lp if lp.is_absolute() else repo_root / lp)
    repo, tag, registry = "llm-gateway/migration", "", ""
    for lp in layers:
        if not lp.exists():
            continue
        try:
            v = yaml.safe_load(lp.read_text()) or {}
        except (OSError, UnicodeDecodeError, yaml.YAMLError):
            continue
        if not isinstance(v, dict):
            continue  # 리스트/스칼라 문서 — .get 호출 시 AttributeError
        mig = v.get("migration") or {}
        if not isinstance(mig, dict):
            mig = {}
        mig_img = mig.get("image") or {}
        if not isinstance(mig_img, dict):
            mig_img = {}
        repo = mig_img.get("repository") or repo
        tag = mig_img.get("tag") or tag
        g = v.get("global") or {}
        registry = (g.get("imageRegistry")
                    if isinstance(g, dict) else None) or registry
    # helm 실효값과 같은 우선순위 — images.registry 지정 시 gen 레이어에
    # 기록돼 병합값에 이미 반영된다. 비어 있으면 apply 가 --set 으로 sts 추론
    # registry 를 주입하므로 레이어 병합값(스캐폴드된 dev 잔재일 수 있음)보다
    # 그쪽이 우선한다.
    if cfg.images.registry:
        registry = cfg.images.registry
    else:
        acct = _aws_account_id(cfg.aws.region)
        if acct:
            registry = f"{acct}.dkr.ecr.{cfg.aws.region}.amazonaws.com"
    if not registry or not tag:
        return ""  # 프로비저너가 비밀번호 단계를 건너뛰고 경고를 낸다
    return f"{registry}/{repo}:{tag}"


def dynamic_set_args(cfg: GatewayConfig, outs: dict, region: str) -> list[str]:
    """install-eks.sh 의 SET_ARGS 와 동일한 --set 목록 (terraform output 기반)."""
    args: list[str] = []
    if not cfg.images.registry:
        account = _aws_account_id(region)
        if account:
            args += ["--set", f"global.imageRegistry={account}.dkr.ecr.{region}.amazonaws.com"]
        else:
            print(tr('⚠ aws sts 조회 실패 — images.registry 미지정인데 ECR 자동 추론을 못했습니다. 차트 기본 registry 가 쓰일 수 있습니다.', '⚠ aws sts search failed — images.registry was not specified, but automatic inference of ECR \u200b\u200bfailed. Chart default registry can be used.'),
                  file=sys.stderr)

    aurora = outs.get("application_db_endpoint") or outs.get("aurora_endpoint")
    if aurora:
        args += ["--set", f"database.external.host={aurora}"]
    # install-eks.sh 계약 — output 이 없으면 차트 기본 "gateway" 로 수렴한다
    args += ["--set",
             f"database.external.name={outs.get('aurora_database_name') or 'gateway'}"]

    # RDS 관리형 master 시크릿(rds!cluster-<uuid>) — ESO 가 직접 읽게 해
    # 로테이션 드리프트를 원천 차단한다(fill-org-values.sh 와 같은 계약).
    # 비어 두면 ExternalSecret 이 /db 의 없는 master_password 를 조회해
    # SecretSyncedError → 시크릿 전체 미생성 → 신규 설치가 기동 불가(R24-H1).
    master_arn = outs.get("aurora_master_user_secret_arn")
    if master_arn:
        m = re.search(r":secret:(rds!cluster-[0-9a-f-]+)-[A-Za-z0-9]{6}$",
                      master_arn)
        if m:
            args += ["--set",
                     f"database.external.masterPasswordRemoteKey={m.group(1)}",
                     "--set",
                     "database.external.masterPasswordRemoteProperty=password"]
        else:
            print(tr('⚠ aurora_master_user_secret_arn 의 형식이 예상과 다릅니다 ({0}) — masterPasswordRemoteKey 미주입, ExternalSecret 이 /db:master_password fallback 으로 실패할 수 있습니다', '⚠ aurora_master_user_secret_arn has a different format than expected ({0}) — masterPasswordRemoteKey not injected, ExternalSecret may fail with /db:master_password fallback', master_arn), file=sys.stderr)
    if outs.get("elasticache_endpoint"):
        args += ["--set", f"redis.external.host={outs['elasticache_endpoint']}",
                 "--set", "redis.external.tls=true"]

    for svc, key in (("gatewayProxy", "gateway_proxy_role_arn"),
                     ("adminApi", "admin_api_role_arn")):
        arn = outs.get(key)
        if arn:
            args += ["--set-string",
                     f"{svc}.serviceAccount.annotations.eks\\.amazonaws\\.com/role-arn={arn}"]

    # notification-worker SES IRSA (install-eks.sh R24-S7 와 동일) — provider=ses
    # 인데 role 이 없으면 SA 에 자격이 없어 발송이 전량 실패한다.
    if cfg.features.notifications.provider == "ses":
        ses_arn = outs.get("notification_worker_ses_role_arn")
        if ses_arn:
            args += ["--set-string",
                     f"notificationWorker.serviceAccount.annotations.eks\\.amazonaws\\.com/role-arn={ses_arn}"]
        else:
            print(tr('⚠ notifications.provider=ses 인데 terraform output 에 notification_worker_ses_role_arn 이 없습니다 — SES 발송이 실패합니다. enable_notification_ses=true 로 인프라를 apply 했는지 확인하세요', '⚠ notifications.provider=ses but notification_worker_ses_role_arn is missing in terraform output — SES dispatch fails. Make sure you apply the infrastructure with enable_notification_ses=true'),
                  file=sys.stderr)

    issuer = outs.get("cognito_issuer_url")
    if issuer and not cfg.oidc.enabled and not cfg.domain.name:
        # domain 없는 ALB 는 http — Cognito 콜백은 https(localhost 제외)만
        # 허용이라 hosted-UI 플로우가 물리적으로 불가. 여기에 OIDC 를 배선하면
        # hosted-UI 는 redirect_mismatch, admin-api 삼중가드가 dev 토큰까지
        # 거부해 완전 잠김 — 배선하지 않고 인증 경로를 명시한다.
        print(tr('⚠ terraform 이 Cognito 를 만들었지만 domain.name 이 없어 OIDC 를 배선하지 않습니다 — hosted-UI 콜백은 https 전용이라 http ALB 에선 로그인이 불가합니다. admin 접근 경로를 하나 선택하세요: (a) domain 을 부착해 OIDC 사용 (권장), (b) features.dev_login=true — 단 dev 토큰은 서명이 없어 인터넷 노출 ALB 에서는 위험하니 인그레스 CIDR 제한과 함께 임시로만 사용하세요', '⚠ Terraform built Cognito, but it does not wire up OIDC because there is no domain.name — the hosted-UI callback is https-only, so logging in is not possible from an http ALB. Select one admin access path: (a) use OIDC by attaching domain (recommended), (b) features.dev_login=true — However, since dev tokens are unsigned, they are dangerous in Internet-exposed ALBs, so use them only temporarily with Ingress CIDR restrictions.'), file=sys.stderr)
    elif issuer and not cfg.oidc.enabled:
        # yaml 에 oidc 가 없어도 terraform 이 Cognito 를 만들었으면 활성화 — 기존
        # 스크립트 계약. 단 admin-ui 까지 같은 OIDC 로 맞추지 않으면 admin-api=OIDC /
        # admin-ui=dev-login 의 비일관 배포가 된다 — terraform output 으로 양쪽을
        # 함께 배선하고, client_id 가 없으면 일관 상태를 만들 수 없으니 실패시킨다.
        client_id = outs.get("cognito_client_id")
        if not client_id:
            raise SystemExit(
                tr('terraform 이 Cognito 를 만들었지만 cognito_client_id output 이 없습니다 — 일관된 OIDC 상태를 만들 수 없습니다. gateway.yaml 의 oidc: issuer_url/client_id/authorize_url/token_url 을 채우세요', 'terraform created Cognito, but there is no cognito_client_id output — it cannot create consistent OIDC state. Fill in oidc: issuer_url/client_id/authorize_url/token_url in gateway.yaml')
            )
        hosted = outs.get("cognito_hosted_ui_domain")
        print(tr('⚠ gateway.yaml 의 oidc 가 비어 있는데 terraform 이 Cognito 를 만들어 둔 상태입니다 — terraform output 으로 admin-api/admin-ui 양쪽에 OIDC 를 배선합니다 (의도가 아니면 gateway.yaml 에 oidc: 를 채우세요)', '⚠ oidc in gateway.yaml is empty, but terraform has created Cognito — wire OIDC to both admin-api/admin-ui with terraform output (if not intended, fill in oidc: in gateway.yaml)'),
              file=sys.stderr)
        args += ["--set", "adminApi.oidc.enabled=true",
                 "--set", f"adminApi.oidc.issuerUrl={issuer}",
                 "--set", f"adminApi.oidc.audience={client_id}",
                 "--set", "adminApi.oidc.providerName=oidc:cognito",
                 "--set", "adminApi.oidc.groupsClaim=cognito:groups",
                 "--set", "adminUi.env.DEV_LOGIN_ENABLED=false",
                 "--set", f"adminUi.env.OIDC_CLIENT_ID={client_id}"]
        if hosted:
            args += ["--set",
                     f"adminUi.env.OIDC_AUTHORIZE_URL=https://{hosted}/oauth2/authorize",
                     "--set",
                     f"adminUi.env.OIDC_TOKEN_URL=https://{hosted}/oauth2/token"]

    if (not cfg.oidc.enabled and not cfg.domain.name
            and not cfg.features.dev_login
            and not (issuer and outs.get("cognito_client_id"))):
        # OIDC 도메인도 없고 dev-login 도 꺼진 배포 — admin-ui 는 dev-login
        # 화면을 띄우지만 admin-api 가 dev 토큰을 거부해 실질 로그인 경로가
        # 없다. 배포 자체는 유효하니 경고만 (자동 활성화는 인터넷 노출 ALB 에
        # 서명 없는 토큰을 여는 셈이라 하지 않는다).
        print(tr('⚠ 작동하는 admin 로그인 경로가 없습니다 — oidc 미설정, domain.name 없음, features.dev_login=false. 다음 중 하나를 선택하세요: (a) domain 부착 + oidc 설정 (권장), (b) features.dev_login=true — dev 토큰은 서명이 없어 인터넷 노출 ALB 에선 인그레스 CIDR 제한과 함께 임시로만', '⚠ No working admin login path — oidc not set, domain.name missing, features.dev_login=false. Choose one of the following: (a) attach domain + set oidc (recommended), (b) features.dev_login=true — dev tokens are unsigned and are only temporary in internet-exposed ALBs with ingress CIDR restrictions.'), file=sys.stderr)

    if cfg.features.body_logging:
        if outs.get("body_log_firehose_stream"):
            args += ["--set",
                     f"gatewayProxy.env.FIREHOSE_STREAM_NAME={outs['body_log_firehose_stream']}"]
        if outs.get("body_log_bucket"):
            args += ["--set",
                     f"gatewayProxy.env.BODY_LOG_S3_BUCKET={outs['body_log_bucket']}",
                     # 본문 뷰어 — 읽기는 admin-api 가 수행하므로 버킷 이름을 같이 준다
                     "--set",
                     f"adminApi.env.BODY_LOG_S3_BUCKET={outs['body_log_bucket']}"]

    # admin-ui 브랜드명 — compose(environment)/ecs(taskdef env)와 같은 선언
    # 계약: effective_name(선언 또는 기본값)을 항상 명시 주입해 helm values 에
    # 남긴다 — capture 가 adminUi.env 에서 역생성할 수 있게 하는 경로이기도
    # 하다. --set 은 콤마를 값 구분자로 쓰고 브랜드명은 콤마가 유효 문자라
    # \→\\, ,→\, 로 이스케이프한다 ($는 schema 가 입력 단계에서 차단).
    brand = (cfg.branding.effective_name
             .replace("\\", "\\\\").replace(",", "\\,"))
    args += ["--set-string", f"adminUi.env.ADMIN_BRAND_NAME={brand}"]
    return args


def _secret_store_ref(meta: dict, repo_root: Path) -> tuple[str, str]:
    """gen values 의 externalSecrets.secretStoreRef (name, kind) —
    없으면 차트 기본 (aws-secrets-manager, ClusterSecretStore)."""
    name, kind = "aws-secrets-manager", "ClusterSecretStore"
    # 레이어 순서대로 병합 — 뒤 레이어(gen)가 키를 선언할 때만 덮는다. 첫
    # 파싱 성공에서 break 하면 env overlay 의 커스텀 store 명이 유실된다.
    for layer in meta.get("values_layers") or []:
        lp = Path(layer)
        lp = lp if lp.is_absolute() else repo_root / lp
        try:
            vals = yaml.safe_load(lp.read_text())
            if not isinstance(vals, dict):
                continue  # 리스트/스칼라 문서 — .get 호출 시 AttributeError
            es = vals.get("externalSecrets")
            ref = (es.get("secretStoreRef")
                   if isinstance(es, dict) else None)
            if not isinstance(ref, dict):
                continue
            if ref.get("name"):
                name = str(ref["name"])
            if ref.get("kind"):
                kind = str(ref["kind"])
        except (OSError, UnicodeDecodeError, yaml.YAMLError):
            continue
    return name, kind


def ensure_cluster_secret_store(meta: dict, region: str, context: str,
                                repo_root: Path) -> None:
    """ESO 가 참조하는 ClusterSecretStore 를 보장한다 (멱등).

    terraform 은 external-secrets operator 만 설치하고 store 는 만들지 않는다 —
    legacy install-eks.sh 가 kubectl apply 로 생성하던 계약을 이관한다.
    store 이름은 gen values.yaml 의 externalSecrets.secretStoreRef.name,
    없으면 차트 기본값(aws-secrets-manager)."""
    name, kind = _secret_store_ref(meta, repo_root)
    base = ["kubectl"] + (["--context", context] if context else [])
    if _run_quiet(base + ["get", "ns", "external-secrets"],
                  timeout=15).returncode != 0:
        print(tr('ⓘ external-secrets 네임스페이스 없음 — SecretStore 보장 생략 (env terraform 이 ESO 를 설치하지 않은 구성)', 'ⓘ No external-secrets namespace — Skip SecretStore guarantee (configuration where env terraform does not have ESO installed)'),
              file=sys.stderr)
        return
    # ESO pod 준비 대기 — Fargate 콜드스타트로 수 분 걸릴 수 있다. 실패해도
    # apply 는 시도한다 (CRD 는 이미 등록됐을 수 있음).
    _run_quiet(base + ["wait", "--for=condition=Ready", "pods",
                       "-l", "app.kubernetes.io/name=external-secrets",
                       "-n", "external-secrets", "--timeout=180s"],
               timeout=200)
    # kind 는 차트 기본 ClusterSecretStore — 소문자 선언도 정규화해 manifest
    # 가 API 에서 거절되지 않게 한다.
    canon = kind.lower()
    kind = {"clustersecretstore": "ClusterSecretStore",
            "secretstore": "SecretStore"}.get(canon, kind)
    namespaced = kind != "ClusterSecretStore"
    get_argv = base + ["get", canon, name]
    if namespaced:
        get_argv += ["-n", meta["namespace"]]
    if _run_quiet(get_argv, timeout=15).returncode == 0:
        return
    if namespaced:
        # namespaced SecretStore 의 jwt.serviceAccountRef 는 같은 ns 의 SA 만
        # 가리킬 수 있다(namespace 필드가 무시됨) — external-secrets SA 를
        # 쓰는 manifest 를 만들면 인증이 영영 실패한다. 앱 SA 에는 시크릿 읽기
        # IRSA 가 없으므로 자동 프로비저닝 대상이 아니다 — 선언자가 만들어야
        # 함을 알리고 생략한다 (ExternalSecret 이 SecretSyncedError 로 상태를
        # 보여주고 doctor 가 잡는다).
        print(tr("⚠ secretStoreRef.kind={0} ('{1}') — namespaced store 는 같은 ns({2})의 IRSA ServiceAccount 가 필요해 NDS 가 자동 생성하지 않습니다. store 를 직접 만들거나 kind 를 ClusterSecretStore 로 바꾸세요 (기본 aws-secrets-manager 는 자동 보장)", "⚠ secretStoreRef.kind={0} ('{1}') — namespaced store requires an IRSA ServiceAccount with the same ns ({2}), so NDS does not automatically create it. Create your own store or change kind to ClusterSecretStore (default aws-secrets-manager is automatically guaranteed)", kind, name, meta['namespace']),
              file=sys.stderr)
        return
    manifest = f"""apiVersion: external-secrets.io/v1beta1
kind: {kind}
metadata:
  name: {name}
spec:
  provider:
    aws:
      service: SecretsManager
      region: {region}
      auth:
        jwt:
          serviceAccountRef:
            name: external-secrets
            namespace: external-secrets
"""
    try:
        r = subprocess.run(base + ["apply", "-f", "-"], input=manifest,
                           capture_output=True, text=True, timeout=60)
    except FileNotFoundError:
        raise SystemExit(tr('kubectl 명령을 못 찾았습니다 — PATH 확인 필요', 'kubectl command not found — Need to check PATH'))
    if r.returncode != 0:
        raise SystemExit(
            tr("{0} '{1}' 생성 실패 — ExternalSecret 이 동기화 되지 않습니다:\n{2}\n  수동: kubectl apply -f -  ← 위 manifest (ESO webhook 이 막으면 install-eks.sh 의 failurePolicy 우회 절차 참조)", "Failed to create {0} '{1}' — ExternalSecret is out of sync:\n{2}\n  Manually: kubectl apply -f - ← manifest above (if ESO webhook blocks, refer to the failurePolicy bypass procedure in install-eks.sh)", kind, name, (r.stderr or r.stdout or '').strip()))
    print(tr("ⓘ {0} '{1}' 생성", 'ⓘ Create {0} ‘{1}’', kind, name), file=sys.stderr)


def ensure_selfsigned_cert(env: str, region: str) -> str:
    """domain=selfsigned-temp 용 self-signed 인증서를 ACM 에 보장하고 ARN 을
    돌려준다. CN 에 env 를 넣어 재실행 때 기존 인증서를 찾아 재사용(멱등)한다.
    ALB 가 요구하는 것은 리스너 인증서뿐이라 신뢰 체인은 무관 — 브라우저
    경고는 사용자 수용 조건이다. 실패 시 빈 문자열.

    SAN 은 *.{region}.elb.amazonaws.com — 구체 ALB hostname 은 ingress 가
    생성돼야 알 수 있는데, cert 가 없으면 listen-ports 선언의 HTTPS 리스너가
    안 붙어 ALB 가 영영 안 뜬다(닭-달걀 데드락). 와일드카드 SAN 이 미래의
    어떤 ALB DNS 라벨도 커버해 ALB 존재와 무관하게 cert 를 먼저 보장한다."""
    cn = f"llm-gateway-{env}-selfsigned"
    # Status 필터 필수 — EXPIRED 등 죽은 인증서를 재사용하면 ALB 리스너 부착이
    # 거절돼 ingress sync 가 실패한다 (domain cert 의 _find_domain_cert 와
    # 같은 재사용 조건: ISSUED 만).
    r = _run_quiet(["aws", "acm", "list-certificates", "--region", region,
                    "--query", f"CertificateSummaryList[?DomainName=='{cn}'"
                               " && Status=='ISSUED'].CertificateArn | [0]",
                    "--output", "text"], timeout=30)
    arn = (r.stdout or "").strip()
    if r.returncode == 0 and arn and arn != "None":
        return arn
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        key, crt = f"{td}/key.pem", f"{td}/cert.pem"
        r = _run_quiet(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                        "-days", "3650", "-keyout", key, "-out", crt,
                        "-subj", f"/CN={cn}",
                        "-addext",
                        f"subjectAltName=DNS:*.{region}.elb.amazonaws.com"],
                       timeout=30)
        if r.returncode != 0:
            return ""
        r = _run_quiet(["aws", "acm", "import-certificate",
                        "--certificate", f"fileb://{crt}",
                        "--private-key", f"fileb://{key}",
                        "--region", region,
                        "--query", "CertificateArn", "--output", "text"],
                       timeout=30)
        return r.stdout.strip() if r.returncode == 0 else ""


def _alb_hostname_by_suffix(meta: dict, suffix: str, context: str = "") -> str:
    """인그레스 이름 끝이 suffix 인 항목의 ALB hostname (예: -gateway/-admin-ui)."""
    argv = ["kubectl", "get", "ingress", "-n", meta["namespace"], "-o", "json"]
    if context:
        argv += ["--context", context]
    r = _run_quiet(argv, timeout=60)
    if r.returncode != 0:
        return ""
    # instance 라벨은 네임스페이스 쓰기 권한자가 위조할 수 있다 — 같은 라벨을
    # 찍은 공격자 ingress 의 ALB hostname 을 채택하면 route53 UPSERT 가
    # gateway.<domain> 을 공격자 ALB 로 돌린다. release 매니페스트에 기록된
    # ingress 이름만 소유로 인정한다.
    owned = _release_kind_names(meta, "Ingress", context)
    try:
        for item in json.loads(r.stdout).get("items", []):
            md = item.get("metadata") or {}
            name = md.get("name") or ""
            # 매니페스트에 없는 ingress(외부/공격자 생성)는 배제.
            # fullnameOverride 시 이름이 {override}<suffix> 이므로 endswith 로 본다.
            if name not in owned or not name.endswith(suffix):
                continue
            lb = ((item.get("status") or {}).get("loadBalancer") or {}).get("ingress") or []
            if lb and lb[0].get("hostname"):
                return lb[0]["hostname"]
    except (json.JSONDecodeError, KeyError, IndexError):
        pass
    return ""


def _find_domain_cert(domain: str, region: str) -> tuple[str, str]:
    """*.<domain>/<domain> 을 커버하는 ACM 인증서 → (arn, status). 없으면 ("","")."""
    r = _run_quiet(["aws", "acm", "list-certificates", "--region", region,
                    "--query", "CertificateSummaryList[].CertificateArn",
                    "--output", "text"], timeout=60)
    candidates: list[tuple[str, str]] = []
    for arn in (r.stdout or "").split() if r.returncode == 0 else []:
        d = _run_quiet(["aws", "acm", "describe-certificate",
                        "--certificate-arn", arn, "--region", region,
                        "--query", "Certificate.{S:Status,SAN:SubjectAlternativeNames}",
                        "--output", "json"], timeout=30)
        try:
            c = json.loads(d.stdout or "{}")
        except json.JSONDecodeError:
            continue
        # apex SAN 만 있는 인증서는 gateway./admin./admin-api. 서브도메인을
        # 못 커버한다 — 와일드카드 SAN 필수 (없으면 잘못된 cert 가 붙는다).
        if f"*.{domain}" not in set(c.get("SAN") or []):
            continue
        candidates.append((arn, c.get("S", "")))
    if not candidates:
        return "", ""
    # 같은 도메인의 인증서가 여러 장일 수 있다(재요청·만료 잔여). list 순서는
    # 생성순이 아니므로 첫 매치를 집으면 ISSUED 를 두고 FAILED/EXPIRED 를
    # 재사용하거나, 반대로 살아있는 PENDING 대신 죽은 것을 고른다.
    for prefer in ("ISSUED", "PENDING_VALIDATION"):
        for arn, status in candidates:
            if status == prefer:
                return arn, status
    return candidates[0]


def ensure_domain_cert(domain: str, zone_id: str, region: str) -> str:
    """route53-acm: *.<domain> ACM 인증서를 보장하고 ARN 을 돌려준다.
    zone_id 가 있으면 DNS 검증 레코드도 자동 등록하고 발급을 기다린다.
    미발급이면 "" — 이번 apply 는 cert-arn 주입 없이 지나가고 다음에 재시도."""
    arn, status = _find_domain_cert(domain, region)
    if status == "ISSUED":
        return arn
    if arn and status != "PENDING_VALIDATION":
        # FAILED/EXPIRED/INACTIVE/VALIDATION_TIMED_OUT — 절대 ISSUED 가 안
        # 되는 죽은 인증서라 재사용하면 매 apply 가 3분 대기만 반복한다.
        print(tr('ⓘ 기존 인증서 상태가 {0} — 새 인증서를 요청합니다', 'ⓘ Existing certificate status is {0} — Request a new certificate', status),
              file=sys.stderr)
        arn = ""
    if not arn:
        r = _run_quiet(["aws", "acm", "request-certificate",
                        "--domain-name", f"*.{domain}",
                        "--subject-alternative-names", domain,
                        "--validation-method", "DNS", "--region", region,
                        "--query", "CertificateArn", "--output", "text"],
                       timeout=60)
        arn = (r.stdout or "").strip()
        if r.returncode != 0 or not arn:
            print(tr('⚠ ACM request-certificate 실패: {0}', '⚠ ACM request-certificate failed: {0}', r.stderr[:200]),
                  file=sys.stderr)
            return ""
    if not zone_id:
        print(tr('ⓘ domain.zone_id 가 없어 인증서 검증 CNAME 을 수동 등록해야 합니다 (등록 후 다음 apply 에 자동 부착)', 'ⓘ Since there is no domain.zone_id, you must manually register the certificate verification CNAME (automatically attached to the next apply after registration)'), file=sys.stderr)
        return ""
    recs = []
    for _ in range(6):  # ACM 이 DVO 를 채우는 데 수 초 — 빈 응답은 재시도
        d = _run_quiet(["aws", "acm", "describe-certificate",
                        "--certificate-arn", arn, "--region", region,
                        "--query", "Certificate.DomainValidationOptions[].ResourceRecord",
                        "--output", "json"], timeout=30)
        try:
            recs = [x for x in json.loads(d.stdout or "[]") if x]
        except json.JSONDecodeError:
            recs = []
        if recs:
            break
        time.sleep(3)
    changes = [{"Action": "UPSERT",
                "ResourceRecordSet": {"Name": rec["Name"], "Type": rec["Type"],
                                      "TTL": 300,
                                      "ResourceRecords": [{"Value": rec["Value"]}]}}
               for rec in recs if rec.get("Name")]
    if changes:
        _run_quiet(["aws", "route53", "change-resource-record-sets",
                    "--hosted-zone-id", zone_id,
                    "--change-batch", json.dumps({"Changes": changes})], timeout=60)
    for _ in range(18):  # 최대 ~3분
        time.sleep(10)
        s = _run_quiet(["aws", "acm", "describe-certificate",
                        "--certificate-arn", arn, "--region", region,
                        "--query", "Certificate.Status", "--output", "text"],
                       timeout=30)
        if (s.stdout or "").strip() == "ISSUED":
            return arn
    print(tr('ⓘ 인증서 검증이 진행 중입니다 — 다음 apply 에 자동 부착됩니다', 'ⓘ Certificate verification is in progress — it will be automatically attached to the next apply'),
          file=sys.stderr)
    return ""


def ensure_domain_records(cfg: GatewayConfig, meta: dict, context: str = "") -> None:
    """route53-acm: gateway./admin./admin-api.<domain> A alias 를 live ALB 로
    upsert 한다. zone_id 없으면 수동 등록 안내만."""
    if not cfg.domain.zone_id:
        print(tr('ⓘ domain.zone_id 없음 — host 3개의 DNS 레코드는 수동 등록입니다', 'ⓘ No domain.zone_id — host 3 DNS records are manual registration'),
              file=sys.stderr)
        return
    # domain.hosts 선언 호스트를 소유한다 — render 의 ingress 와 같은 계약
    # (선언 없으면 파생 네이밍). 파생만 upsert 하면 선언 호스트엔 DNS 가
    # 안 생기고 파생 호스트만 무용하게 ALB 를 가리킨다.
    suffix_to_host = {
        "-gateway": cfg.domain.hosts.get("gateway")
        or f"gateway.{cfg.domain.name}",
        "-admin-ui": cfg.domain.hosts.get("admin_ui")
        or f"admin.{cfg.domain.name}",
        "-admin-api": cfg.domain.hosts.get("admin_api")
        or f"admin-api.{cfg.domain.name}"}
    changes = []
    our_albs: set[str] = set()
    for suffix, host in suffix_to_host.items():
        alb = _alb_hostname_by_suffix(meta, suffix, context)
        if not alb:
            continue
        our_albs.add(alb)
        z = _run_quiet(
            ["aws", "elbv2", "describe-load-balancers", "--region", cfg.aws.region,
             "--query", f"LoadBalancers[?DNSName=='{alb}']"
                        ".CanonicalHostedZoneId | [0]",
             "--output", "text"], timeout=30)
        zone = (z.stdout or "").strip()
        if not zone or zone == "None":
            continue
        # 선언 호스트에 이미 다른 내용의 레코드가 있으면 덮어쓰기 전에 경고 —
        # domain.hosts 오타 하나로 남의 운영 레코드를 우리 ALB 로 돌리는
        # 사고를 조용히 넘기지 않는다.
        ex = _run_quiet(
            ["aws", "route53", "list-resource-record-sets",
             "--hosted-zone-id", cfg.domain.zone_id,
             "--query", f"ResourceRecordSets[?Name=='{host}.'"
                        " && Type=='A'] | [0]",
             "--output", "json"], timeout=30)
        try:
            ex_rec = json.loads(ex.stdout or "null")
        except json.JSONDecodeError:
            ex_rec = None
        if isinstance(ex_rec, dict):
            ex_tgt = ((ex_rec.get("AliasTarget") or {}).get("DNSName") or
                      str(ex_rec.get("ResourceRecords") or ""))
            if ex_tgt and alb not in str(ex_tgt):
                print(tr('⚠ route53: {0} 에 기존 레코드({1})가 있습니다 — {2} 로 덮어씁니다. 오타가 아닌지 확인하세요', '⚠ route53: There is an existing record ({1}) at {0} — overwritten by {2}. Make sure there are no typos', host, ex_tgt, alb),
                      file=sys.stderr)
        changes.append({"Action": "UPSERT", "ResourceRecordSet": {
            "Name": host, "Type": "A",
            "AliasTarget": {"HostedZoneId": zone, "DNSName": f"dualstack.{alb}",
                            "EvaluateTargetHealth": False}}})
    if not changes:
        return
    # stale 레코드 정리 — domain.hosts 를 바꾸거나 도메인을 갈아끼우면 이전
    # 레코드가 ALB 를 계속 가리킨다. 자동 삭제는 파생 기본명(gateway./admin./
    # admin-api.<domain>)이 현재 선언에 없을 때로 한정한다 — 커스텀 호스트명은
    # 다른 용도와 이름이 겹칠 수 있어 삭제 대신 경고만 낸다.
    wanted = set(suffix_to_host.values())
    for derived in (f"gateway.{cfg.domain.name}", f"admin.{cfg.domain.name}",
                    f"admin-api.{cfg.domain.name}"):
        if derived in wanted:
            continue
        # Route53 은 DELETE 시 기존 레코드와 정확히 일치해야 한다 — 실제 alias
        # target 을 조회해 채우고, 못 읽으면(없음/비-alias) 삭제를 생략한다.
        d = _run_quiet(
            ["aws", "route53", "list-resource-record-sets",
             "--hosted-zone-id", cfg.domain.zone_id,
             "--query", f"ResourceRecordSets[?Name=='{derived}.'"
                        f" && Type=='A'] | [0].AliasTarget",
             "--output", "json"], timeout=30)
        try:
            tgt = json.loads(d.stdout or "null")
        except json.JSONDecodeError:
            tgt = None
        if not (isinstance(tgt, dict) and tgt.get("DNSName")):
            continue
        # ALB alias 가 아니면 우리가 만든 레코드가 아니다 — 같은 도메인 아래
        # 사람이 둔 다른 용도의 A 레코드를 지우지 않는다. 같은 hosted zone 을
        # 공유하는 '다른' 배포의 ALB 도 마찬가지 — 우리 클러스터에서 발견한
        # ALB DNS 를 가리키는 레코드만 지운다.
        tgt_dns = str(tgt["DNSName"]).removeprefix("dualstack.").rstrip(".")
        if ".elb.amazonaws.com" not in tgt_dns:
            continue
        if tgt_dns not in our_albs:
            # 우리 ALB 가 아니어도 타깃 ALB 자체가 없으면(구 배포의 죽은
            # ALB) 레코드는 죽은 참조 — 삭제해도 안전하다. 살아 있는 외부
            # ALB 를 가리키는 레코드는 건드리지 않는다.
            # ALB DNS 는 name.<region>.elb.amazonaws.com — alias 타깃은 리전
            # 무관하므로 타깃이 속한 리전에서 조회해야 한다. 같은 리전만
            # 보고 '죽은 ALB' 로 판정하면 다른 리전의 살아있는 외부 ALB
            # 레코드를 지우게 된다.
            _rm = re.search(
                r"\.([a-z]{2}(?:-gov)?-[a-z-]+-\d)\.elb\.amazonaws\.com$",
                tgt_dns)
            if not _rm:
                print(tr('⚠ route53: {0} 의 alias target({1})에서 리전을 파싱할 수 없습니다 — 외부 ALB 일 수 있어 삭제하지 않습니다', '⚠ route53: Unable to parse region from alias target ({1}) in {0} — It may be an external ALB so will not be deleted', derived, tgt_dns), file=sys.stderr)
                continue
            x = _run_quiet(
                ["aws", "elbv2", "describe-load-balancers",
                 "--region", _rm.group(1),
                 "--query", f"LoadBalancers[?DNSName=='{tgt_dns}']"
                            " | length(@)",
                 "--output", "text"], timeout=30)
            if x.returncode != 0:
                print(tr('⚠ route53: {0} 의 alias target ALB 조회 실패 — 외부 ALB 일 수 있어 삭제하지 않습니다', '⚠ route53: alias target ALB lookup of {0} failed — It may be an external ALB so it will not be deleted', derived), file=sys.stderr)
                continue
            if (x.stdout or "").strip() != "0":
                print(tr('⚠ route53: {0} 의 alias target({1})이 살아 있는 외부 ALB 입니다 — 다른 배포 소유일 수 있어 삭제하지 않습니다', '⚠ route53: The alias target ({1}) of {0} is a live external ALB — it may be owned by another deployment, so we will not delete it.', derived, tgt_dns), file=sys.stderr)
                continue
        changes.append({"Action": "DELETE", "ResourceRecordSet": {
            "Name": derived, "Type": "A",
            "AliasTarget": {
                "HostedZoneId": tgt["HostedZoneId"],
                "DNSName": tgt["DNSName"],
                "EvaluateTargetHealth": bool(
                    tgt.get("EvaluateTargetHealth"))}}})
        print(tr('  route53: stale 레코드 정리 — {0}', 'route53: Clean up stale records — {0}', derived), file=sys.stderr)
    r = _run_quiet(["aws", "route53", "change-resource-record-sets",
                    "--hosted-zone-id", cfg.domain.zone_id,
                    "--change-batch", json.dumps({"Changes": changes})],
                   timeout=60)
    if r.returncode == 0:
        print(tr('  route53: {0}개 도메인 레코드 반영 (zone {1})', 'route53: Reflect {0} domain records (zone {1})', len(changes), cfg.domain.zone_id), file=sys.stderr)
    else:
        print(tr('⚠ route53 레코드 반영 실패: {0}', '⚠ Route53 record reflection failed: {0}', r.stderr[:200]), file=sys.stderr)


_HELM_VER: tuple[int, int] | None = None


def _helm_version() -> tuple[int, int]:
    global _HELM_VER
    if _HELM_VER is not None:
        return _HELM_VER
    r = _run_quiet(["helm", "version", "--template", "{{.Version}}"], timeout=15)
    m = re.search(r"v(\d+)(?:\.(\d+))?", r.stdout or "")
    _HELM_VER = (int(m.group(1)), int(m.group(2) or 0)) if m else (3, 0)
    return _HELM_VER


def _rollback_flag() -> str:
    major, _ = _helm_version()
    return "--rollback-on-failure" if major >= 4 else "--atomic"


def _dry_run_flag() -> str:
    # server dry-run (helm ≥3.13)은 라이브 release 와의 실제 diff/검증을 보여준다 —
    # client dry-run 은 훅·기존 리소스·클러스터 접속 문제를 놓친다.
    major, minor = _helm_version()
    return "--dry-run=server" if (major, minor) >= (3, 13) else "--dry-run"


def _cleanup_flag() -> str:
    # --cleanup-on-fail 은 helm 3.14+ — 구버전에 쓰면 upgrade 자체가 unknown
    # flag 로 죽는다. rollback 플래그와 같은 버전 게이트를 둔다.
    major, minor = _helm_version()
    return "--cleanup-on-fail" if (major, minor) >= (3, 14) or major >= 4 else ""


def _helm_argv(meta: dict, set_args: list[str], *, dry_run: bool = False,
               extra_sets: list[str] | None = None,
               context: str = "") -> list[str]:
    argv = ["helm", "upgrade", "--install", meta["release"], meta["chart"],
            "--namespace", meta["namespace"], "--create-namespace",
            "--timeout", "15m"]
    if context:
        argv += ["--kube-context", context]
    if not dry_run:
        argv += ["--wait", _rollback_flag(),
                 *([_cleanup_flag()] if _cleanup_flag() else [])]
    for f in meta.get("values_layers", []):
        argv += ["--values", f]
    argv += set_args
    argv += extra_sets or []
    if dry_run:
        argv.append(_dry_run_flag())
    return argv


def live_alb_hostname(meta: dict, context: str = "") -> str:
    """admin-ui Ingress 의 ALB hostname — NEXTAUTH_URL 대상은 admin-ui 다.

    차트는 gateway/admin-ui/admin-api **세 개의 별도 Ingress**(group.name 미사용,
    각자 ALB)를 만들고, kubectl 리스트는 이름순(`…-admin-api` 가 먼저)이라
    "첫 hostname" 을 집으면 admin-api 나 gateway 의 ALB 가 NEXTAUTH_URL 로
    들어가 OIDC 콜백이 깨진다. 이름 끝이 `-admin-ui` 인 항목만 고른다
    (install-eks.sh 의 `{release}-admin-ui` 명명과 동일 대상 — fullnameOverride
    도 접미사는 같다).
    """
    argv = ["kubectl", "get", "ingress", "-n", meta["namespace"], "-o", "json"]
    if context:
        argv += ["--context", context]
    r = _run_quiet(argv, timeout=60)
    if r.returncode != 0:
        return ""
    # 라벨 기반 소유 판정은 위조 가능 — release 매니페스트의 ingress 이름만 인정
    # (_alb_hostname_by_suffix 와 같은 이유: 공격자 ALB 로 NEXTAUTH_URL 주조 방지).
    owned = _release_kind_names(meta, "Ingress", context)
    try:
        for item in json.loads(r.stdout).get("items", []):
            md = item.get("metadata") or {}
            name = md.get("name") or ""
            if name not in owned or not name.endswith("-admin-ui"):
                continue
            lb = ((item.get("status") or {}).get("loadBalancer") or {}).get("ingress") or []
            if lb and lb[0].get("hostname"):
                return lb[0]["hostname"]
    except (json.JSONDecodeError, KeyError, IndexError):
        pass
    return ""


def live_ingress_rule_host(meta: dict, context: str = "") -> str:
    """admin-ui Ingress 의 spec.rules[].host — 차트 NEXTAUTH_URL 파생 대상.

    domain=none 인데 env values 가 실제 host 를 공급하는 채택 배포에서는 차트가
    이미 https://<host> 를 NEXTAUTH_URL 로 파생한다 — 이 경우 아래 2-phase 의
    ALB 주입이 오히려 정상 값을 raw ALB DNS 로 덮어 OIDC 콜백을 깨뜨린다.
    host 가 비어 있는 fresh install 에서만 2-phase 가 필요하다.
    """
    argv = ["kubectl", "get", "ingress", "-n", meta["namespace"], "-o", "json"]
    if context:
        argv += ["--context", context]
    r = _run_quiet(argv, timeout=60)
    if r.returncode != 0:
        return ""
    try:
        for item in json.loads(r.stdout).get("items", []):
            md = item.get("metadata") or {}
            name = md.get("name") or ""
            # 우리 릴리스의 admin-ui ingress 만 — 공유 ns 에 다른 릴리스의
            # *-admin-ui 가 있으면 그 host 를 집어 2-phase 가 스킵됐다.
            # 라벨 판정은 위조 가능 — release 매니페스트의 ingress 만 인정한다
            # (외부 ingress 의 host 를 읽어 nextauthUrl 주입을 영구 억제하는
            # 것을 막는다).
            if name not in _release_kind_names(meta, "Ingress", context) \
                    or not name.endswith("-admin-ui"):
                continue
            for rule in (item.get("spec") or {}).get("rules") or []:
                if rule.get("host"):
                    return rule["host"]
    except (json.JSONDecodeError, KeyError, IndexError):
        pass
    return ""


def strip_es_owned_secrets(meta: dict, context: str = "",
                           repo_root: Path | None = None) -> None:
    """ES 교체 시 ownerRef 에 끌려 삭제되는 Secret 보존 (rebuild-image.sh R24-N6r2).

    구 ES(creationPolicy: Owner)가 만든 Secret 은 metadata.ownerReferences 에
    ExternalSecret 이 남는다 — helm upgrade 가 ES 를 지우면 GC 가 Secret 도
    같이 삭제해 ESO 재생성까지 pod 가 전부 CreateContainerConfigError 로 멈춘다.
    upgrade 전에 stale ownerRef 만 떼어둔다(데이터·키는 그대로). 멱등 — 이미
    Orphan 이거나 ownerRef 가 없으면 아무것도 안 한다.
    """
    ns = meta["namespace"]
    base = ["kubectl", "-n", ns]
    if context:
        base += ["--context", context]
    rel = meta.get("release") or "llm-gateway"
    # 실제 Secret 명은 values 가 정한다 — app 은 fullname(override > release
    # 규칙), db/redis 는 passwordSecretName(dev 는 llm-gateway-* — release 와
    # 다르다). legacy {release}-{suffix} 도 후보에 남긴다(채택 배포 커버).
    secrets = {f"{rel}-app", f"{rel}-db", f"{rel}-redis"}
    override = ""
    name_override = ""   # fullname 의 $name 부분 — nameOverride 없으면 Chart.Name
    declared: set[str] = set()  # passwordSecretName 을 어느 레이어든 선언한 섹션
    for lp in meta.get("values_layers") or []:
        p_ = Path(lp)
        p_ = p_ if p_.is_absolute() or repo_root is None else repo_root / p_
        try:
            v = yaml.safe_load(p_.read_text())
        except (OSError, UnicodeDecodeError, yaml.YAMLError):
            continue
        if not isinstance(v, dict):
            continue  # 리스트/스칼라 문서 — .get 호출 시 AttributeError
        override = str(v.get("fullnameOverride") or override or "")
        name_override = str(v.get("nameOverride") or name_override or "")
        for top in ("database", "redis"):
            ext = v.get(top)
            if not isinstance(ext, dict):
                continue  # 스칼라/잘못된 섹션 — .get 호출 시 AttributeError
            inner = ext.get("external")
            n = (inner.get("passwordSecretName")
                 if isinstance(inner, dict) else None)
            if n:
                secrets.add(str(n))
                declared.add(top)
    # 미선언 섹션은 차트 기본값이 산다 — 커스텀 release(+fullname 비파생 기본값)
    # 에서 {rel}-db 후보만 찾으면 차트 기본 llm-gateway-db 를 놓친다.
    if "database" not in declared or "redis" not in declared:
        chart_defaults = {}
        if repo_root is not None:
            try:
                cv = yaml.safe_load(
                    (repo_root / "deployment" / "charts" / "llm-gateway"
                     / "values.yaml").read_text())
                if isinstance(cv, dict):
                    chart_defaults = cv
            except (OSError, yaml.YAMLError):
                pass
        for top, fallback in (("database", "llm-gateway-db"), ("redis", "")):
            if top in declared:
                continue
            ext = chart_defaults.get(top)
            inner = ext.get("external") if isinstance(ext, dict) else None
            n = (inner.get("passwordSecretName")
                 if isinstance(inner, dict) else None)
            secrets.add(str(n) if n else fallback)
    # 차트의 llm-gateway.fullname 은 default .Chart.Name .Values.nameOverride —
    # nameOverride 를 놓치면 {rel}-{override}-app 시크릿을 후보에서 놓친다.
    chart_name = name_override or "llm-gateway"
    if override:
        fullname = override[:63].rstrip("-")
    elif chart_name in rel:
        fullname = rel[:63].rstrip("-")
    else:
        fullname = f"{rel}-{chart_name}"[:63].rstrip("-")
    secrets.add(f"{fullname}-app")
    secrets.discard("")
    for sec in sorted(secrets):
        # ownerReferences 는 복수일 수 있다 — [0] 만 보면 두 번째 이후의
        # ExternalSecret 소유 표식을 놓쳐 GC 연쇄 삭제를 막지 못한다.
        r = _run_quiet([*base, "get", "secret", sec,
                        "-o", "jsonpath={.metadata.ownerReferences[*].kind}"],
                       timeout=30)
        if r.returncode != 0 or "ExternalSecret" not in \
                (r.stdout or "").split():
            continue
        p = _run_quiet([*base, "patch", "secret", sec, "--type=json",
                        "-p", '[{"op":"remove","path":"/metadata/ownerReferences"}]'],
                       timeout=30)
        if p.returncode == 0:
            print(tr('  stale ownerRef 제거: secret/{0}', 'Remove stale ownerRef: secret/{0}', sec), file=sys.stderr)


def _infra_targets(cfg: GatewayConfig) -> list[str]:
    """gateway.yaml 이 소유하는 terraform 대상 — 선언 키가 먹는 모듈로 좁힌다.
    ops 8-V 의 `terraform apply -target=module.body_logging -target=module.irsa`
    와 같은 계약 — env 전체 apply 는 하지 않는다(클러스터·VPC 는 사람 소유)."""
    modules = set()
    if cfg.features.body_logging:
        modules |= {"module.body_logging", "module.irsa"}
    if cfg.features.notifications.provider == "ses":
        modules.add("module.irsa")  # enable_notification_ses → worker IRSA
    if cfg.infra.bedrock_allowed_model_arns or cfg.infra.mantle_regions:
        # managed overlay 소유 키가 IRSA 정책(bedrock/mantle statement)을 만든다.
        # 같은 ARN 이 module.agentcore_runtime 입력에도 쓰이지만 그 모듈은
        # web_search 프로비저닝 경로가 별도로 관리하므로 여기선 대상에 넣지 않는다.
        modules.add("module.irsa")
    if (cfg.domain.name or cfg.infra.cognito_groups
            or cfg.infra.cognito_domain_suffix or cfg.branding.managed_login
            or cfg.infra.cognito_saml):
        # 콜백/로그아웃 URL(domain) 뿐 아니라 groups/suffix/saml 도 gen tfvars 가
        # managed overlay 로 내리는 cognito 소유 키다 — domain 없이 그룹만
        # 바꿔도 수렴 대상에 포함해야 apply 가 반영한다.
        modules.add("module.cognito")
    if cfg.features.alerting.enabled:
        # SNS topic + Aurora/ElastiCache CloudWatch alarms + RDS event sub.
        # email 구독 확인은 사람 절차라 overlay 가 소유하지 않는다.
        modules.add("module.alerting")
    if cfg.features.bi_insight:
        # admin-chat-agent 인프라(ECR·exec role·staging·tool Lambdas·secret 셸)
        # + admin-api IRSA 의 InvokeAgentRuntime/lambda:InvokeFunction statement.
        modules |= {"module.agentcore_runtime", "module.irsa"}
    return sorted(f"-target={m}" for m in modules)


def _infra_missing(cfg: GatewayConfig, outs: dict) -> list[str]:
    """선언은 됐는데 terraform output 이 비어 있는 기능."""
    missing = []
    if (cfg.features.body_logging
            and not (outs.get("body_log_firehose_stream") and outs.get("body_log_bucket"))):
        missing.append("body_logging(Firehose/S3/IRSA)")
    if (cfg.features.notifications.provider == "ses"
            and not outs.get("notification_worker_ses_role_arn")):
        missing.append("notification-worker SES IRSA")
    if (cfg.domain.name and cfg.domain.mode != "none"
            and outs.get("cognito_client_id")
            and outs.get("cognito_user_pool_id")):
        admin_host = (cfg.domain.hosts.get("admin_ui")
                      or f"admin.{cfg.domain.name}")
        want = f"https://{admin_host}/api/auth/callback"
        r = _run_quiet(
            ["aws", "cognito-idp", "describe-user-pool-client",
             "--user-pool-id", outs["cognito_user_pool_id"],
             "--client-id", outs["cognito_client_id"],
             "--region", cfg.aws.region,
             "--query", "UserPoolClient.CallbackURLs",
             "--output", "json"], timeout=30)
        # 조회 실패를 '없음'으로 오인하면 required apply → no-op plan →
        # still-missing SystemExit 로 건강한 배포가 영구 차단된다 — 일시적
        # API 오류는 미싱이 아니라 알 수 없음으로 건너뛴다.
        if r.returncode != 0:
            pass
        else:
            try:
                have = json.loads(r.stdout or "[]")
            except json.JSONDecodeError:
                have = []
            if want not in have:
                missing.append(tr('cognito(admin.{0} 콜백 등록)', 'cognito(admin.{0} callback registration)', cfg.domain.name))
    if (cfg.features.bi_insight
            and not (outs.get("chat_agent_ecr_url")
                     and outs.get("chat_agent_execution_role_arn"))):
        missing.append("bi_insight(agentcore_runtime ECR/role)")
    if cfg.features.alerting.enabled and not outs.get("alerting_sns_topic_arn"):
        missing.append("alerting(SNS topic/alarms)")
    return missing


_ALB_DIMS_CACHE: dict = {}


def _discover_alb_dims(cfg: GatewayConfig,
                       context: str = "") -> tuple[list[str], list[dict], str]:
    """ingress 의 ALB hostname → CloudWatch LoadBalancer/TargetGroup dimension.

    ALB·TG 는 LB controller 가 배포 시 부여한 id 를 dimension 으로 쓰므로
    plan-time 에 알 수 없다 — 라이브에서 발견한 것만 tfvars 로 내려 알람을
    만든다. 반환 셋째는 실패 사유(빈 결과일 때 경고 문구용). 결과는 한
    프로세스 안에서 (namespace, region, context) 단위로 캐시 — apply 의
    ensure_infra 와 managed plan 이 각각 부르는 중복 AWS 호출을 막는다."""
    if not cfg.features.alerting.enabled:
        return [], [], ""
    key = (cfg.deploy.namespace, cfg.deploy.release, cfg.aws.region, context)
    if key in _ALB_DIMS_CACHE:
        return _ALB_DIMS_CACHE[key]

    def done(lb_dims, tg_pairs, note=""):
        _ALB_DIMS_CACHE[key] = (lb_dims, tg_pairs, note)
        return _ALB_DIMS_CACHE[key]

    # 우리 차트의 ingress 만 — app.kubernetes.io/instance 라벨이 release 와
    # 일치하는 것만. 접미사만 보면 같은 ns 의 외부 *-gateway ingress 도
    # 채택된다. 형제 함수들과 같은 -o json 파싱.
    argv = ["kubectl", "get", "ingress", "-n", cfg.deploy.namespace,
            "-o", "json"]
    if context:
        argv += ["--context", context]
    r = _run_quiet(argv, timeout=30)
    if r.returncode != 0:
        return done([], [], f"kubectl rc={r.returncode}")
    try:
        items = json.loads(r.stdout or "{}").get("items") or []
    except json.JSONDecodeError:
        return done([], [], tr('kubectl ingress 응답 파싱 실패', 'kubectl ingress response parsing failure'))
    # instance 라벨은 위조 가능 — release 매니페스트에 기록된 ingress 만 소유로
    # 본다(공격자 ingress 의 ALB 가 알람 dimension 에 들어가는 것을 막는다).
    owned = _release_kind_names(
        {"release": cfg.deploy.release, "namespace": cfg.deploy.namespace},
        "Ingress", context)
    hostnames = set()
    for it in items:
        if not isinstance(it, dict):
            continue
        if ((it.get("metadata") or {}).get("name") or "") not in owned:
            continue
        for ent in ((it.get("status") or {}).get("loadBalancer") or {}
                    ).get("ingress") or []:
            h = ent.get("hostname") if isinstance(ent, dict) else None
            if h:
                hostnames.add(h)
    if not hostnames:
        return done([], [], tr('ingress hostname 없음 (ALB 미생성?)', 'No ingress hostname (ALB not created?)'))
    r = _run_quiet(["aws", "elbv2", "describe-load-balancers",
                    "--region", cfg.aws.region, "--output", "json"], timeout=60)
    if r.returncode != 0:
        return done([], [],
                    f"describe-load-balancers rc={r.returncode}")
    try:
        lbs = json.loads(r.stdout or "{}").get("LoadBalancers") or []
    except json.JSONDecodeError:
        return done([], [], tr('describe-load-balancers 응답 파싱 실패', 'Failed to parse describe-load-balancers response'))
    lb_dims: list[str] = []
    tg_pairs: list[dict] = []
    matched: set[str] = set()
    for lb in lbs:
        if not isinstance(lb, dict):
            continue
        if lb.get("DNSName") not in hostnames or lb.get("Type") != "application":
            continue
        arn = lb.get("LoadBalancerArn", "")
        if ":loadbalancer/" not in arn:
            continue
        ldim = arn.split(":loadbalancer/")[-1]  # app/<name>/<id>
        lb_dims.append(ldim)
        matched.add(lb["DNSName"])
        r2 = _run_quiet(
            ["aws", "elbv2", "describe-target-groups",
             "--load-balancer-arn", arn,
             "--region", cfg.aws.region, "--output", "json"], timeout=60)
        # TG 조회 실패 = 불완전한 발견 — 이 상태로 쓰면 해당 LB 의 TG 알람이
        # destroy-plan 에 잡힌다. 전체를 실패로 돌려 stale 재사용 경로로.
        if r2.returncode != 0:
            return done([], [],
                        f"describe-target-groups rc={r2.returncode}")
        try:
            tgs = json.loads(r2.stdout).get("TargetGroups") or []
        except json.JSONDecodeError:
            return done([], [], tr('describe-target-groups 응답 파싱 실패', 'Failed to parse describe-target-groups response'))
        if not tgs:
            # ALB 는 있는데 TG 0 — controller sync 전 불완전 상태. fresh 로
            # 취급하면 기존 unhealthy 알람이 지워진다 → 전체 실패로 돌려
            # stale 재사용/중단 경로로 보낸다.
            return done([], [], tr('LB 에 TargetGroup 없음 (controller 미동기)', 'No TargetGroup in LB (controller unsynchronized)'))
        for tg in tgs:
            if not isinstance(tg, dict):
                continue
            tg_arn = tg.get("TargetGroupArn", "")
            if ":targetgroup/" not in tg_arn:
                continue
            # CW TargetGroup dimension 은 'targetgroup/<name>/<id>' 형식.
            # TG 가 두 LB 에 붙어 있으면 같은 tg 키가 두 번 들어가
            # alb_unhealthy for_each 가 중복 키로 plan 실패 — 첫 pair 유지
            tg_dim = "targetgroup/" + tg_arn.split(":targetgroup/")[-1]
            if any(p["tg"] == tg_dim for p in tg_pairs):
                continue
            tg_pairs.append({"lb": ldim, "tg": tg_dim})
    if not lb_dims:
        return done([], [], tr('hostname 과 일치하는 application LB 없음', 'No application LB matching hostname'))
    if hostnames - matched:
        # 일부 ingress 의 ALB 가 describe 에 아직 없음 — 부분 dims 로 쓰면
        # 그 LB 의 알람이 delete 된다 (eventual-consistency flap).
        return done([], [], tr('일부 ingress hostname 의 ALB 미조회 (동기화 대기)', 'ALB of some ingress hostnames not searched (waiting for synchronization)'))
    if not tg_pairs:
        return done([], [], tr('유효한 TargetGroup dimension 없음', 'No valid TargetGroup dimension'))
    return done(lb_dims, tg_pairs)


def _alerting_var_args(cfg: GatewayConfig, gen_dir: Path,
                       context: str = "") -> tuple[list[str], bool]:
    """ALB dimension 을 별도 gen var-file 로 — render 는 오프라인 순수 함수라
    AWS 호출을 못 하므로 apply/plan 경로(여기)에서 라이브 발견을 주입한다.

    반환 둘째(alb_fresh)는 이번 실행에 라이브 발견이 성공해 파일을 새로 쓴
    경우만 True — 이때만 plan 의 ALB 알람 delete 가 "실측된 교체"로 간주돼
    파괴 가드 화이트리스트가 허용된다. 발견 실패 시에는 False:

    - 이전 발견 파일이 있으면 재사용 (일시적 kubectl/AWS 오류로 dims=[]
      평가돼 기존 알람이 삭제되는 것을 막음 — 단 이때 plan 에 delete 가
      떠도 허용하지 않는다: 실측 없이 지우는 것은 위험)
    - 파일이 없으면(첫 배포 또는 gen 삭제) var-file 없이 진행 — 기존 알람이
      있으면 destroy-plan 이 뜨고 화이트리스트가 닫혀 있어 apply 가
      중단된다 (신규 머신/CI 의 일시적 발견 실패로 알람을 잃지 않기 위해)."""
    if not cfg.features.alerting.enabled:
        return [], False
    lb_dims, tg_pairs, note = _discover_alb_dims(cfg, context)
    p = gen_dir / "alerts-dims.tfvars"
    if not lb_dims:
        if p.exists():
            _warn_once(
                f"alb-stale-{p}",
                tr('⚠ alerting: ALB 발견 실패({0}) — 이전 발견 파일 {1} 을 재사용합니다. stale 일 수 있으니 발견이 복구되면 자동으로 최신화됩니다', '⚠ alerting: ALB discovery failed ({0}) — Reuse previous discovery file {1}. It may be stale, so it will be automatically updated when discovery is restored.', note, p.name))
            return [f"-var-file={p.resolve()}"], False
        _warn_once(
            f"alb-miss-{note}",
            tr('⚠ alerting: ALB dimension 을 발견하지 못했습니다({0}) — ALB 5xx/UnHealthyHost 알람은 아직 생성되지 않습니다. ingress ALB 가 뜬 뒤 `deploy apply` 를 한 번 더 실행해야 알람이 만들어집니다. (기존 알람이 있는 상태에서 이 경고가 뜨면 destroy-plan 이 차단될 수 있습니다 — kubectl/AWS 접근을 복구하고 재실행하세요)', '⚠ alerting: ALB dimension not found ({0}) — ALB 5xx/UnHealthyHost alarms are not yet generated. After the ingress ALB appears, you must run `deploy apply` one more time to create an alarm. (If this warning appears in the presence of an existing alarm, destroy-plan may be blocked — restore kubectl/AWS access and rerun)', note))
        return [], False
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        # 고유 tmp + os.replace — 동시 apply 가 같은 .tmp 이름으로
        # 교차 쓰기하며 반쪽 tfvars 를 발행하는 창을 없앤다
        fd, tmp_s = tempfile.mkstemp(
            dir=p.parent, prefix=f"{p.name}.", suffix=".tmp")
        tmp = Path(tmp_s)
        try:
            os.close(fd)
            tmp.write_text(
                "# generated by deploy — 라이브 발견 ALB dimension "
                "(apply 마다 재생성)\n"
                f"# ns={cfg.deploy.namespace} region={cfg.aws.region} "
                # 개행 제거 — context 의 \n 이 tfvars 라인을 오염시키는 것 방지
                f"context={(context or 'default').replace(chr(10), ' ')}\n"
                f"alb_lb_dimensions = {json.dumps(sorted(lb_dims))}\n"
                f"alb_target_groups = {json.dumps(tg_pairs, sort_keys=True)}\n")
            tmp.replace(p)
        except BaseException:
            tmp.unlink(missing_ok=True)   # 잔여 tmp 는 다음 run 의 쓰레기
            raise
    except OSError as e:
        print(tr('⚠ alerting: {0} 기록 실패({1}) — ALB 알람 주입을 건너뜁니다', '⚠ alerting: {0} Record failure ({1}) — Skip ALB alarm injection', p, e),
              file=sys.stderr)
        return [], False
    return [f"-var-file={p.resolve()}"], True


_WARNED: set = set()


def _warn_once(key: str, msg: str) -> None:
    if key in _WARNED:
        return
    _WARNED.add(key)
    print(msg, file=sys.stderr)


# module.alerting 은 count 모듈 — plan 주소는 module.alerting[0].... 형태라
# 리터럴 prefix 매칭으로는 잡히지 않는다 (회귀: 테스트 주소에 [0] 필수).
_ALB_ALARM_ADDR = re.compile(
    r"^module\.alerting(\[\d+\])?\.aws_cloudwatch_metric_alarm\."
    r"alb_(?:target_5xx|unhealthy)\[")
# email 구독은 yaml 의 선언 리스트 — 제거는 선언된 의도라 허용.
_EMAIL_SUB_ADDR = re.compile(
    r"^module\.alerting(\[\d+\])?\.aws_sns_topic_subscription\.email\[")
# aurora/cache 알람은 상위 모듈 output(member id)이 for_each 키 — 사람이
# env terraform 으로 토폴로지를 줄인 결과를 추종하는 delete 라 허용.
_MEMBER_ALARM_ADDR = re.compile(
    r"^module\.alerting(\[\d+\])?\.aws_cloudwatch_metric_alarm\."
    r"(?:aurora_cpu|cache_cpu|cache_memory|cache_connections)\[")
# cognito managed-login 브랜딩 — 에셋/설정 변경은 ClientId createOnly 제약으로
# destroy+create 교체만 가능하다(CloudControl patch 가 NotUpdatableException).
# 스타일 전용 리소스라 교체 비용이 없고, 교체는 파일 해시 트리거로만 일어나
# 선언된 에셋 변경을 의도로 받아들인다. 트리거 terraform_data 도 같이 교체된다.
_BRANDING_ADDR = re.compile(
    r"^module\.cognito\.(?:awscc_cognito_managed_login_branding\."
    r"|terraform_data\.managed_login_branding_rev)")


def _tf_init(cfg: GatewayConfig, env_dir: Path) -> subprocess.CompletedProcess:
    """terraform init — 항상 선언된 backend 로 reconfigure 한다.

    eks backend.tf 는 key/region 만 고정한 partial config 라 bucket/table 은
    -backend-config 로 넘겨야 한다 — 선언값이 없으면 bootstrap 과 같은
    계정 기본명을 쓴다. .terraform 캐시가 있어도 -reconfigure 로 재연결한다:
    yaml 의 bucket/table 변경이나 tf_env_dir 공유 시 캐시된 낡은 backend 로
    다른 env 의 state 에 붙는 cross-env 오적(outputs 조회·managed apply·
    teardown destroy 전부)을 막는다 (bootstrap.env_apply 와 같은 보호)."""
    bucket = cfg.deploy.tfstate_bucket
    table = cfg.deploy.tfstate_table
    if not (bucket and table):
        from .bootstrap import default_tfstate_names
        db, dt = default_tfstate_names(cfg, eks=True)
        bucket, table = bucket or db, table or dt
    # region 도 선언값으로 넘긴다 — env backend.tf 의 region 은 deliverable
    # 기본값(ap-northeast-2) 그대로인 경우가 있어, 실제 state 리전(ap-south-1
    # 등)과 어긋나면 init 이 S3 301 로 실패한다. state 리전은 배포 리전과
    # 같은 관례(bootstrap 이 cfg.aws.region 에 만든다) — key 만 backend.tf
    # 소유로 남긴다 (env 마다 다른 경로).
    argv = ["terraform", "init", "-input=false", "-reconfigure",
            f"-backend-config=bucket={bucket}",
            f"-backend-config=dynamodb_table={table}",
            f"-backend-config=region={cfg.aws.region}"]
    return _run_quiet(argv, cwd=env_dir, timeout=300)


def _warn_stale_backend(cfg: GatewayConfig, env_dir: Path) -> None:
    """init 실패 후엔 tf_outputs 가 .terraform 캐시 backend 로 state 를 읽는다.

    캐시 backend 가 선언(deploy.tfstate_* 또는 기본 추론)과 다르면 outputs 는
    **다른 env 의 state** 값이다 — DB/Redis 엔드포인트·IRSA ARN 이 stale 한 채
    --set 으로 흘러간다. init 실패 경고만으로는 이 위험이 구분되지 않으므로
    캐시와 선언을 대조해 불일치일 때만 경고한다. 보조 검사용 — 자체 실패는
    본 흐름을 막지 않는다."""
    try:
        from .capture import _tf_backend, _tf_backend_key
        from .bootstrap import default_tfstate_names

        cached = _tf_backend(env_dir)
        if not cached:
            return
        decl_b, decl_t = default_tfstate_names(cfg, eks=True)
        bad = [(n, c, d) for n, c, d in
               (("bucket", str(cached.get("bucket", "")), decl_b),
                ("dynamodb_table", str(cached.get("dynamodb_table", "")),
                 decl_t),
                # key 는 backend.tf 소유 — 다른 key 로 수동 init 된 캐시는
                # 빈/다른 state 를 읽는다 (캐시 오염 유형)
                ("key", str(cached.get("key", "")),
                 _tf_backend_key(env_dir)),
                # region 은 선언 aws.region — 틀리면 init 이 301 로 실패하고
                # 캐시가 다른 리전을 가리키면 outputs 도 그쪽이다
                ("region", str(cached.get("region", "")), cfg.aws.region))
               if c and d and c != d]
        if bad:
            detail = ", ".join(tr('{0}: 선언 {1!r} ≠ 캐시 {2!r}', '{0}: declare {1!r} ≠ cache {2!r}', n, d, c)
                               for n, c, d in bad)
            print(tr('⚠ 선언된 tfstate 와 .terraform 캐시 backend 가 다릅니다 ({0}) —\n  이어지는 terraform output 은 **캐시 backend** 의 state 입니다. 다른 env 의 값이 --set 으로 들어갈 수 있으니 deploy.tfstate_bucket/tfstate_table 을 실제 state 로 맞추고 terraform init 이 성공한 뒤 다시 실행하세요', '⚠ The declared tfstate and .terraform cache backend are different ({0}) —\n  The terraform output that follows is the state of the **cache backend**. Other env values \u200b\u200bcan be entered with --set, so set deploy.tfstate_bucket/tfstate_table to the actual state and run it again after terraform init is successful.', detail),
                  file=sys.stderr)
    except Exception:
        pass


def _managed_infra_plan(cfg: GatewayConfig, gen_dir: Path,
                        env_dir: Path, context: str = "") -> subprocess.CompletedProcess | None:
    """managed overlay 소유 모듈로 좁힌 terraform plan — rc 0=수렴, 2=drift.

    env 전체 plan 은 사람 소유 리소스(EKS 자동 업그레이드 같은 외부 변경)의
    잡음이 섞이므로 _infra_targets 가 정한 yaml 소유 모듈만 본다. 미리보기
    전용이라 -lock=false (상태 잠금과 무관하게 읽기만 한다)다."""
    managed_tfvars = gen_dir / "terraform.tfvars"
    targets = _infra_targets(cfg)
    if not targets or not managed_tfvars.exists() or not env_dir.is_dir():
        return None
    _tf_init(cfg, env_dir)
    return _run_quiet(
        ["terraform", "plan", "-detailed-exitcode", "-input=false", "-no-color",
         "-lock=false", f"-var-file={managed_tfvars}",
         *_alerting_var_args(cfg, gen_dir, context)[0], *targets],
        cwd=env_dir, timeout=300)


def _target_modules(targets: list[str]) -> list[str]:
    return [t.removeprefix("-target=") for t in targets]


def _warn_version_drift(cfg: GatewayConfig, outs: dict) -> None:
    """infra.eks_version 선언 ↔ 라이브 클러스터 버전 drift 안내 — apply 는
    버전을 바꾸지 않으므로 경고만 한다 (업그레이드는 deploy upgrade eks 몫).
    describe-cluster 실패는 무시 — 보조 검사."""
    want, cluster = cfg.infra.eks_version, str(outs.get("cluster_name") or "")
    if not (want and cluster):
        return
    try:
        from .capture import _aws_json
        live = str((_aws_json(["eks", "describe-cluster",
                               "--name", cluster], cfg.aws.region)
                    .get("cluster") or {}).get("version") or "")
    except Exception:
        return
    if live and live != want:
        print(tr('ⓘ infra.eks_version={0} 인데 라이브 클러스터는 {1} — apply 는 클러스터 버전을 바꾸지 않습니다. 업그레이드는 `deploy upgrade eks` 를 사용하세요', 'ⓘ infra.eks_version={0}, but live cluster is {1} — apply does not change the cluster version. For upgrades, use `deploy upgrade eks`', want, live), file=sys.stderr)


def _inspect_managed_plan(env_dir: Path, plan_path: Path,
                          modules: list[str],
                          allow_alb_destroy: bool = False
                          ) -> tuple[list[str], list[str], list[str]]:
    """저장된 plan 을 terraform show -json 으로 검사한다.

    반환은 (bad, changes, blocked) 3-튜플 — bad 는 범위 밖/비인가 파괴 변경
    (무조건 중단), blocked 는 실측 없는 ALB 알람 delete (soft 차단: required
    면 중단, drift 면 경고 후 apply 만 건너뜀), changes 는 허용된 변경.
    -target 은 대상 모듈의 *의존성*
    (module.eks·module.cognito 같은 사람 소유 리소스) 변경까지 plan 에
    포함시키므로, 적용 전에 (a) 주소가 target 모듈 안이고 (b) destroy/replace
    계열 액션이 없는지를 검증해 자동 수렴의 폭발 반경을 yaml 소유 모듈로
    한정한다."""
    r = _run_quiet(["terraform", "show", "-json", str(plan_path)],
                   cwd=env_dir, timeout=120)
    if r.returncode != 0:
        return ([tr("terraform show -json 실패(rc={0}) — plan 검증 불가", "terraform show -json failed (rc={0}) — cannot validate plan", r.returncode)], [], [])
    try:
        data = json.loads(r.stdout or "{}")
    except json.JSONDecodeError:
        return [tr("terraform show -json 출력 파싱 실패 — plan 검증 불가", "failed to parse terraform show -json output — cannot validate plan")], [], []
    bad: list[str] = []
    blocked: list[str] = []  # 실측 없는 ALB 알람 delete — soft 차단 대상
    changes: list[str] = []
    for rc_ in data.get("resource_changes") or []:
        if rc_.get("mode") != "managed":
            continue
        addr = str(rc_.get("address", ""))
        change = rc_.get("change") or {}
        acts = change.get("actions") or []
        # moved/import 변경은 actions=["no-op"] 로 나타나 검사를 빠져나가지만
        # apply 는 state 이동/import 를 실제 수행한다 — 사람이 둔 moved 블록이
        # yaml 수렴 안에서 조용히 리소스를 재배치하지 못하게 표면화한다.
        if rc_.get("previous_address") or change.get("importing"):
            bad.append(tr('{0} — moved/import 변경은 managed apply 에서 검증할 수 없습니다 (terraform 단독 실행 필요)', '{0} — moved/import changes cannot be verified in managed apply (requires terraform to run alone)', addr))
            continue
        # 의존성 리소스는 변경 없이 no-op/read 로 plan 에 나타난다 — 범위 검사
        # 전에 걸러야 한다(걸리면 모든 수렴이 "범위 밖" 오진으로 중단된다).
        if not acts or acts == ["no-op"] or acts == ["read"]:
            continue
        in_scope = any(addr == m or addr.startswith(m + ".")
                       or addr.startswith(m + "[") for m in modules)
        if not in_scope:
            bad.append(tr('{0} — target 모듈({1}) 밖', '{0} — Outside target module ({1})', addr, ', '.join(modules)))
        elif any(a in ("delete", "replace", "forget") for a in acts):
            # 선언·실측 리스트 기반 리소스의 축소만 허용한다:
            # - ALB 알람: 발견 dimension 이 for_each 키 — 단 이번 실행에
            #   라이브 발견이 성공해 dims 파일을 새로 쓴 경우(allow_alb_destroy)
            #   만. 발견 실패/파일 부재 상태의 delete 는 차단 — 일시 오류로
            #   알람을 잃지 않기 위해.
            # - email 구독: yaml emails 리스트 축소는 선언된 의도.
            # - aurora/cache 알람: 상위 모듈 output(member id) 축소를 추종.
            if _ALB_ALARM_ADDR.match(addr):
                if allow_alb_destroy:
                    changes.append(f"{addr} ({'+'.join(acts)})")
                else:
                    blocked.append(
                        tr('{0} ({1}) — ALB 발견 실패 상태의 삭제라 차단 (kubectl/AWS 복구 후 재실행)', '{0} ({1}) — Block due to deletion in ALB discovery failure state (rerun after kubectl/AWS recovery)', addr, '+'.join(acts)))
                continue
            if _EMAIL_SUB_ADDR.match(addr) or _MEMBER_ALARM_ADDR.match(addr):
                changes.append(f"{addr} ({'+'.join(acts)})")
                continue
            if _BRANDING_ADDR.match(addr):
                changes.append(f"{addr} ({'+'.join(acts)})")
                continue
            bad.append(tr('{0} — {1} (파괴적 변경은 자동 적용 불가)', '{0} — {1} (Destructive changes cannot be automatically applied)', addr, '+'.join(acts)))
        else:
            changes.append(f"{addr} ({'+'.join(acts)})")
    return bad, changes, blocked


def _apply_managed(cfg: GatewayConfig, env_dir: Path, targets: list[str],
                   var_args: list[str], reason: str, required: bool,
                   allow_alb_destroy: bool = False) -> bool:
    """plan -out → show -json 범위 검증 → 저장 plan apply.

    재계획 없이 검증된 그 plan 파일을 그대로 적용해 preview↔apply 갭을 없앤다.
    required(출력이 비어 필수)일 때 plan 자체가 실패하면 배포를 중단하고,
    아니면 경고만 남기고 helm 을 계속 진행한다."""
    init = _tf_init(cfg, env_dir)
    if init.returncode != 0:
        if required:
            print((init.stdout or "") + (init.stderr or ""), file=sys.stderr)
            raise SystemExit(
                tr('terraform init 실패(rc={0}) — {1}', 'terraform init failed (rc={0}) — {1}', init.returncode, reason))
        print(tr('⚠ terraform init 실패(rc={0}) — managed 수렴을 건너뜁니다 (helm 은 계속 진행)', '⚠ terraform init fails (rc={0}) — managed convergence is skipped (helm continues)', init.returncode), file=sys.stderr)
        return False
    with tempfile.TemporaryDirectory(prefix="nds-plan-") as td:
        plan_path = Path(td) / "managed.tfplan"
        argv = ["terraform", "plan", "-no-color", "-input=false",
                "-out", str(plan_path), *var_args, *targets]
        r = _run_quiet(argv, cwd=env_dir, timeout=600)
        if r.returncode != 0:
            if required:
                print((r.stdout or "") + (r.stderr or ""), file=sys.stderr)
                raise SystemExit(
                    tr('managed 인프라 plan 실패(rc={0}) — {1} 인프라 없이는 배포할 수 없습니다', 'managed infrastructure plan failed (rc={0}) — cannot deploy without {1} infrastructure', r.returncode, reason))
            print(tr('⚠ managed 인프라 plan 실패(rc={0}) — terraform 수렴을 건너뜁니다 (helm 은 계속 진행)', '⚠ managed infrastructure plan failed (rc={0}) — skip terraform convergence (helm continues)', r.returncode), file=sys.stderr)
            return False
        bad, changes, blocked = _inspect_managed_plan(
            env_dir, plan_path, _target_modules(targets), allow_alb_destroy)
        if bad:
            raise SystemExit(
                tr('managed plan 이 NDS 소유 범위를 벗어나거나 파괴적 변경을 포함합니다 — 자동 apply 를 중단합니다:\n  - ', 'managed plan is outside the scope of NDS ownership or contains disruptive changes — abort automatic apply:\n  -')
                + "\n  - ".join(bad)
                + tr('\n원인 후보: target 모듈 의존 리소스의 사람 소유 변경, 선언을 거둔 기능의 잔여 인프라(끄려면 env terraform 으로 수동).\nenv terraform 을 사람이 검토/적용하십시오.', 'Candidate causes: Change in human ownership of target module dependent resources, residual infrastructure for declared features (manually turn off with env terraform ).\nPlease human review/apply env terraform.'))
        if blocked:
            msg = (tr("ALB 발견 실패 상태에서 기존 알람 삭제가 plan 에 있습니다 — 삭제를 막기 위해 managed terraform 수렴을 건너뜁니다 (알람은 보존됩니다):\n  - {0}\nkubectl/AWS 접근을 복구하고 재실행하면 실측 dims 로 수렴됩니다.", "The plan deletes existing alarms while ALB discovery is failing — skipping managed terraform convergence to prevent deletion (alarms are preserved):\n  - {0}\nRestore kubectl/AWS access and rerun to converge with discovered dims.", "\n  - ".join(blocked)))
            if required:
                raise SystemExit(msg)
            # 드리프트 수렴 경로 — 적용만 건너뛰고 helm 은 계속 진행.
            print("⚠ " + msg, file=sys.stderr)
            return False
        if not changes:
            return False
        print(tr('ⓘ {0} — managed terraform 변경 {1}건을 적용합니다 (target 모듈 안의 사람 변경이 섞여 있을 수 있습니다):', 'ⓘ {0} — Applies {1} managed terraform changes (maybe mixed with people changes in target module):', reason, len(changes)),
              file=sys.stderr)
        for c in changes:
            print(f"    {c}", file=sys.stderr)
        _run(["terraform", "apply", "-input=false", str(plan_path)],
             cwd=env_dir)
        return True


def ensure_infra(cfg: GatewayConfig, gen_dir: Path, env_dir: Path,
                 outs: dict, context: str = "") -> dict:
    """선언된 기능에 필요한 인프라가 terraform output 에 없으면 targeted apply.

    관리 범위는 _infra_targets 이 정한 모듈뿐 — env 전체 apply 는 하지 않는다
    (클러스터·VPC 등 사람 소유). gen/<env>/eks/terraform.tfvars 를 -var-file 로
    뒤에 붙여 선언값을 주입한다. 반환은 최신 terraform outputs.

    output 이 이미 있어도 managed overlay 선언 키(ARN·mantle·기능 플래그)는
    live 와 어긋날 수 있다 — yaml 소유 모듈로 좁힌 plan 을 만들어 변경이
    있으면 같은 저장 plan 으로 수렴한다. 이게 yaml → ./deploy apply 한 경로로
    인프라 키를 관리하는 수렴 경로다."""
    targets = _infra_targets(cfg)
    if not targets:
        return outs
    if not env_dir.is_dir():
        print(tr('⚠ 기능 인프라가 선언됐지만 terraform env 디렉토리가 없습니다 ({0}) — 인프라 없이 helm 만 진행합니다', '⚠ Functional infrastructure declared, but terraform env directory is missing ({0}) — only helm proceeds without infrastructure', env_dir), file=sys.stderr)
        return outs
    managed_tfvars = gen_dir / "terraform.tfvars"
    var_args = ([f"-var-file={managed_tfvars}"] if managed_tfvars.exists() else [])
    alb_args, alb_fresh = _alerting_var_args(cfg, gen_dir, context)
    var_args += alb_args
    missing = _infra_missing(cfg, outs)
    if missing:
        print(tr('ⓘ {0} 가 terraform output 에 없습니다 — targeted apply 로 프로비저닝합니다', 'ⓘ {0} is not in terraform output — Provision with targeted apply', ', '.join(missing)), file=sys.stderr)
        _apply_managed(cfg, env_dir, targets, var_args,
                       ", ".join(missing), required=True,
                       allow_alb_destroy=alb_fresh)
        fresh = tf_outputs(env_dir)
        # 적용 후에도 출력이 비면(overlay 미렌더·env tfvars false 등 no-op plan)
        # helm 에 빈 env 가 들어간다 — 조용히 진행하지 않는다.
        still = _infra_missing(cfg, fresh)
        if still:
            raise SystemExit(
                tr('{0} — terraform 적용 후에도 output 이 비어 있습니다. managed overlay(render)와 env tfvars 선언을 확인하십시오', '{0} — output is empty even after applying terraform. Check the managed overlay(render) and env tfvars declarations', ', '.join(still)))
        return fresh
    if not var_args:
        return outs
    # 출력은 있지만 선언 키(ARN·mantle·기능 플래그)가 live 와 어긋날 수 있다 —
    # 표시용 plan 이 수렴(rc=0)이면 여기서 끝, drift(rc=2)면 저장 plan 을 검증해
    # 그대로 적용한다(재계획 갭 없이).
    p = _managed_infra_plan(cfg, gen_dir, env_dir, context)
    if p is None or p.returncode == 0:
        return outs
    if p.returncode != 2:
        print(tr('⚠ managed 인프라 plan 실패(rc={0}) — terraform 수렴을 건너뜁니다 (helm 은 계속 진행)', '⚠ managed infrastructure plan failed (rc={0}) — skip terraform convergence (helm continues)', p.returncode), file=sys.stderr)
        return outs
    print(tr('managed overlay 와 live 인프라가 어긋납니다 — 수렴할 diff:', 'managed overlay and live infrastructure are misaligned — diff to converge:'),
          file=sys.stderr)
    print(p.stdout)
    applied = _apply_managed(cfg, env_dir, targets, var_args,
                             tr('managed overlay 선언 수렴', 'managed overlay declaration convergence'), required=False,
                             allow_alb_destroy=alb_fresh)
    return tf_outputs(env_dir) if applied else outs


def _manifest_docs(text: str) -> dict[str, dict]:
    """helm 출력(훅 + 매니페스트 덤프, get manifest 결과)를 (Kind/name) → 리소스로."""
    # dry-run 출력의 NOTES 섹션은 자유 텍스트라 마지막 매니페스트 청크를
    # 오염시켜 파싱 실패 → 허위 삭제로 보인다. YAML 이 아닌 꼬리는 잘라낸다.
    text = re.split(r"^NOTES:\s*$", text, flags=re.M)[0]
    # HOOKS:/MANIFEST:/HOOKS SUCCEEDED: 같은 대문자 섹션 마커는 YAML 키로
    # 흡수돼 허위 diff 를 만든다 — k8s 매니페스트에 all-caps 최상위 키는 없다.
    docs: dict[str, dict] = {}
    for chunk in re.split(r"^---\s*$", text, flags=re.M):
        body = "\n".join(
            l for l in chunk.splitlines()
            # '#' 주석은 컬럼0 만 — 블록 스칼라(|) 안의 '#!'/'#' 들여쓰기 줄을
            # 지우면 스크립트 내용이 훼손돼 diff 가 '변경 없음' 을 거짓 보고한다.
            if not l.startswith("#") and not _HELM_SECTION_RE.match(l)
        ).strip()
        if not body:
            continue
        try:
            obj = yaml.safe_load(body)
        except yaml.YAMLError:
            continue
        if not isinstance(obj, dict):
            continue
        kind, name = obj.get("kind"), (obj.get("metadata") or {}).get("name")
        if not (kind and name):
            continue
        # helm hook 리소스(pre-upgrade migration Job·RBAC)는 helm get
        # manifest 에 기록되지 않으므로 plan 대상에서 빼야 매 실행마다
        # '+added' 거짓 diff 가 나지 않는다.
        anns = (obj.get("metadata") or {}).get("annotations") or {}
        if "helm.sh/hook" in anns:
            continue
        docs[f"{kind}/{name}"] = obj
    return docs


_SENSITIVE_ENV_RE = re.compile(
    r"(?i)(secret|token|passw|_pw\b|apikey|api_key|private[_-]?key|credential)")

# helm 출력의 비-문서 섹션 헤더 — NAME:/HOOKS:/MANIFEST:/NOTES: 등.
_HELM_SECTION_RE = re.compile(r"^[A-Z][A-Z0-9 _-]+:\s*$")


def _pod_spec(d: dict) -> dict | None:
    """Deployment/StatefulSet/DaemonSet/Job/CronJob/Pod 의 컨테이너 spec."""
    spec = d.get("spec")
    if not isinstance(spec, dict):
        return None
    tpl = spec.get("template")
    if isinstance(tpl, dict) and isinstance(tpl.get("spec"), dict):
        return tpl["spec"]
    jt = spec.get("jobTemplate")
    jts = jt.get("spec") if isinstance(jt, dict) else None
    tpl = jts.get("template") if isinstance(jts, dict) else None
    if isinstance(tpl, dict) and isinstance(tpl.get("spec"), dict):
        return tpl["spec"]
    return spec if isinstance(spec.get("containers"), list) else None


def _mask_doc(d: dict) -> None:
    """in-place 마스킹 — Secret data/stringData 전부, pod-spec env 의
    민감 이름 value 평문(차트가 사용자 env map 을 value: 로 렌더한다)."""
    if not isinstance(d, dict):
        return
    if d.get("kind") == "List":
        for item in d.get("items") or []:
            _mask_doc(item)
        return
    if d.get("kind") == "Secret":
        for field in ("data", "stringData"):
            if isinstance(d.get(field), dict):
                d[field] = {k: "***" for k in d[field]}
        return
    ps = _pod_spec(d)
    if not isinstance(ps, dict):
        return
    for cl in ("containers", "initContainers", "ephemeralContainers"):
        for c in ps.get(cl) or []:
            if not isinstance(c, dict):
                continue
            for e in c.get("env") or []:
                if isinstance(e, dict) and "value" in e and _SENSITIVE_ENV_RE \
                        .search(str(e.get("name") or "")):
                    e["value"] = "***"


def _canon(obj: dict) -> str:
    """정규화된 YAML — 맵 순서/공백 차이가 diff 로 잡히지 않게 한다.
    Secret data/stringData 와 민감 이름의 env value 는 마스킹한다 —
    inline .Values.secrets/env 를 쓰는 차트 구성에서 --plan 출력/CI 로그에
    크리덴셜이 새지 않게."""
    if isinstance(obj, dict):
        obj = {**obj}
        _mask_doc(obj)
    return yaml.dump(obj, sort_keys=True, allow_unicode=True)


def _redact_chunk_text(chunk: str) -> str:
    """파싱 불가 chunk 의 텍스트 마스킹 — 렌더된 값이 YAML 을 깨뜨려
    safe_load 가 실패한 문서가 그대로 출력되는 fail-open 을 막는다.
    Secret 의 data:/stringData: 블록과 Deployment 등의 env `- name:`
    /`value:` 평문 쌍을 모두 처리한다(차트가 사용자 env map 을 value: 로
    렌더하므로 kind 가 Secret 이 아니어도 크리덴셜이 들어간다)."""
    lines, out, in_block, base, env_sensitive, cont_base = \
        chunk.splitlines(), [], False, 0, False, -1
    for l in lines:
        indent = len(l) - len(l.lstrip())
        if cont_base >= 0:
            # `value: |` 블록스칼라의 본문 — 더 깊은 들여쓰기 줄 전부 마스킹.
            if l.strip() and indent > cont_base:
                out.append(" " * indent + "***")
                continue
            cont_base = -1
        m = re.match(r"^(\s*)(data|stringData)\s*:(.*)$", l)
        if m:
            base = len(m.group(1))
            if m.group(3).strip():
                # 인라인 플로우 `data: {k: v}` — 같은 줄 값을 마스킹하고
                # 이어지는 블록은 없다.
                in_block = False
                out.append(m.group(1) + m.group(2) + ": ***")
            else:
                in_block = True
                out.append(l)
            env_sensitive = False
            continue
        if in_block:
            if l.strip() and indent > base:
                out.append(" " * indent + l.split(":", 1)[0] + ": ***")
                continue
            in_block = False
        nm = re.match(r"^\s*-?\s*\{?\s*name\s*:\s*([^,}\s]+)", l)
        if nm:
            # env 항목의 민감 이름 — `- {name: X, value: y}` 플로우는 같은
            # 줄의 value 를, 블록 형태는 바로 다음 value: 줄을 마스킹한다.
            env_sensitive = bool(_SENSITIVE_ENV_RE.search(nm.group(1)))
            if env_sensitive and re.search(r"\bvalue\s*:", l):
                out.append(re.sub(r"(value\s*:\s*)[^,}]+", r"\1***", l))
                env_sensitive = False
            else:
                out.append(l)
            continue
        if env_sensitive and re.match(r"^\s*value\s*:(.*)$", l):
            vm = re.match(r"^(\s*value\s*:)\s*([|>])?\s*$", l)
            out.append(re.sub(r":.*$", ": ***", l))
            env_sensitive = False
            # `value: |`/`>` 블록스칼라면 본문 줄도 마스킹해야 한다.
            if vm and vm.group(2):
                cont_base = indent
            continue
        out.append(l)
    return "\n".join(out)


def _redact_secret_docs(text: str) -> str:
    """매니페스트 덤프 텍스트의 Secret data/stringData·민감 env value 를
    마스킹한다. 파싱 불가 문서는 텍스트 마스킹으로 처리한다."""
    if not re.search(r"(?m)^kind\s*:", text or ""):
        return text  # YAML 매니페스트가 아닌 출력은 그대로
    out = []
    for chunk in re.split(r"(?m)^---\s*$", text):
        # helm dry-run 출력의 섹션 헤더(NAME:/HOOKS:/MANIFEST:/NOTES:)는
        # 문서가 아니다 — 마지막 문서에 붙은 NOTES 꼬리는 parse 를 깨뜨려
        # dict 마스킹을 우회하므로 먼저 떼어낸다.
        body = "\n".join(l for l in chunk.splitlines()
                         if not _HELM_SECTION_RE.match(l))
        try:
            d = yaml.safe_load(body)
        except Exception:
            d = None
        if isinstance(d, dict):
            _mask_doc(d)
            if d.get("kind") in ("Secret", "List") or _pod_spec(d) is not None:
                chunk = yaml.dump(d, allow_unicode=True)
        elif re.search(r"(?m)^\s*kind\s*:", body):
            # 파싱 불가 문서 — Secret 이라는 문자열이 없어도 env 평문을 실은
            # Deployment/Job 일 수 있으므로 manifest 형태면 전부 텍스트 마스킹.
            chunk = _redact_chunk_text(body)
        out.append(chunk)
    return "---".join(out)


def _plan_diff(argv_dry: list[str], meta: dict, repo_root: Path, context: str) -> None:
    """dry-run 렌더 결과를 live release 매니페스트와 비교해 변경분만 출력한다."""
    print(f"$ {' '.join(argv_dry)}", file=sys.stderr)
    r = _run_quiet(argv_dry, cwd=repo_root, timeout=300)
    if r.returncode != 0:
        print(_redact_secret_docs(r.stdout))
        print(r.stderr, file=sys.stderr)
        raise SystemExit(tr('helm dry-run 실패 ({0})', 'helm dry-run failed ({0})', r.returncode))

    get_argv = ["helm", "get", "manifest", meta["release"],
                "-n", meta["namespace"]]
    if context:
        get_argv += ["--kube-context", context]
    g = _run_quiet(get_argv, timeout=60)
    if g.returncode != 0:
        # live release 를 못 읽으면 비교 불가 — 종전처럼 전체 덤프로 폴백.
        print(tr('ⓘ live release 매니페스트를 읽지 못해 전체 dry-run 출력을 보여줍니다', 'ⓘ Failed to read live release manifest, showing full dry-run output'),
              file=sys.stderr)
        print(_redact_secret_docs(r.stdout))
        return

    new_docs = _manifest_docs(r.stdout)
    live_docs = _manifest_docs(g.stdout)
    added = sorted(k for k in new_docs if k not in live_docs)
    removed = sorted(k for k in live_docs if k not in new_docs)
    changed = sorted(
        k for k in new_docs
        if k in live_docs and _canon(new_docs[k]) != _canon(live_docs[k])
    )

    if not added and not removed and not changed:
        print(tr('\n✓ 변경 없음 — live release 와 렌더 결과가 동일합니다', '✓ No change — render results are the same as live release'))
        return

    if not live_docs:
        print(tr('\n신규 설치 — {0} 개 리소스가 생성됩니다:', 'New install — {0} resources will be created:', len(added)))
    else:
        print(tr('\n변경 요약: {0} 변경 / {1} 추가 / {2} 삭제', 'Summary of changes: {0} change / {1} added / {2} deleted', len(changed), len(added), len(removed)))
    for k in added:
        print(f"  + {k}")
    for k in removed:
        print(f"  - {k}")
    for k in changed:
        print(f"\n  ~ {k}")
        diff = difflib.unified_diff(
            _canon(live_docs[k]).splitlines(),
            _canon(new_docs[k]).splitlines(),
            fromfile="live", tofile="rendered", n=3, lineterm="",
        )
        for line in diff:
            print(f"    {line}")


def _declared_nextauth_url(meta: dict, repo_root: Path) -> str:
    """values 레이어가 adminUi.nextauthUrl 을 선언했으면 그 값 — 채택 배포의
    고정 도메인/내부 DNS 는 2-phase 의 ALB 주입으로 덮어쓰면 안 된다
    (ingress host 는 비운 채 URL 만 잡는 방식도 유효한 구성이다)."""
    for layer in meta.get("values_layers") or []:
        lp = Path(layer)
        lp = lp if lp.is_absolute() else repo_root / lp
        try:
            vals = yaml.safe_load(lp.read_text())
            v = (vals.get("adminUi") or {}).get("nextauthUrl") \
                if isinstance(vals, dict) else None
            if v:
                return str(v)
        except (OSError, UnicodeDecodeError, yaml.YAMLError):
            continue
    return ""


def _human_declared_chat_agent(env_dir: Path) -> bool:
    """사람이 env 의 변수 채널 어딘가에 enable_chat_agent=true 를 선언했는지.

    HCL(tfvars/auto.tfvars — `= true` 와 `= "true"`, terraform 은 string
    "true" 를 bool 로 강제변환한다) + JSON(tfvars.json/auto.tfvars.json —
    tfvars_clean 이 {} 본문을 제거하므로 원문 스캔) + TF_VAR 환경변수까지
    본다. 하나라도 놓치면 사람 소유 Runtime 을 매 apply 삭제/재생한다."""
    from .render.common import tfvars_clean
    from .render.eks import _env_tfvars_texts
    # terraform 은 채널 순서대로 읽어 마지막 선언이 이긴다 — true 를 찾은
    # 존재만 보고 나중 채널의 = false 를 무시하면 effective-off 인데도
    # 사람 소유로 판정해 Runtime 을 영구 잔여시킨다. 마지막 선언으로 본다.
    _m = re.findall(r'(?m)^\s*enable_chat_agent\s*=\s*"?(true|false)"?',
                    tfvars_clean("\n".join(_env_tfvars_texts(env_dir))))
    # _env_tfvars_texts 가 JSON 채널도 terraform 순서로 펼쳐 주므로
    # 마지막 선언이 HCL/JSON 어느 쪽이든 실효값이다.
    if _m:
        return _m[-1] == "true"
    return os.environ.get("TF_VAR_enable_chat_agent", "").strip().lower() \
        in ("true", "1")


def _declared_environment(env_dir: Path) -> str:
    """env_dir 의 terraform 자동로드 채널에서 environment 의 '실효' 선언을 읽는다.

    terraform 로드 순서(문서 명세)는 terraform.tfvars → terraform.tfvars.json
    → *.auto.tfvars / *.auto.tfvars.json 을 파일명 사전순으로 **나중 파일이
    이긴다**. 첫 매치를 반환하면 override 파일이 있는 디렉토리를 잘못 판정해
    다른 env 의 state 에 쓰는 걸 통과시킨다 — 순서대로 전부 읽어 마지막
    선언을 취한다. -var-file 전용 파일(prod.tfvars.json 등)은 자동로드가
    아니므로 제외. TF_VAR_environment 는 디렉토리에 영속되지 않아 보지 않는다."""
    from .render.common import tfvars_clean
    # 숫자/tfvars 문자열변환 값(environment = 5)도 terraform 은 수용한다 —
    # 인용 없는 값도 '선언됨'으로 봐야 과잉 통과가 아니라 과잉 차단이 된다
    pat = re.compile(r'(?m)^\s*environment\s*=\s*"?([^"\s]+)"?\s*$')
    found = ""

    def _hcl(p: Path) -> None:
        nonlocal found
        try:
            ms = pat.findall(tfvars_clean(p.read_text()))
        except (OSError, UnicodeDecodeError):
            return
        if ms:
            found = ms[-1]

    def _json(p: Path) -> None:
        nonlocal found
        try:
            data = json.loads(p.read_text())
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return
        if isinstance(data, dict) and data.get("environment"):
            found = str(data["environment"])

    _hcl(env_dir / "terraform.tfvars")
    _json(env_dir / "terraform.tfvars.json")
    for f in sorted({*env_dir.glob("*.auto.tfvars"),
                     *env_dir.glob("*.auto.tfvars.json")}, key=lambda p: p.name):
        (_json if f.name.endswith(".json") else _hcl)(f)
    return found


def _check_env_dir_declared(cfg: GatewayConfig, env_dir: Path | None,
                            hard: bool) -> None:
    """env_dir 의 environment 선언이 yaml env 와 다른지 검사.

    선언 불일치 = 이 디렉토리의 terraform state 는 다른 env 소유 — managed
    수렴(apply)은 그 state 에 쓰므로 hard 면 거부한다. 판독 불가(공유·
    채택 env·json 만 있는 형태 포함)인데 dir 이름마저 다르면 경고만 —
    dir 이름과 env 이름이 다른 정상 구성도 있어 거부는 못 한다."""
    if not env_dir or not env_dir.is_dir():
        return
    declared = _declared_environment(env_dir)
    if declared and declared != cfg.env:
        msg = tr("{0} 의 environment 선언은 '{1}' 입니다 — yaml env '{2}' 와 다른 state 라 관리 대상이 아닙니다. deploy.tf_env_dir 지정을 확인하세요", "{0} declares environment '{1}' — its state belongs to a different env than yaml env '{2}'. Check deploy.tf_env_dir", env_dir, declared, cfg.env)
        if hard:
            raise SystemExit(msg + tr(' — managed terraform 적용을 거부합니다', '— Managed terraform refuses to apply'))
        print(f"⚠ {msg}", file=sys.stderr)
    elif not declared:
        # 이름-일치 통과는 관례 루트(environments/) 아래 디렉토리에만 인정한다 —
        # tf_env_dir: /tmp/dev + env: dev 처럼 경로 이름이 우연히 env 와 같으면
        # 외부 state 에 managed 수렴/destroy 가 아무 경고 없이 쓰인다.
        envs_root = (Path(__file__).resolve().parents[3]
                     / "deployment" / "terraform" / "environments")
        try:
            under_envs = env_dir.resolve().is_relative_to(envs_root.resolve())
        except OSError:
            under_envs = False
        if not (under_envs and env_dir.name in (cfg.env,
                                                f"llm-gateway-{cfg.env}")):
            print(tr('⚠ {0} 에서 environment 선언을 판독할 수 없고 관례 env 디렉터리도 아닙니다 — 채택/공유 env 라면 이 디렉토리의 state 가 의도한 환경의 것인지 대조하세요', '⚠ The environment declaration in {0} is unreadable and is not a custom env directory — if it is an adopted/shared env, check that the state of this directory is that of the intended environment.', env_dir),
                  file=sys.stderr)


def _kube_context_cluster(context: str) -> str:
    """kubectl context 가 현재 가리키는 클러스터명 (미해석 시 "").

    context="" 면 --context 플래그 자체를 생략해 current-context 를 해석한다 —
    빈 문자열을 넘기면 kubectl 버전에 따라 'context "" not found' 로 실패해
    검증이 조용히 스킵된다 (teardown 의 current-context 검사가 무력화)."""
    cmd = ["kubectl", "config", "view", "--minify",
           "-o", "jsonpath={.contexts[0].context.cluster}"]
    if context:
        cmd += ["--context", context]
    r = _run_quiet(cmd, timeout=15)
    if r.returncode != 0:
        return ""
    return r.stdout.strip().rsplit("/", 1)[-1]


def _check_context_cluster(outs: dict, context: str, hard: bool) -> None:
    """명시적 --context 가 backend 와 다른 클러스터로 해석되면 경고/차단.

    update_kubeconfig 는 --alias 로 그 context 를 outs 클러스터로 재지정하므로,
    기존 context 가 다른 클러스터를 가리키면 사전에 막지 않으면 타깃 전환 +
    context 이름 덮어쓰기가 조용히 일어난다."""
    tf_cluster = str(outs.get("cluster_name") or "")
    if not context or not tf_cluster:
        return
    ctx_cluster = _kube_context_cluster(context)
    if ctx_cluster and ctx_cluster != tf_cluster:
        msg = tr("--context '{0}' 는 클러스터 '{1}' 를 가리키는데 terraform backend 의 클러스터는 '{2}' 입니다 — 다른 클러스터를 대상으로 배포하거나 context 이름이 덮어씌워집니다", "--context '{0}' points at cluster '{1}', but the terraform backend cluster is '{2}' — you would deploy to a different cluster or overwrite the context name", context, ctx_cluster, tf_cluster)
        if hard:
            raise SystemExit(tr('❌ {0} — context 이름 또는 gateway.yaml 의 tfstate 선언을 확인하세요', '❌ {0} — Check the context name or tfstate declaration in gateway.yaml', msg))
        print(f"⚠ {msg}", file=sys.stderr)


def _warn_missing_ecr_tags(cfg: GatewayConfig, region: str,
                           migration_image: str = "") -> None:
    """선언된 image tag 가 ECR 에 실제 있는지 확인 — 없으면 helm upgrade 는
    성공해도 pod 는 ImagePullBackOff 로 죽는다.

    update 경로(deploy apply)는 이미지를 build/push 하지 않는다(bootstrap 만
    한다) — 태그만 올리고 apply 하면 조용히 배포가 깨지므로 preview 단계에서
    미리 경고한다. 비-ECR 레지스트리(docker hub·사내 harbor 등)는
    describe-images 로 확인할 수 없어 스킵한다.

    migration_image: _migration_image 가 values 레이어에서 역산한 실효
    이미지 — images.tag/tags.migration 둘 다 비면 helm 은 env overlay 핀에
    폴백하는데 스캐폴드된 dev 핀은 사용자 ECR 에 없어 같은 함정이 된다."""
    from .bootstrap import EKS_SERVICES

    registry = (cfg.images.registry or "").rstrip("/")
    reg_id = ""
    if registry:
        if ".dkr.ecr." not in registry:
            return  # 비-ECR 레지스트리는 확인 불가 — 경고 없이 스킵
        reg_id = registry.split(".", 1)[0]

    pairs: list[tuple[str, str]] = []
    for helm_key, repo, _ in EKS_SERVICES:
        tag = (cfg.images.tags or {}).get(helm_key) or cfg.images.tag
        if tag and (repo, tag) not in pairs:
            pairs.append((repo, tag))
    # scheduler 는 admin-api repo 를 별도 태그로 당긴다(push_images_eks 와 동일 규약)
    sched = (cfg.images.tags or {}).get("scheduler")
    api_tag = (cfg.images.tags or {}).get("adminApi") or cfg.images.tag
    if sched and sched != api_tag and ("admin-api", sched) not in pairs:
        pairs.append(("admin-api", sched))
    # migration env-overlay 폴백 — 단일 tag/tags.migration 미선언 시 helm 실효
    # 태그는 env values 핀(스캐폴드 dev 태그일 수 있음). 선언 태그 검사와
    # 같은 함정이라 env 핀도 ECR 존재를 확인한다.
    if (not cfg.images.tag
            and not (cfg.images.tags or {}).get("migration")
            and migration_image and ":" in migration_image):
        img_no_tag, _, mig_tag = migration_image.rpartition(":")
        # URI = registry/repo:tag — repo 는 llm-gateway/* 규약일 때만 아래
        # describe-images 와 맞다. 커스텀 repository 는 조회 불가라 스킵.
        mig_repo = (img_no_tag.split("/", 1)[1] if "/" in img_no_tag else "")
        if mig_repo.startswith("llm-gateway/"):
            mig_repo = mig_repo.removeprefix("llm-gateway/")
        else:
            mig_repo = ""
        if mig_repo and mig_tag and (mig_repo, mig_tag) not in pairs:
            pairs.append((mig_repo, mig_tag))
    if not pairs:
        return

    missing: list[str] = []
    unverifiable = False
    for repo, tag in pairs:
        argv = ["aws", "ecr", "describe-images", "--repository-name",
                f"llm-gateway/{repo}", "--image-ids", f"imageTag={tag}",
                "--region", region, "--output", "json"]
        if reg_id:
            argv += ["--registry-id", reg_id]
        r = _run_quiet(argv, timeout=30)
        if r.returncode == 0:
            continue
        err = r.stderr or ""
        if "NotFoundException" in err:
            missing.append(f"llm-gateway/{repo}:{tag}")
        else:
            unverifiable = True  # 권한·네트워크 등 조회 자체 실패 — 판단 유보
    if missing:
        print(
            tr('⚠ ECR 에 없는 이미지 태그가 선언됐습니다: {0}\n  deploy apply 는 이미지를 build/push 하지 않습니다 — 먼저 build+push 하거나 태그를 되돌리세요. 그대로 진행하면 해당 서비스는 ImagePullBackOff 합니다', '⚠ An image tag not in the ECR was declared: {0}\n  deploy apply does not build/push the image — build+push first or revert the tag. If you proceed as is, the service will ImagePullBackOff.', ', '.join(missing)), file=sys.stderr)
    elif unverifiable:
        print(tr('ⓘ ECR 이미지 태그 존재 확인에 실패했습니다(권한/네트워크) — 선언 태그가 이미 push 돼 있는지 별도 확인이 필요합니다', 'ⓘ Failed to check the existence of the ECR image tag (permissions/network) — You need to separately check whether the declaration tag has already been pushed.'),
              file=sys.stderr)


def plan(cfg: GatewayConfig, gen_dir: Path, repo_root: Path, context: str = "") -> None:
    """helm upgrade --dry-run — 무엇이 바뀌는지만 보여준다.

    dry-run 덤프는 전체 매니페스트라 읽기 어렵다 — 렌더 결과를 live release
    매니페스트와 정규화 비교해 변경/추가/삭제된 리소스와 unified diff 만
    보여준다. live 를 읽지 못하면 종전처럼 전체 덤프로 폴백한다."""
    if cfg.features.bi_insight and not chatagent.build_tree_exists(repo_root):
        # archive_file data source 가 build/ 트리를 zip 한다 — 없으면 tf
        # plan/apply 모두 'missing directory' 로 실패. preview 는 존재만
        # 필요하니 이미 있으면 pip 재빌드를 건너뛴다 (apply 는 항상 새로 빌드).
        chatagent.ensure_lambda_build(repo_root)
    meta = load_meta(gen_dir, repo_root)
    env_dir = repo_root / meta["env_dir"] if meta.get("env_dir") else None
    _check_env_dir_declared(cfg, env_dir, hard=False)
    if env_dir and env_dir.is_dir():
        # 항상 선언된 backend 로 reconfigure — .terraform 캐시가 낡은 backend 를
        # 가리키면 tf_outputs 가 다른 env 의 state 를 읽어 stale --set 이
        # 들어간다 (managed 대상이 없으면 stale 이 어디서도 교정되지 않는다)
        ini = _tf_init(cfg, env_dir)
        if ini.returncode != 0:
            print(tr('⚠ terraform init 실패 — {0}\n  새 머신이라면 deploy.tfstate_bucket/tfstate_table 선언을 확인하세요', "⚠ terraform init failed — {0}\n  If it's a new machine, check the deploy.tfstate_bucket/tfstate_table declaration", (ini.stderr or '').strip()[:200]), file=sys.stderr)
            _warn_stale_backend(cfg, env_dir)
    outs = tf_outputs(env_dir) if env_dir else {}
    _warn_version_drift(cfg, outs)
    # soft 경고로 두면 이어지는 update-kubeconfig --alias 가 확인 전에 기존
    # context 를 backend 클러스터로 덮어쓴다 — preview(--plan)만 띄워도
    # kubeconfig 가 변형되고, apply() 의 hard 검사는 이미 재지정된 context 를
    # 읽어 영구 무력화된다. 불일치면 변형 전에 여기서 멈춘다.
    _check_context_cluster(outs, context, hard=True)
    if outs.get("cluster_name"):
        # helm --dry-run=server 도 API 접근이 필요 — preview 전에 등록한다
        # (apply() 와 동일한 멱등 호출).
        from .bootstrap import update_kubeconfig
        update_kubeconfig(outs, cfg.aws.region, context)
    if env_dir and not outs:
        print(tr('ⓘ {0} 의 terraform output 이 없습니다 — 동적 --set 값(DB/Redis/IRSA/cognito) 없이 dry-run 합니다', 'ⓘ There is no terraform output of {0} — dry-run without dynamic --set values \u200b\u200b(DB/Redis/IRSA/cognito)', meta['env_dir']), file=sys.stderr)
    missing = _infra_missing(cfg, outs)
    if missing:
        print(tr('ⓘ {0} 가 terraform output 에 없습니다 — apply 시 targeted terraform apply({1})가 먼저 실행됩니다', 'ⓘ {0} is not in terraform output — When applying, targeted terraform apply({1}) is executed first.', ', '.join(missing), ' '.join(_infra_targets(cfg))), file=sys.stderr)
    elif meta.get("env_dir"):
        # output 은 있지만 선언 키(ARN·mantle·기능 플래그)가 live 와 어긋난 경우 —
        # 확인 게이트 전에 terraform diff 도 보여준다.
        p = _managed_infra_plan(cfg, gen_dir, repo_root / meta["env_dir"],
                                context)
        if p is not None and p.returncode == 2:
            print(tr('ⓘ managed 인프라 overlay 와 live 가 어긋납니다 — apply 시 검증된 plan 으로 수렴합니다({0})', 'ⓘ Managed infrastructure overlay and live are mismatched — converges to verified plan when applied ({0})', ' '.join(_infra_targets(cfg))),
                  file=sys.stderr)
            print(p.stdout)
        elif p is not None and p.returncode != 0:
            print(tr('⚠ managed 인프라 plan 실패(rc={0}) — {1}', '⚠ managed infrastructure plan failed (rc={0}) — {1}', p.returncode, (p.stderr or '').strip()[:200]), file=sys.stderr)
    if cfg.features.web_search:
        url = websearch.status_url(cfg.env, repo_root,
                                   outs.get("gateway_proxy_role_arn", ""))
        if url:
            print(tr('ⓘ web_search: AgentCore Gateway {0} 를 --set 합니다', 'ⓘ web_search: --set AgentCore Gateway {0}', url),
                  file=sys.stderr)
        else:
            print(tr('ⓘ web_search: AgentCore Gateway 가 없습니다 — apply 시 프로비저닝(provision_agentcore_websearch.py deploy)합니다', 'ⓘ web_search: There is no AgentCore Gateway — provision when applying (provision_agentcore_websearch.py \u200b\u200bdeploy)'),
                  file=sys.stderr)
    if cfg.features.bi_insight:
        arn = chatagent.status_arn(repo_root, outs, env_name=cfg.env,
                                   region=cfg.aws.region)
        if arn:
            print(tr('ⓘ bi_insight: AgentCore Runtime {0} 을 --set 합니다', 'ⓘ bi_insight: --set AgentCore Runtime {0}', arn),
                  file=sys.stderr)
        else:
            print(tr('ⓘ bi_insight: AgentCore Runtime 이 없습니다 — apply 시 프로비저닝(provision_agentcore_chatagent.py deploy)합니다', 'ⓘ bi_insight: There is no AgentCore Runtime — provision when applying (provision_agentcore_chatagent.py deploy)'),
                  file=sys.stderr)
    if cfg.features.pricing_lambda:
        st = pricinglambda.status(
            cfg.aws.region, cfg.env,
            (outs.get("admin_api_role_arn") or "").rsplit("/", 1)[-1])
        print(tr('ⓘ pricing_lambda: function={0} role={1} invoke={2} — apply 시 없는 것만 보장합니다', 'ⓘ pricing_lambda: function={0} role={1} invoke={2} — only guarantees that it is not present when applying', pricinglambda.display_status(st['function']), pricinglambda.display_status(st['role']), pricinglambda.display_status(st['invoke'])),
              file=sys.stderr)
    _warn_missing_ecr_tags(
        cfg, cfg.aws.region,
        migration_image=_migration_image(cfg, meta, gen_dir, repo_root))
    set_args = dynamic_set_args(cfg, outs, cfg.aws.region)
    # plan diff 도 apply 와 같은 --set 을 써야 한다 — status 조회만 하고
    # --set 을 안 넣으면 dry-run manifest 가 env 미주입으로 렌더돼
    # "ARN 이 지워진다" 는 거짓 wipe diff 를 보인다 (실제 apply 는 주입함).
    if cfg.features.web_search and url:
        set_args += [
            "--set", f"gatewayProxy.env.AGENTCORE_GATEWAY_URL={url}",
            "--set", f"gatewayProxy.env.AGENTCORE_REGION={websearch.AGENTCORE_REGION}",
            "--set", f"gatewayProxy.env.AGENTCORE_TARGET_ID={websearch.TARGET_ID}",
            # admin UI 의 웹서치 토글이 실제 프로비저닝 상태를 표시하도록
            # admin-api 에도 같은 쌍을 준다 (URL 없이 flag 만 두면 미배포인데
            # 켜짐으로 보이는 오판 방지 — 둘 다 있을 때만 배포됨으로 판정)
            "--set", "adminApi.env.WEB_SEARCH_ENABLED=true",
            "--set", f"adminApi.env.AGENTCORE_GATEWAY_URL={url}"]
    if cfg.features.bi_insight and arn:
        set_args += [
            "--set", f"adminApi.env.AGENTCORE_RUNTIME_ARN={arn}",
            "--set",
            f"adminApi.env.AGENTCORE_REGION={chatagent.resolved_region(cfg.aws.region)}",
            "--set", "adminUi.env.CHAT_ENABLED=true"]
        for key, out_key in (
                ("LAMBDA_QUERY_DB", "chat_agent_query_db_function"),
                ("CHAT_STAGING_BUCKET", "chat_agent_staging_bucket")):
            if outs.get(out_key):
                set_args += ["--set", f"adminApi.env.{key}={outs[out_key]}"]
    # apply 가 주입하는 런타임 --set 을 preview 에도 넣는다 — cert-arn/lambda/
    # nextauthUrl 이 빠지면 live 매니페스트 기준 거짓 삭제 diff 가 보인다.
    # 생성·프로비저닝은 apply 몫이고 여기선 읽기 전용 조회만 한다.
    if cfg.domain.mode == "route53-acm" and cfg.domain.name:
        arn_, cst = _find_domain_cert(cfg.domain.name, cfg.aws.region)
        if arn_ and cst == "ISSUED":
            for key in ("gateway", "adminUi", "adminApi"):
                set_args += ["--set-string",
                             f"ingress.{key}.annotations."
                             "alb\\.ingress\\.kubernetes\\.io/"
                             "certificate-arn=" + arn_]
    if cfg.domain.mode == "selfsigned-temp":
        cn = f"llm-gateway-{cfg.env}-selfsigned"
        # apply 의 ensure_selfsigned_cert 와 같은 재사용 조건 — ISSUED 만
        # (EXPIRED 재사용은 리스너 부착 거절 → preview 도 실제와 맞춘다).
        r = _run_quiet(["aws", "acm", "list-certificates",
                        "--region", cfg.aws.region,
                        "--query", f"CertificateSummaryList[?DomainName=='{cn}'"
                                   " && Status=='ISSUED'].CertificateArn | [0]",
                        "--output", "text"], timeout=30)
        sarn = (r.stdout or "").strip()
        if r.returncode == 0 and sarn and sarn != "None":
            set_args += ["--set-string",
                         "ingress.adminUi.annotations."
                         "alb\\.ingress\\.kubernetes\\.io/"
                         "certificate-arn=" + sarn]
    if cfg.features.pricing_lambda:
        # apply 는 ensure 후 함수명(fn_name)을 주입한다 — status() 의
        # 'function' 필드는 'Active'/'미배포' 표시 문자열이라 그대로 쓰면
        # preview↔apply 값이 어긋나고 live 의 실제 함수명이 지워지는
        # 거짓 wipe diff 를 다시 만든다.
        set_args += ["--set",
                     "adminApi.env.LITELLM_PRICING_LAMBDA="
                     f"{pricinglambda.fn_name(cfg.env)}"]
    if not cfg.domain.name and not live_ingress_rule_host(meta, context) \
            and not _declared_nextauth_url(meta, repo_root):
        host = live_alb_hostname(meta, context)
        if host:
            scheme = "https" if cfg.domain.mode == "selfsigned-temp" else "http"
            set_args += ["--set", f"adminUi.nextauthUrl={scheme}://{host}"]
    _plan_diff(_helm_argv(meta, set_args, dry_run=True, context=context),
               meta, repo_root, context)


def apply(cfg: GatewayConfig, gen_dir: Path, repo_root: Path, context: str = "") -> dict:
    meta = load_meta(gen_dir, repo_root)
    env_dir = repo_root / meta["env_dir"] if meta.get("env_dir") else None
    # 다른 env 선언의 env_dir 에 managed 수렴이 쓰기 전에 차단 — teardown
    # (cli.py)과 같은 env_dir 소유 검증이다.
    _check_env_dir_declared(cfg, env_dir, hard=True)
    if env_dir and env_dir.is_dir():
        # 항상 선언된 backend 로 reconfigure — 낡은 캐시면 tf_outputs 가 다른
        # env 의 state 를 읽는다. init 실패 원인(백엔드 설정/권한)을 숨기면
        # 아래의 일반 경고만 남는다.
        ini = _tf_init(cfg, env_dir)
        if ini.returncode != 0:
            print(tr('⚠ terraform init 실패 — {0}\n  새 머신이라면 deploy.tfstate_bucket/tfstate_table 선언을 확인하세요', "⚠ terraform init failed — {0}\n  If it's a new machine, check the deploy.tfstate_bucket/tfstate_table declaration", (ini.stderr or '').strip()[:200]), file=sys.stderr)
            _warn_stale_backend(cfg, env_dir)
    outs = tf_outputs(env_dir) if env_dir else {}
    _warn_version_drift(cfg, outs)
    # ensure_infra 의 managed apply 가 enable_chat_agent=false 로 output 을
    # 재저장하면 아래 off-teardown 신호(chat_agent_name 실측)가 지워져 유료
    # Runtime 이 고아화된다 — 수렴 전 실측을 스냅샷한다.
    pre_chat_name = outs.get("chat_agent_name", "") or ""
    _check_context_cluster(outs, context, hard=True)
    if env_dir and not outs and _infra_missing(cfg, outs):
        # outputs 가 전혀 비어 있는데 helm release 가 살아 있다 = tfstate 가
        # 이 배포의 것이 아닐 가능성이 높다(wrong bucket/키). 그대로 두면
        # _infra_missing 이 "전부 미생성"으로 판정해 required apply 가
        # 다른 state 에 신규 리소스를 만들다 중간에 이름 충돌로 죽는다.
        # (outputs 없이 values 임베디드로 도는 외부-인프라 배포는 선언 기능이
        #  없으면 missing 이 비므로 이 가드를 통과한다)
        ctx_args = ["--kube-context", context] if context else []
        _hs = _run_quiet(["helm", "status", meta["release"], "-n",
                          meta["namespace"], *ctx_args], cwd=repo_root)
        if _hs.returncode == 0:
            raise SystemExit(
                tr("helm release '{0}' 는 배포돼 있는데 {1} 의 terraform outputs 가 비어 있습니다 — tfstate_bucket 이 이 env 의 state 를 가리키는지(deploy.tfstate_bucket/tf_env_dir) 확인하세요. 다른 state 에 중복 생성하는 것을 차단했습니다", "helm release '{0}' is deployed, but the terraform outputs of {1} are empty — check that tfstate_bucket points to the state of this env (deploy.tfstate_bucket/tf_env_dir). Blocked duplicate creation in other states", meta['release'], env_dir))
    if env_dir and not outs:
        print(tr('⚠ {0} 의 terraform output 이 없습니다 — DB/Redis/IRSA/Cognito 동적 --set 이 전부 빠집니다. env values 가 실측 엔드포인트를 자체 보유한 경우(외부 인프라)만 유효하고, 그렇지 않으면 placeholder 로 배포돼 파드가 뜨지 않습니다. terraform env apply 여부를 확인하세요 — helm 은 계속 진행합니다', '⚠ There is no terraform output for {0} — DB/Redis/IRSA/Cognito dynamic --set are all missing. env values \u200b\u200bis only valid if it has its own ground truth endpoint (external infrastructure); otherwise, it will be deployed as a placeholder and the pod will not appear. Check whether terraform env apply — helm continues', meta['env_dir']),
              file=sys.stderr)
    if cfg.features.bi_insight:
        # archive_file data source 가 build/ 트리를 zip 한다 — 없으면
        # managed overlay 의 plan/apply 가 'missing directory' 로 실패.
        chatagent.ensure_lambda_build(repo_root)
    if env_dir:
        # ensure_infra 안에서도 kubectl(ALB dims 발견)을 쓰므로 등록이 먼저다
        # — 컨텍스트 부재 실패·다른 클러스터 오배포 방지 (멱등, --alias).
        if outs.get("cluster_name"):
            from .bootstrap import update_kubeconfig
            update_kubeconfig(outs, cfg.aws.region, context)
        prev_cluster = outs.get("cluster_name")
        outs = ensure_infra(cfg, gen_dir, env_dir, outs, context)
        # targeted apply 가 outputs 를 갱신했다면(콜드머신 첫 수렴 등) 방금
        # 얻은 cluster_name 도 등록한다.
        if outs.get("cluster_name") and outs["cluster_name"] != prev_cluster:
            from .bootstrap import update_kubeconfig
            update_kubeconfig(outs, cfg.aws.region, context)
    saml_email.reconcile(cfg, outs.get("cognito_user_pool_id"))
    set_args = dynamic_set_args(cfg, outs, cfg.aws.region)

    # install-guide §5-1/§5-2 자동화 — AgentCore Gateway 를 만들고(멱등) URL 을
    # pod env 로 주입한다. caller 는 gateway-proxy IRSA — InvokeGateway 스코프.
    if cfg.features.web_search:
        url = websearch.ensure_gateway_url(
            cfg.env, repo_root,
            caller_role_arn=outs.get("gateway_proxy_role_arn", ""))
        if not url:
            # 프로비저너 실패인데 라이브에 이미 URL 이 주입돼 있으면 보존한다 —
            # --set 누락으로 helm 이 values 의 placeholder/빈 값으로 덮어
            # 멀쩡한 검색을 끊는 사고 방지 (bi_insight 의 ARN 보존과 같은
            # 계약 — 실제 인시던트로 확인된 유형).
            prev = _live_deploy_env(meta, "gateway-proxy",
                                    "AGENTCORE_GATEWAY_URL", context)
            # --set 은 콤마가 값 구분자다 — 매니페스트 기록이어도 형식 검증
            # 없이 재주입하면 'url,adminUi.env.X=y' 형태가 두 번째 키를 주조한다.
            if prev and re.fullmatch(r"https://[^\s,\\'\"]+", prev):
                url = prev
                print(tr('⚠ web_search: 프로비저너 실패 — 라이브 URL 을 보존해 재주입합니다 (Gateway 상태는 doctor 로 확인)', '⚠ web_search: Provisioner failure — preserve and re-inject live URL (check gateway status with doctor)'),
                      file=sys.stderr)
            elif prev:
                print(tr('⚠ web_search: 라이브 URL 형식이 비정상입니다 — 보존 주입을 건너뜁니다 (값을 수동 확인하세요)', '⚠ web_search: Live URL format is invalid — skip retention injection (check values \u200b\u200bmanually)'), file=sys.stderr)
        if url:
            set_args += [
                "--set", f"gatewayProxy.env.AGENTCORE_GATEWAY_URL={url}",
                "--set", f"gatewayProxy.env.AGENTCORE_REGION={websearch.AGENTCORE_REGION}",
                "--set", f"gatewayProxy.env.AGENTCORE_TARGET_ID={websearch.TARGET_ID}"]
        else:
            print(tr('⚠ web_search URL 을 얻지 못했습니다 — WEB_SEARCH_ENABLED 만 켜진 상태로 진행합니다 (라우터가 검색을 건너뜀)', "⚠ Didn't get web_search URL — just proceed with WEB_SEARCH_ENABLED turned on (router skips search)"), file=sys.stderr)

    # bi_insight — AgentCore Runtime 을 만들고(멱등) ARN/연결 env 를 admin-api
    # pod env 로 주입한다. 인프라(ECR·role·staging·Lambdas)는 managed overlay
    # (module.agentcore_runtime)가 먼저 보장한다 — outputs 가 없으면
    # _infra_missing 이 먼저 targeted apply 를 돌렸다.
    # 프로비저너는 chat_reader 비밀번호도 같이 동기화한다 — SM 비밀번호를 채우고
    # kubectl pod(migration 이미지)으로 ALTER ROLE 을 실행한다.
    # 실패해도 배포를 중단하지 않는다 — env 미주입으로 라우터가 503 graceful-off.
    if cfg.features.bi_insight:
        # 기능이 다시 켜지면 teardown 마커는 무의미 — Runtime 이 ensure 된다.
        _mark_pending(gen_dir, "chatagent", False)
        arn = chatagent.ensure_runtime_arn(
            repo_root, outs, meta=meta,
            migration_image=_migration_image(cfg, meta, gen_dir, repo_root),
            context=context, env_name=cfg.env, region=cfg.aws.region)
        if not arn:
            # 프로비저너 실패인데 라이브에 이미 ARN 이 주입돼 있으면 그대로
            # 유지한다 — --set 누락으로 helm 이 values.yaml 기본 '' 으로
            # 덮어 멀쩡한 채팅 설정을 지우는 사고 방지 (리전 오조회로 실제
            # 발생). Runtime 이 실제로 삭제됐다면 재주입해도 503 — wipe 와
            # 같은 최종 상태라 graceful-off 계약은 유지된다.
            prev = _live_deploy_env(meta, "admin-api",
                                    "AGENTCORE_RUNTIME_ARN", context)
            if prev and re.fullmatch(r"arn:aws[a-z-]*:[^\s,\\'\"]+", prev):
                arn = prev
                print(tr('⚠ bi_insight: 프로비저너 실패 — 라이브 ARN 을 보존해 재주입합니다 (Runtime 삭제 여부는 doctor 로 확인)', '⚠ bi_insight: Provisioner failure — preserve and re-inject the live ARN (check with doctor to see if the runtime has been deleted)'),
                      file=sys.stderr)
            elif prev:
                print(tr('⚠ bi_insight: 라이브 ARN 형식이 비정상입니다 — 보존 주입을 건너뜁니다 (값을 수동 확인하세요)', '⚠ bi_insight: Live ARN format is abnormal — skip preservation injection (check value manually)'), file=sys.stderr)
        if arn:
            set_args += [
                "--set", f"adminApi.env.AGENTCORE_RUNTIME_ARN={arn}",
                "--set",
                f"adminApi.env.AGENTCORE_REGION={chatagent.resolved_region(cfg.aws.region)}",
                # admin-ui 서버사이드 게이트 — /chat 페이지·사이드바 메뉴가
                # 이 env 로 표시 여부를 판정한다 (admin-ui/src/app/chat/page.tsx)
                "--set", "adminUi.env.CHAT_ENABLED=true"]
            for key, out_key in (
                    ("LAMBDA_QUERY_DB", "chat_agent_query_db_function"),
                    ("CHAT_STAGING_BUCKET", "chat_agent_staging_bucket")):
                if outs.get(out_key):
                    set_args += ["--set", f"adminApi.env.{key}={outs[out_key]}"]
        else:
            print(tr('⚠ bi_insight: Runtime ARN 을 얻지 못했습니다 — /chat 은 503 (미구성) 상태로 진행합니다', '⚠ bi_insight: Failed to get Runtime ARN — /chat goes with status 503 (Unconfigured)'), file=sys.stderr)
    elif outs.get("chat_agent_name") or pre_chat_name \
            or "chatagent" in _pending_teardown(gen_dir):
        # 선언 off 인데 모듈이 아직 살아 있다 = 켰던 적이 있는 첫 off apply.
        # 단 env tfvars 에 enable_chat_agent=true 를 사람이 선언한 경우는
        # 사람 소유 — 매 apply 삭제/재생 루프가 되므로 건드리지 않는다.
        human_owned = False
        if env_dir:
            human_owned = _human_declared_chat_agent(env_dir)
        if human_owned:
            print(tr('ⓘ enable_chat_agent=true 가 env tfvars 에 선언돼 있습니다 — bi_insight off 지만 Runtime 은 사람 소유라 유지합니다', 'ⓘ enable_chat_agent=true is declared in env tfvars — bi_insight is off, but Runtime is maintained because it is owned by people.'),
                  file=sys.stderr)
        else:
            # 프로비저너 소유 Runtime 도 정리 — terraform 밖 리소스라 destroy 에 안
            # 잡힌다. outputs 가 없으면(한 번도 안 켬·이미 정리) API 호출 자체를
            # 건너뛴다 — agentcore 권한 없는 배포에서 매번 경고가 나오는 것 방지.
            ok = chatagent.teardown(
                repo_root, cfg.env, region=cfg.aws.region,
                # ensure_infra 가 output 을 지웠을 수 있으므로 수렴 전
                # 스냅샷을 실측 fallback 으로 둔다.
                chat_agent_name=(outs.get("chat_agent_name")
                                 or pre_chat_name),
                env_dir=env_dir)
            _mark_pending(gen_dir, "chatagent", not ok)

    # web_search/pricing_lambda 도 off 면 수렴 삭제 — bi_insight 의 off-teardown
    # 과 같은 계약이다. 둘 다 terraform 밖 프로비저너 소유라 안 지우면 과금/
    # 노출 표면(공개 Gateway·Lambda)이 영구 잔여한다. 신호는 "이전 apply 가
    # 라이브에 env 를 주입한 흔적" — 채택 배포에서 사람이 만든 동명 리소스를
    # 선언 off 한 번으로 지우는 오타겟을 막는다 (teardown 자체는 멱등·
    # 이름 범위 삭제라 한 번도 안 켠 env 에선 NotFound no-op).
    if not cfg.features.web_search:
        if ("websearch" in _pending_teardown(gen_dir)
                or _live_deploy_env(meta, "gateway-proxy",
                                    "AGENTCORE_GATEWAY_URL", context)):
            print(tr('ⓘ web_search off — 이전 apply 가 주입한 AgentCore Gateway 를 정리합니다 (수동 프로비저닝한 Gateway 면 teardown 을 건너뛰고 라이브 env 만 제거하세요)', 'ⓘ web_search off — Clean up the AgentCore Gateway injected by the previous apply (if you manually provisioned the Gateway, skip teardown and just remove the live env)'), file=sys.stderr)
            ok = websearch.teardown(
                cfg.env, repo_root,
                caller_role_arn=outs.get("gateway_proxy_role_arn", ""))
            _mark_pending(gen_dir, "websearch", not ok)
    else:
        _mark_pending(gen_dir, "websearch", False)
    if not cfg.features.pricing_lambda:
        if ("pricinglambda" in _pending_teardown(gen_dir)
                or _live_deploy_env(meta, "admin-api",
                                    "LITELLM_PRICING_LAMBDA", context)):
            print(tr('ⓘ pricing_lambda off — 이전 apply 가 만든 Lambda/role 과 admin-api invoke 정책을 정리합니다', 'ⓘ pricing_lambda off — Organize Lambda/role and admin-api invoke policies created by previous apply'), file=sys.stderr)
            ok = pricinglambda.teardown(
                cfg, admin_role_arn=outs.get("admin_api_role_arn", ""))
            _mark_pending(gen_dir, "pricinglambda", not ok)
    else:
        _mark_pending(gen_dir, "pricinglambda", False)

    # domain.route53-acm — ACM 인증서를 보장하고 cert-arn 을 --set 주입한다.
    # 미발급이면 주입 없이 진행하고 다음 apply 에 자동 부착(멱등).
    if cfg.domain.mode == "route53-acm" and cfg.domain.name:
        arn = ensure_domain_cert(cfg.domain.name, cfg.domain.zone_id,
                                 cfg.aws.region)
        if arn:
            for key in ("gateway", "adminUi", "adminApi"):
                set_args += ["--set-string",
                             f"ingress.{key}.annotations."
                             "alb\\.ingress\\.kubernetes\\.io/"
                             "certificate-arn=" + arn]
        else:
            print(tr('ⓘ ACM 인증서가 아직 ISSUED 가 아닙니다 — 이번 apply 는 cert 없이 진행하고 다음 apply 에 자동 부착합니다', 'ⓘ The ACM certificate is not ISSUED yet — this apply will proceed without the cert and will be automatically attached to the next apply.'),
                  file=sys.stderr)

    # domain.selfsigned-temp — admin-ui 만 임시 HTTPS. 인증서는 CN 으로
    # 재사용되고 SAN 은 리전 와일드카드라 ALB hostname 을 몰라도 먼저 보장할
    # 수 있다 — ALB 유무로 게이트하면 listen-ports 선언의 HTTPS 리스너가 cert
    # 부재로 안 붙어 첫 설치 ALB 가 영영 안 뜬다. cert-arn 은 values 에 못
    # 박는 런타임값이라 --set 주입.
    if cfg.domain.mode == "selfsigned-temp":
        arn = ensure_selfsigned_cert(cfg.env, cfg.aws.region)
        if arn:
            set_args += ["--set-string",
                         "ingress.adminUi.annotations."
                         "alb\\.ingress\\.kubernetes\\.io/"
                         "certificate-arn=" + arn]
        else:
            print(tr('⚠ self-signed 인증서 프로비저닝 실패 — 443 리스너 없이 진행합니다 (openssl/aws acm 권한 확인)', '⚠ Self-signed certificate provisioning failed — proceeding without 443 listener (check openssl/aws acm permissions)'), file=sys.stderr)

    # ops/NDS-01 자동화 — role+함수+invoke 정책을 보장하고(멱등) 함수 이름을
    # adminApi.env 로 주입한다. 이름은 fn_name(env) 결정값이라 ensure 실패
    # 여부와 무관하게 항상 주입한다 — 조건부 주입이면 plan(항상 주입)과
    # 불일치하고, 이전 apply 의 주입값이 실패 한 번에 '' 로 지워져 litellm
    # 소스가 꺼진다. 함수 부재 시 admin-api 는 호출 시점 에러로 graceful-off
    # (env 자체가 비면 503 not-configured — 둘 다 요청 범위 실패다).
    if cfg.features.pricing_lambda:
        fn = pricinglambda.ensure(
            cfg, repo_root, outs.get("admin_api_role_arn", ""))
        set_args += ["--set",
                     "adminApi.env.LITELLM_PRICING_LAMBDA="
                     f"{pricinglambda.fn_name(cfg.env)}"]
        if not fn:
            print(tr('⚠ pricing_lambda: ensure 실패 — 함수명만 주입합니다 (sync 버튼은 invoke 에러)', '⚠ pricing_lambda: fail to ensure — only the function name is injected (sync button causes invoke error)'), file=sys.stderr)

    # terraform 은 ESO operator 만 설치한다 — ClusterSecretStore 는 별도
    # 단계(install-eks.sh 계약). 없으면 ExternalSecret 이 SecretSyncedError 로
    # 멈춰 첫 배포가 실패한다. store 이름은 gen values 에서 읽는다.
    ensure_cluster_secret_store(meta, cfg.aws.region, context, repo_root)

    # helm upgrade 가 구 ES 를 지우는 순간 ownerRef 달린 Secret 이 GC 로 같이
    # 지워지지 않게 미리 정리 (이거 없으면 전 pod CreateContainerConfigError)
    strip_es_owned_secrets(meta, context, repo_root)
    _run(_helm_argv(meta, set_args, context=context), cwd=repo_root)
    # 매니페스트가 방금 바뀌었다 — 이후 소유 조회는 새 기록을 봐야 한다
    # (fresh install 에서 upgrade 전 miss 가 남으면 2-phase/Route53 이 스킵됨).
    _invalidate_manifest_cache(meta, context)

    # 2-phase: domain=none 이면 ALB DNS 를 nextauthUrl 로 (누적 안 되니 매번 주입)
    # 단 env values 가 실제 host 를 공급하는 채택 배포는 차트가 이미
    # https://<host> 를 파생하므로 ALB 주입을 하면 되려 콜백이 깨진다 —
    # live ingress 에 rule host 가 있거나, values 레이어가 nextauthUrl 자체를
    # 선언한 경우(--set 이 이기므로 선언 URL 을 매번 덮어쓰게 된다) 생략한다.
    # 확인 게이트는 1차 upgrade 전에만 있다 — 2차는 같은 트랜잭션의 후속 조치
    if not cfg.domain.name and not live_ingress_rule_host(meta, context) \
            and not _declared_nextauth_url(meta, repo_root):
        host = live_alb_hostname(meta, context)
        if host:
            scheme = "https" if cfg.domain.mode == "selfsigned-temp" else "http"
            print(tr('adminUi.nextauthUrl 을 live ALB 주소({0})로 반영 — 이 2차 upgrade 는 1차에서 확인된 계획의 후속입니다', 'Reflect adminUi.nextauthUrl as the live ALB address ({0}) — This second upgrade is a follow-up to the plan confirmed in the first', host), file=sys.stderr)
            _run(_helm_argv(meta, set_args, context=context,
                            extra_sets=["--set",
                                        f"adminUi.nextauthUrl={scheme}://{host}"]),
                 cwd=repo_root)
            _invalidate_manifest_cache(meta, context)
    # domain.route53-acm — ALB 가 생긴 뒤 host 3개의 A alias 를 upsert 한다
    if cfg.domain.mode == "route53-acm" and cfg.domain.name:
        ensure_domain_records(cfg, meta, context)
    return {"release": meta["release"], "namespace": meta["namespace"],
            "alb_hostname": live_alb_hostname(meta, context)}
