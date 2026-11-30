# Copyright 2026 © Amazon.com and Affiliates: This deliverable is considered Developed Content as defined in the AWS Service Terms.
"""eks 렌더러 테스트 — 오버레이가 관리 키만 담고 env values 와 레이어링."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess

import yaml
import pytest
from pathlib import Path

from .. import schema
from ..render import eks as eks_render

BASE = {
    "version": 1,
    "env": "dev",
    "aws": {"region": "ap-south-1"},
    "deploy": {"target": "eks", "size_tier": "t3"},
    "network": {"mode": "public", "allowed_cidrs": ["10.0.0.0/8"]},
    "domain": {"mode": "route53-acm", "name": "gw.example.com"},
    "features": {"notifications": {"provider": "ses", "ses_from": "ops@x.io"},
                 "web_search": True},
    "images": {"tag": "1.0.170"},
    "clients": {"models_profile": "global"},
    "oidc": {"issuer_url": "https://cognito-idp.ap-south-1.amazonaws.com/ap-x",
             "client_id": "cid",
             "authorize_url": "https://a/oauth2/authorize",
             "token_url": "https://a/oauth2/token"},
}


def _render(tmp_path, doc=BASE):
    cfg = schema.from_dict(doc)
    out = tmp_path / "gen" / cfg.env / "eks"
    res = eks_render.render(cfg, out)
    return cfg, out, res


def test_overlay_owns_managed_keys(tmp_path):
    _, out, _ = _render(tmp_path)
    v = yaml.safe_load((out / "values.yaml").read_text())
    assert v["aws"]["region"] == "ap-south-1"
    assert v["aws"]["allowedStsRegions"] == ["ap-south-1"]
    for svc in eks_render.TAGGED_SERVICES:
        assert v[svc]["image"]["tag"] == "1.0.170"
    assert v["gatewayProxy"]["env"]["WEB_SEARCH_ENABLED"] == "true"
    assert v["notificationWorker"]["email"]["provider"] == "ses"
    assert v["adminApi"]["oidc"]["issuerUrl"].startswith("https://cognito-idp")
    # audience 미설정이면 aud 검증이 꺼진다 — 명시 audience 없으면 client_id 폴백.
    assert v["adminApi"]["oidc"]["audience"] == "cid"
    assert v["adminUi"]["env"]["DEV_LOGIN_ENABLED"] == "false"
    ann = v["ingress"]["annotations"]
    assert ann["alb.ingress.kubernetes.io/inbound-cidrs"] == "10.0.0.0/8"
    assert v["ingress"]["gateway"]["host"] == "gateway.gw.example.com"


def test_per_service_tags_override_default_and_pin_migration(tmp_path):
    # US-19 멀티태그 릴리스 — tags 가 tag 기본값 위에 개별 서비스를 덮고
    # migration(TAGGED_SERVICES 밖)도 핀할 수 있어야 한다.
    doc = dict(BASE, images={"tag": "1.0.170",
                             "tags": {"gatewayProxy": "1.0.87-us19",
                                      "migration": "1.0.54-us19"}})
    _, out, _ = _render(tmp_path, doc)
    v = yaml.safe_load((out / "values.yaml").read_text())
    assert v["gatewayProxy"]["image"]["tag"] == "1.0.87-us19"
    assert v["adminApi"]["image"]["tag"] == "1.0.170"          # 기본값 유지
    assert v["migration"]["image"]["tag"] == "1.0.54-us19"


def test_tags_only_render_without_default_tag(tmp_path):
    doc = dict(BASE, images={"tags": {s: "1.0.87-us19" for s in
                                      eks_render.TAGGED_SERVICES}})
    _, out, _ = _render(tmp_path, doc)
    v = yaml.safe_load((out / "values.yaml").read_text())
    for svc in eks_render.TAGGED_SERVICES:
        assert v[svc]["image"]["tag"] == "1.0.87-us19"
    assert "tag" not in v["migration"].get("image", {})       # env overlay 에 위임


def test_overlay_does_not_leak_dynamic_values(tmp_path):
    _, out, _ = _render(tmp_path)
    text = (out / "values.yaml").read_text()
    # IRSA ARN·DB/Redis endpoint·Firehose 는 apply 의 --set 영역 — 오버레이에 없어야 함
    for forbidden in ("role-arn", "database.external", "FIREHOSE_STREAM_NAME",
                      "elasticache", "secretName"):
        assert forbidden not in text, forbidden


def test_deploy_meta_layers_env_values_first(tmp_path):
    cfg, out, _ = _render(tmp_path)
    meta = yaml.safe_load((out / "deploy.yaml").read_text())
    assert meta["release"] == "llm-gateway"
    assert meta["namespace"] == "llm-gateway"
    assert meta["env_dir"] == "deployment/terraform/environments/llm-gateway-dev"
    # env overlay(values-eks-fargate-dev[.local].yaml 이 실제 존재)가 먼저, 우리 것이 마지막
    layers = meta["values_layers"]
    assert re.search(r"values-eks-fargate-dev(\.local)?\.yaml$", layers[0])
    assert layers[-1].endswith("eks/values.yaml")


def test_domain_none_keeps_existing_hosts(tmp_path):
    doc = dict(BASE)
    doc["domain"] = {"mode": "none"}
    _, out, _ = _render(tmp_path, doc)
    v = yaml.safe_load((out / "values.yaml").read_text())
    # domain.name 없으면 host 를 건드리지 않는다 — 기존 values 승계
    assert "gateway" not in (v.get("ingress") or {})


def test_dev_login_true_pins_both_services(tmp_path):
    """features.dev_login=true (oidc 없음) — adminUi 뿐 아니라 adminApi 에도
    켜야 dev. 토큰이 검증을 통과한다(한쪽만 켜면 API 호출 401)."""
    doc = dict(BASE, features={**BASE["features"], "dev_login": True})
    doc.pop("oidc")
    _, out, _ = _render(tmp_path, doc)
    v = yaml.safe_load((out / "values.yaml").read_text())
    assert v["adminUi"]["env"]["DEV_LOGIN_ENABLED"] == "true"
    assert v["adminApi"]["env"]["DEV_LOGIN_ENABLED"] == "true"


def test_dev_login_suppressed_under_oidc(tmp_path):
    """15차 — OIDC 배선 시 admin-api 는 issuer 설정으로 dev. 토큰을 무조건
    거부한다(삼중가드). 켜두면 영영 401 인 로그인 버튼만 남으므로 양쪽 false."""
    doc = dict(BASE, features={**BASE["features"], "dev_login": True})
    _, out, _ = _render(tmp_path, doc)
    v = yaml.safe_load((out / "values.yaml").read_text())
    assert v["adminUi"]["env"]["DEV_LOGIN_ENABLED"] == "false"
    assert v["adminApi"]["env"]["DEV_LOGIN_ENABLED"] == "false"


def test_dev_login_default_off_with_oidc(tmp_path):
    """기본값 — dev_login 미선언이면 양쪽 다 명시 false. 한쪽만 켜지는 반쪽
    상태(UI만/ API만)를 막고 env overlay 의 흩어진 true 도 수렴한다."""
    _, out, _ = _render(tmp_path)
    v = yaml.safe_load((out / "values.yaml").read_text())
    assert v["adminUi"]["env"]["DEV_LOGIN_ENABLED"] == "false"
    assert v["adminApi"]["env"]["DEV_LOGIN_ENABLED"] == "false"


def test_domain_hosts_override_beats_derived(tmp_path):
    """domain.hosts 가 있으면 gateway.{name} 파생 대신 선언 호스트를 쓴다 —
    기존 배포(gateway-dev.* 규칙) 채택 시 URL 보존이 목적이다."""
    doc = dict(BASE, domain={
        "mode": "route53-acm", "name": "gw.example.com",
        "hosts": {"gateway": "gateway-dev.gw.example.com",
                  "admin_ui": "admin-dev.gw.example.com",
                  "admin_api": "admin-api-dev.gw.example.com"}})
    _, out, _ = _render(tmp_path, doc)
    v = yaml.safe_load((out / "values.yaml").read_text())
    assert v["ingress"]["gateway"]["host"] == "gateway-dev.gw.example.com"
    assert v["ingress"]["adminUi"]["host"] == "admin-dev.gw.example.com"
    assert v["ingress"]["adminApi"]["host"] == "admin-api-dev.gw.example.com"
    # NEXTAUTH_URL 도 선언 호스트로 — admin.{name} 파생이면 Cognito 콜백이 깨진다
    assert v["adminUi"]["nextauthUrl"] == "https://admin-dev.gw.example.com"


def test_managed_tfvars_carries_model_and_mantle_keys(tmp_path):
    doc = dict(BASE, infra={
        "bedrock_allowed_model_arns": [
            "arn:aws:bedrock:*::foundation-model/openai.*"],
        "mantle_regions": ["ap-northeast-1", "us-east-1"]})
    _, out, _ = _render(tmp_path, doc)
    tfvars = (out / "terraform.tfvars").read_text()
    assert "foundation-model/openai.*" in tfvars
    assert 'mantle_regions = ["ap-northeast-1", "us-east-1"]' in tfvars


def test_managed_tfvars_only_emits_enable_keys_when_on(tmp_path):
    """기능 토글은 "켜기"만 발산한다 — yaml 미선언/명시 false 이면 키 자체를
    쓰지 않아 auto-load 되는 env tfvars(사람 소유)의 true 가 유지된다.
    false 를 쓰면 기존 인프라 destroy 계획이 된다 (kiro R1)."""
    # BASE: provider=ses → ses 키만, body_logging 미선언 → 키 없음
    _, out, _ = _render(tmp_path)
    tfvars = (out / "terraform.tfvars").read_text()
    assert "enable_notification_ses = true" in tfvars
    assert "enable_body_logging" not in tfvars
    # 명시 false 도 쓰지 않는다
    doc = dict(BASE, features={**BASE["features"], "body_logging": False})
    _, out, _ = _render(tmp_path, doc)
    assert "enable_body_logging" not in (out / "terraform.tfvars").read_text()
    # 켜면 발산
    doc = dict(BASE, features={**BASE["features"], "body_logging": True})
    _, out, _ = _render(tmp_path, doc)
    assert "enable_body_logging = true" in (out / "terraform.tfvars").read_text()
    # provider != ses → ses 키 없음 (mock 은 명시/기본 구분 불가 — 켜기만 관리)
    doc = dict(BASE, features={**BASE["features"],
                               "notifications": {"provider": "mock"}})
    _, out, _ = _render(tmp_path, doc)
    assert "enable_notification_ses" not in (out / "terraform.tfvars").read_text()


def test_values_yaml_quotes_numeric_like_tags(tmp_path):
    """전부 숫자인 sha 태그는 go-yaml 이 수로 파싱한다 — 반드시 인용돼야 한다."""
    doc = dict(BASE, images={"tag": "00991142"})
    _, out, _ = _render(tmp_path, doc)
    text = (out / "values.yaml").read_text()
    assert "'00991142'" in text or '"00991142"' in text
    # 문자 포함 sha 는 평문 유지
    doc = dict(BASE, images={"tag": "761a3e4b"})
    _, out, _ = _render(tmp_path, doc)
    assert "tag: 761a3e4b" in (out / "values.yaml").read_text()

def test_oidc_admin_bootstrap_overrides_only_declared_keys(tmp_path):
    """회귀: admin_emails 만 선언해도 adminBootstrap 가 통째 교체돼 env 의
    groups(ClaudeAdmin) 가 [] 로 지워졌다 — 관리자 잠김 경로. 선언 키만 쓴다."""
    doc = dict(BASE, oidc={**BASE["oidc"], "admin_emails": ["boss@x.io"]})
    _, out, _ = _render(tmp_path, doc)
    v = yaml.safe_load((out / "values.yaml").read_text())
    ab = v["adminApi"]["adminBootstrap"]
    assert ab["emails"] == ["boss@x.io"]
    assert "groups" not in ab          # env overlay 의 groups 보존

    doc2 = dict(BASE, oidc={**BASE["oidc"], "admin_groups": ["SSIR_Admin"]})
    _, out2, _ = _render(tmp_path / "b", doc2)
    v2 = yaml.safe_load((out2 / "values.yaml").read_text())
    ab2 = v2["adminApi"]["adminBootstrap"]
    assert ab2["groups"] == ["SSIR_Admin"]
    assert "emails" not in ab2         # env overlay 의 emails 보존

    # 둘 다 선언하면 둘 다 오버라이드
    doc3 = dict(BASE, oidc={**BASE["oidc"],
                            "admin_groups": ["SSIR_Admin"],
                            "admin_emails": ["a@x.io"]})
    _, out3, _ = _render(tmp_path / "c", doc3)
    ab3 = yaml.safe_load((out3 / "values.yaml").read_text())["adminApi"]["adminBootstrap"]
    assert ab3 == {"groups": ["SSIR_Admin"], "emails": ["a@x.io"]}


def test_oidc_group_keys_render_and_default_claim_inference(tmp_path):
    """groups_claim/group_prefix/reject_unmatched_groups → adminApi.oidc.* —
    선언 없으면 provider_name 에서 claim 유추(기존 동작)."""
    doc = dict(BASE, oidc={**BASE["oidc"],
                           "groups_claim": "custom:groups",
                           "group_prefix": "SSIR_",
                           "team_group_aliases": {"SSIR_Claude_Admin": "SSIR_Claude_Users"},
                           "reject_unmatched_groups": False})
    _, out, _ = _render(tmp_path, doc)
    o = yaml.safe_load((out / "values.yaml").read_text())["adminApi"]["oidc"]
    assert o["groupsClaim"] == "custom:groups"
    assert o["groupPrefix"] == "SSIR_"
    assert o["teamGroupAliases"] == {"SSIR_Claude_Admin": "SSIR_Claude_Users"}
    assert o["rejectUnmatchedGroups"] is False

    # 미선언 — provider_name(oidc:cognito)에서 cognito:groups 유추, 나머지 키 부재
    _, out2, _ = _render(tmp_path / "d", BASE)
    o2 = yaml.safe_load((out2 / "values.yaml").read_text())["adminApi"]["oidc"]
    assert o2["groupsClaim"] == "cognito:groups"
    assert "groupPrefix" not in o2 and "rejectUnmatchedGroups" not in o2
    assert "teamGroupAliases" not in o2


def test_service_keys_disabled_by_default(tmp_path):
    """features.service_keys 기본 꺼짐 — 미선언이면 admin-api env 에 false 를
    명시해 앱 기본(true)을 덮는다. UI 버튼은 목록 응답 필드로 숨긴다."""
    _, out, _ = _render(tmp_path)
    v = yaml.safe_load((out / "values.yaml").read_text())
    assert v["adminApi"]["env"]["SERVICE_KEYS_ENABLED"] == "false"


def test_service_keys_enabled_emits_true(tmp_path):
    """opt-in — true 선언이 env overlay 의 임의 값도 이긴다(yaml 이 진실 소스)."""
    doc = dict(BASE, features={**BASE["features"], "service_keys": True})
    _, out, _ = _render(tmp_path, doc)
    v = yaml.safe_load((out / "values.yaml").read_text())
    assert v["adminApi"]["env"]["SERVICE_KEYS_ENABLED"] == "true"


def test_eks_sizing_renders_hpa_executor_and_redis_pool(tmp_path):
    """deploy.sizing 의 eks 소비 — HPA·executor env·redis.poolSize 를
    gateway.yaml 이 소유해 env overlay 의 stale 값(구 poolSize=40 사고)을
    침묵 되돌리지 않게 한다."""
    doc = dict(BASE, deploy={**BASE["deploy"], "sizing": {
        "gateway-proxy": {"min_replicas": 3, "max_replicas": 30,
                          "bedrock_thread_pool_size": 128},
        "redis": {"pool_size": 150},
    }})
    _, out, _ = _render(tmp_path, doc)
    v = yaml.safe_load((out / "values.yaml").read_text())
    asg = v["gatewayProxy"]["autoscaling"]
    assert asg["enabled"] is True
    assert asg["minReplicas"] == 3 and asg["maxReplicas"] == 30
    assert v["gatewayProxy"]["env"]["BEDROCK_THREAD_POOL_SIZE"] == "128"
    assert v["redis"]["poolSize"] == 150


def test_eks_sizing_absent_emits_nothing(tmp_path):
    """미선언이면 sizing 관련 키를 만들지 않는다 — env overlay 값이 그대로 승계."""
    _, out, _ = _render(tmp_path)
    v = yaml.safe_load((out / "values.yaml").read_text())
    assert "autoscaling" not in v.get("gatewayProxy", {})
    assert "redis" not in v
    assert "BEDROCK_THREAD_POOL_SIZE" not in v["gatewayProxy"]["env"]
    for svc in ("gatewayProxy", "adminApi", "scheduler",
                "notificationWorker", "costRecorderWorker"):
        assert "db" not in v.get(svc, {})


# deploy.sizing 서비스 → 차트 키 (차트 values.yaml 의 최상위 키와 같아야 helm 이 읽는다)
_DB_CHART_KEYS = {
    "gateway-proxy": "gatewayProxy", "admin-api": "adminApi",
    "scheduler": "scheduler", "notification-worker": "notificationWorker",
    "cost-recorder-worker": "costRecorderWorker",
}
_DB_KEYS = {"db_pool_size": "poolSize", "db_max_overflow": "maxOverflow",
            "db_pool_timeout": "poolTimeout", "db_pool_recycle": "poolRecycle"}


def _all_db_sizing() -> dict:
    """5개 서비스 × 4개 키, 서비스·키마다 다른 값 (매핑이 섞이면 잡히게)."""
    return {svc: {"db_pool_size": 1 + i, "db_max_overflow": i,
                  "db_pool_timeout": 2 + i, "db_pool_recycle": 1000 + i}
            for i, svc in enumerate(_DB_CHART_KEYS)}


def test_eks_sizing_db_pool_renders_chart_db_block(tmp_path):
    """deploy.sizing 의 db_* 키(snake)가 차트 db: 확장점(camel)으로 렌더 —
    5개 서비스 × 4개 키의 전체 {chartKey: {camel: int}} 맵을 고정한다.
    db_max_overflow 0(첫 서비스)도 0 으로 남아야 한다(falsy 로 빠지면 안 됨)."""
    sizing = _all_db_sizing()
    doc = dict(BASE, deploy={**BASE["deploy"], "sizing": sizing})
    _, out, _ = _render(tmp_path, doc)
    v = yaml.safe_load((out / "values.yaml").read_text())
    got = {hk: v[hk]["db"] for hk in _DB_CHART_KEYS.values() if "db" in v.get(hk, {})}
    want = {_DB_CHART_KEYS[svc]: {_DB_KEYS[k]: val for k, val in kv.items()}
            for svc, kv in sizing.items()}
    assert got == want
    assert v["gatewayProxy"]["db"]["maxOverflow"] == 0
    for hk in want:
        assert all(type(x) is int for x in v[hk]["db"].values()), hk


def test_eks_sizing_db_pool_partial_keys_and_services(tmp_path):
    """미선언 서비스는 db 블록 자체가 없고, 미선언 키는 만들지 않는다 —
    공통 ConfigMap 값을 승계한다."""
    doc = dict(BASE, deploy={**BASE["deploy"], "sizing": {
        "scheduler": {"db_pool_size": 2, "db_max_overflow": 3},
    }})
    _, out, _ = _render(tmp_path, doc)
    v = yaml.safe_load((out / "values.yaml").read_text())
    assert v["scheduler"]["db"] == {"poolSize": 2, "maxOverflow": 3}
    for hk in ("gatewayProxy", "adminApi", "notificationWorker", "costRecorderWorker"):
        assert "db" not in v.get(hk, {}), hk


def test_eks_db_chart_keys_exist_in_chart_values():
    """렌더가 쓰는 차트 키가 실제 차트 values.yaml 의 <svc>.db 와 일치 —
    오타(adminAPI 등)는 helm 이 조용히 무시한다."""
    chart = yaml.safe_load((eks_render.REPO_ROOT / eks_render.CHART_DIR
                            / "values.yaml").read_text())
    for hk in _DB_CHART_KEYS.values():
        assert chart[hk]["db"] == {}, hk


def _budget_notes(res) -> list[str]:
    return [n for n in res["notes"] if "DB 커넥션 worst-case" in n]


def test_eks_db_budget_note_when_over(tmp_path):
    """P1-1: 병합 values 기준 worst-case 가 기준(518)을 넘으면 render 노트."""
    doc = dict(BASE, deploy={**BASE["deploy"], "sizing": {
        "gateway-proxy": {"max_replicas": 10, "db_pool_size": 50,
                          "db_max_overflow": 50},
    }})
    _, _, res = _render(tmp_path, doc)
    notes = _budget_notes(res)
    assert len(notes) == 1
    # gateway 10 pod + surge 3 = 13 × WORKERS 2 × (50+50) = 2600
    assert "gateway-proxy 13pod×2×(50+50)=2600" in notes[0]


def test_eks_db_budget_no_note_for_dev_sizing(tmp_path):
    """dev 사이징(5+5, 2+3, capacity_tier 500)은 기준 안 — 노트 없음."""
    doc = dict(BASE, deploy={**BASE["deploy"], "capacity_tier": "500", "sizing": {
        "gateway-proxy": {"db_pool_size": 5, "db_max_overflow": 5},
        "admin-api": {"db_pool_size": 5, "db_max_overflow": 5},
        "cost-recorder-worker": {"db_pool_size": 5, "db_max_overflow": 5},
        "notification-worker": {"db_pool_size": 2, "db_max_overflow": 3},
        "scheduler": {"db_pool_size": 2, "db_max_overflow": 3},
    }})
    _, _, res = _render(tmp_path, doc)
    assert _budget_notes(res) == []


def test_eks_db_budget_math():
    """산식 고정: (HPA max|replicaCount + surge) × procs × (pool+overflow),
    gateway hot pool, 워커 overflow 폴백(DB_POOL_OVERFLOW → 코드 기본 5/3, 공통 아님)."""
    from ..tiers import eks_db_budget
    cfg = schema.from_dict(BASE)
    vals = {
        "database": {"external": {"poolSize": 10, "maxOverflow": 20}},
        "gatewayProxy": {"env": {"WORKERS": "2", "HOT_DB_POOL_SIZE": "1"},
                         "autoscaling": {"enabled": True, "maxReplicas": 8},
                         "db": {"poolSize": 5, "maxOverflow": 0}},
        "adminApi": {"replicaCount": 3, "autoscaling": {"enabled": False}},
        "scheduler": {"replicaCount": 5},
        "notificationWorker": {"replicaCount": 1, "env": {"DB_POOL_OVERFLOW": "3"}},
        "costRecorderWorker": {"replicaCount": 2, "db": {"maxOverflow": 1}},
    }
    b = eks_db_budget(cfg, vals)
    # override 없는 워커는 공통 maxOverflow(20) 가 아니라 코드 기본
    bare = eks_db_budget(cfg, {**vals, "notificationWorker": {"replicaCount": 1},
                               "costRecorderWorker": {"replicaCount": 1}})["services"]
    assert bare["notification-worker"]["overflow"] == 3
    assert bare["cost-recorder-worker"]["overflow"] == 5
    s = b["services"]
    assert s["gateway-proxy"] == {"pods": 10, "procs": 2, "pool": 5, "overflow": 0,
                                  "conns": 100}
    assert s["admin-api"] == {"pods": 4, "procs": 1, "pool": 10, "overflow": 20,
                              "conns": 120}
    assert s["scheduler"]["pods"] == 1 and s["scheduler"]["conns"] == 30
    assert s["notification-worker"]["conns"] == 2 * (10 + 3)
    assert s["cost-recorder-worker"]["conns"] == 3 * (10 + 1)
    assert b["hot"] == 10 * 2 * (1 + 2)
    assert b["total"] == 100 + 120 + 30 + 26 + 33 + 60 + 1


def test_eks_capacity_tier_expands_preset(tmp_path):
    """capacity_tier 한 줄이 프리셋을 전개한다 — sizing 명시 없이도 HPA+pool."""
    doc = dict(BASE, deploy={**BASE["deploy"], "capacity_tier": "6000"})
    _, out, _ = _render(tmp_path, doc)
    v = yaml.safe_load((out / "values.yaml").read_text())
    asg = v["gatewayProxy"]["autoscaling"]
    assert asg["minReplicas"] == 4 and asg["maxReplicas"] == 8
    assert v["redis"]["poolSize"] == 150


def test_eks_capacity_tier_sizing_overrides_single_key(tmp_path):
    """프리셋이 바닥이고 sizing 의 명시 키만 오버라이드한다."""
    doc = dict(BASE, deploy={**BASE["deploy"],
                             "capacity_tier": "3000",
                             "sizing": {"redis": {"pool_size": 200}}})
    _, out, _ = _render(tmp_path, doc)
    v = yaml.safe_load((out / "values.yaml").read_text())
    asg = v["gatewayProxy"]["autoscaling"]
    assert asg["minReplicas"] == 3 and asg["maxReplicas"] == 6
    assert v["redis"]["poolSize"] == 200


def _fake_chart_env(tmp_path, env_yaml: str):
    """env_values_file 은 repo_root 기준으로 찾는다 — 가짜 루트에 env 파일."""
    chart = tmp_path / "deployment" / "charts" / "llm-gateway"
    chart.mkdir(parents=True)
    (chart / "values-eks-fargate-dev.yaml").write_text(env_yaml)


def test_executor_inflight_target_derived_from_sizing_pool(tmp_path):
    """sizing 이 bedrock_thread_pool_size 를 바꾸면 HPA executor 타깃도
    풀의 ~70% 로 파생해 gen 오버레이에 실린다 — env 에 선언된 낡은 타깃
    (128 풀용 90)이 pool 256 에 남으면 스케일 기준점이 어긋난다.
    파생은 '선언된 타깃을 정정'하는 역할이라 env 선언이 전제다."""
    _fake_chart_env(tmp_path, (
        "gatewayProxy:\n  autoscaling:\n    enabled: true\n"
        "    minReplicas: 1\n    maxReplicas: 3\n"
        "    executorInflightTarget: 90\n"))
    doc = dict(BASE, deploy={**BASE["deploy"], "sizing": {
        "gateway-proxy": {"bedrock_thread_pool_size": 200}}})
    cfg = schema.from_dict(doc)
    out = tmp_path / "gen" / cfg.env / "eks"
    eks_render.render(cfg, out, repo_root=tmp_path)
    v = yaml.safe_load((out / "values.yaml").read_text())
    assert v["gatewayProxy"]["autoscaling"]["executorInflightTarget"] == 140


def test_executor_inflight_target_env_mismatch_overrides_and_warns(tmp_path, capsys):
    """sizing 으로 풀을 바꿨는데 env 타깃이 파생값과 다르면 gen(마지막
    레이어)이 파생값을 방출해 이기고 경고를 낸다 — "env 명시가 있으면
    파생 불발"이었던 구 의미론은 env 파일 전부에 키가 박혀 파생이 dead
    code 였다."""
    _fake_chart_env(tmp_path, (
        "gatewayProxy:\n  autoscaling:\n    enabled: true\n"
        "    minReplicas: 1\n    maxReplicas: 3\n"
        "    executorInflightTarget: 90\n"))
    doc = dict(BASE, deploy={**BASE["deploy"], "sizing": {
        "gateway-proxy": {"bedrock_thread_pool_size": 200}}})
    cfg = schema.from_dict(doc)
    out = tmp_path / "gen" / cfg.env / "eks"
    eks_render.render(cfg, out, repo_root=tmp_path)
    v = yaml.safe_load((out / "values.yaml").read_text())
    assert v["gatewayProxy"]["autoscaling"]["executorInflightTarget"] == 140
    assert "executorInflightTarget" in capsys.readouterr().err


def test_executor_inflight_target_env_matching_no_warning(tmp_path, capsys):
    """env 타깃이 파생값과 같으면 경고 없이 방출한다."""
    _fake_chart_env(tmp_path, (
        "gatewayProxy:\n  autoscaling:\n    enabled: true\n"
        "    minReplicas: 1\n    maxReplicas: 3\n"
        "    executorInflightTarget: 140\n"))
    doc = dict(BASE, deploy={**BASE["deploy"], "sizing": {
        "gateway-proxy": {"bedrock_thread_pool_size": 200}}})
    cfg = schema.from_dict(doc)
    out = tmp_path / "gen" / cfg.env / "eks"
    eks_render.render(cfg, out, repo_root=tmp_path)
    v = yaml.safe_load((out / "values.yaml").read_text())
    assert v["gatewayProxy"]["autoscaling"]["executorInflightTarget"] == 140
    assert capsys.readouterr().err == ""


def test_executor_inflight_target_not_derived_without_declaration(tmp_path, capsys):
    """executor-inflight HPA 는 옵트인 — 아무 데도 타깃 선언이 없으면
    sizing 풀만으로 파생값을 방출하지 않는다(5차 리뷰 m3). 차트 기본은
    키가 주석 처리된 리소스 HPA 라, 방출이 곧 기능 활성화가 돼버린다.
    파생은 '선언된 값을 고치는' 역할에 한정 — overlay 부재 케이스."""
    # _fake_chart_env 를 부르지 않는다 — overlay 부재 + 미선언.
    doc = dict(BASE, deploy={**BASE["deploy"], "sizing": {
        "gateway-proxy": {"bedrock_thread_pool_size": 200}}})
    cfg = schema.from_dict(doc)
    out = tmp_path / "gen" / cfg.env / "eks"
    eks_render.render(cfg, out, repo_root=tmp_path)
    v = yaml.safe_load((out / "values.yaml").read_text())
    assert "executorInflightTarget" not in (
        v["gatewayProxy"].get("autoscaling") or {})
    assert "executorInflightTarget" in capsys.readouterr().err


def test_alerting_tfvars_and_values(tmp_path):
    doc = dict(BASE, features={**BASE["features"], "alerting": {
        "enabled": True, "emails": ["ops@x.io"], "log_shipping": True}})
    _, out, _ = _render(tmp_path, doc)
    tfvars = (out / "terraform.tfvars").read_text()
    assert "enable_alerting = true" in tfvars
    assert 'alert_emails = ["ops@x.io"]' in tfvars
    v = yaml.safe_load((out / "values.yaml").read_text())
    fl = v["observability"]["fargateLogging"]
    assert fl["enabled"] is True
    assert fl["region"] == "ap-south-1"
    assert fl["logGroupName"] == "/aws/eks/llm-gateway-dev/fargate-logs"


def test_alerting_off_emits_nothing(tmp_path):
    _, out, _ = _render(tmp_path)
    tfvars = (out / "terraform.tfvars").read_text()
    assert "enable_alerting" not in tfvars
    assert "alert_emails" not in tfvars
    v = yaml.safe_load((out / "values.yaml").read_text())
    assert (v.get("observability") or {}).get("fargateLogging") is None


def test_alerting_env_values_loggroupname_wins(tmp_path, monkeypatch):
    """env values 가 logGroupName 을 선언하면 gen 추론값을 내리지 않는다 —
    gen 레이어가 마지막이라 그대로 두면 env override 가 무력화된다."""
    env_vals = tmp_path / "env-values.yaml"
    env_vals.write_text(
        "observability:\n  fargateLogging:\n"
        "    logGroupName: /aws/eks/custom-cluster/fargate-logs\n")
    monkeypatch.setattr(eks_render, "env_values_file",
                        lambda cfg, root: env_vals)
    doc = dict(BASE, features={**BASE["features"],
                               "alerting": {"log_shipping": True}})
    cfg = schema.from_dict(doc)
    out = tmp_path / "gen" / "dev" / "eks"
    eks_render.render(cfg, out, repo_root=tmp_path)
    v = yaml.safe_load((out / "values.yaml").read_text())
    assert "logGroupName" not in v["observability"]["fargateLogging"]


def test_admin_internal_annotations_survive_domain(tmp_path):
    """16차 — admin_internal 의 scheme=internal 어노테이션이 domain.name 의
    host 병합에 지워지면 admin ALB 가 internet-facing 으로 되돌아간다."""
    doc = dict(BASE, network={**BASE["network"], "admin_internal": True})
    _, out, _ = _render(tmp_path, doc)
    v = yaml.safe_load((out / "values.yaml").read_text())
    for key in ("adminUi", "adminApi"):
        ing = v["ingress"][key]
        assert ing["annotations"][
            "alb.ingress.kubernetes.io/scheme"] == "internal"
        assert ing["host"], "domain host 병합은 유지돼야 한다"
    assert v["ingress"]["adminUi"]["host"] == "admin.gw.example.com"


def _env_dir(repo_root: Path, env: str = "dev") -> Path:
    d = (repo_root / "deployment" / "terraform" / "environments"
         / f"llm-gateway-{env}")
    d.mkdir(parents=True, exist_ok=True)
    return d


def test_cognito_groups_merge_with_env_tfvars(tmp_path):
    """16차 — env tfvars 선언 그룹과 합집합. 미병합이면 managed plan 이
    기존 그룹의 delete 를 잡아 범위 가드가 매 apply 를 중단한다."""
    env_dir = _env_dir(tmp_path)
    (env_dir / "terraform.tfvars").write_text(
        'cognito_groups = ["Claude_Devops"]\n')
    doc = dict(BASE, infra={"cognito_groups": ["Claude_ML"]})
    cfg = schema.from_dict(doc)
    out = tmp_path / "gen" / "dev" / "eks"
    eks_render.render(cfg, out, repo_root=tmp_path)
    tfvars = (out / "terraform.tfvars").read_text()
    for g in ("Claude_Devops", "Claude_ML", "ClaudeAdmin"):
        assert f'"{g}"' in tfvars


def test_subnet_count_follows_env_azs(tmp_path):
    """16차 — infra.vpc_cidr 만 선언하고 azs 는 env 가 가진 경우 서브넷
    리스트 길이는 env azs 개수를 따라야 한다(terraform last-wins)."""
    env_dir = _env_dir(tmp_path)
    (env_dir / "terraform.tfvars").write_text(
        'azs = ["ap-south-1a", "ap-south-1b", "ap-south-1c"]\n')
    doc = dict(BASE, infra={"vpc_cidr": "10.50.0.0/16"})
    cfg = schema.from_dict(doc)
    out = tmp_path / "gen" / "dev" / "eks"
    eks_render.render(cfg, out, repo_root=tmp_path)
    tfvars = (out / "terraform.tfvars").read_text()
    m = re.search(r'private_subnet_cidrs = (\[[^\]]+\])', tfvars)
    assert m and len(yaml.safe_load(m.group(1))) == 3


def test_env_tfvars_texts_includes_json_channels(tmp_path):
    """23차 — terraform.tfvars.json / *.auto.tfvars.json 도 자동로드 채널.
    거기에만 선언된 값이 스캔에서 빠지면 gen 오버레이가 병합 없이 통째
    교체해 cognito 그룹/콜백·AZ·vpc_cidr 이 지워진다."""
    from deploy.render.eks import _tfvars_list, _env_vpc_cidr
    (tmp_path / "terraform.tfvars").write_text('cognito_groups = ["A"]\n')
    (tmp_path / "terraform.tfvars.json").write_text(
        '{"cognito_callback_urls": ["https://cb"], "vpc_cidr": "10.9.0.0/16"}')
    (tmp_path / "z.auto.tfvars.json").write_text(
        '{"cognito_groups": ["B", "C"]}')
    # 뒤 파일이 이긴다 — z.auto.tfvars.json 의 그룹 목록
    assert _tfvars_list(tmp_path, "cognito_groups") == ["B", "C"]
    assert _tfvars_list(tmp_path, "cognito_callback_urls") == ["https://cb"]
    assert _env_vpc_cidr(tmp_path) == "10.9.0.0/16"


def test_admin_brand_name_default(tmp_path):
    """branding 미선언이어도 기본 브랜드명을 명시해 env overlay 의 이전 값을 덮는다."""
    _, out, _ = _render(tmp_path)
    v = yaml.safe_load((out / "values.yaml").read_text())
    assert v["adminUi"]["env"]["ADMIN_BRAND_NAME"] == schema.DEFAULT_BRAND_NAME


def test_admin_brand_name_from_branding(tmp_path):
    doc = dict(BASE, branding={"name": "농심 AI Gateway"})
    _, out, _ = _render(tmp_path, doc)
    v = yaml.safe_load((out / "values.yaml").read_text())
    assert v["adminUi"]["env"]["ADMIN_BRAND_NAME"] == "농심 AI Gateway"


def test_cognito_managed_login_overlay_only_when_on():
    """켜기만 발산 — 끄기(브랜딩 스타일 삭제)는 파괴 변경이라 env 수동 절차."""
    off = eks_render.render_tfvars(schema.from_dict(BASE))
    assert "cognito_managed_login" not in off
    on = eks_render.render_tfvars(schema.from_dict(dict(BASE, branding={"managed_login": True})))
    assert "cognito_managed_login = true" in on


def test_eks_observability_alerting_default_off_writes_env_false(tmp_path):
    """observability.alerting 미선언 → observability.env 에 ALERTING_ENABLED=false.
    차트 values 에는 아무것도 추가하지 않는다(Alertmanager 는 observability install 소관)."""
    _, out, _ = _render(tmp_path, BASE)
    env = (out / "observability.env").read_text()
    assert "ALERTING_ENABLED=false" in env.splitlines()
    assert "ALERT_SLACK_SECRET_NAME" not in env
    v = yaml.safe_load((out / "values.yaml").read_text())
    assert "alertmanager" not in json.dumps(v).lower()


def test_eks_observability_alerting_enabled_with_secret_name(tmp_path):
    doc = dict(BASE, observability={"alerting": {"enabled": True,
                                                 "slack_secret_name": "am-slack-dev"}})
    _, out, res = _render(tmp_path, doc)
    notes = res["notes"]
    lines = (out / "observability.env").read_text().splitlines()
    assert "ALERTING_ENABLED=true" in lines
    assert "ALERT_SLACK_SECRET_NAME=am-slack-dev" in lines
    assert any("observability.alerting 켜짐" in n for n in notes)


def test_business_alerts_render_to_helm_values(tmp_path):
    doc = dict(BASE, features=dict(BASE["features"], business_alerts={
        "enabled": True, "reconciliation_mismatch": True, "slack": True}))
    doc = {**BASE, "features": {**BASE["features"], "business_alerts": {
        "enabled": True, "reconciliation_mismatch": True, "slack": True}}}
    _, out, _ = _render(tmp_path, doc)
    v = yaml.safe_load((out / "values.yaml").read_text())
    ba = v["notificationWorker"]["businessAlerts"]
    assert ba["enabled"] is True
    assert ba["checks"] == {"reconciliationMismatch": True}
    assert ba["slack"] == {"webhookSecretName": "alertmanager-slack-dev",
                           "webhookSecretKey": "api_url"}


def test_business_alerts_absent_by_default(tmp_path):
    _, out, _ = _render(tmp_path)
    v = yaml.safe_load((out / "values.yaml").read_text())
    assert "businessAlerts" not in v.get("notificationWorker", {})


# ── cognito_saml (ADFS 연동) ──────────────────────────────────────────────
SAML_SPEC = {
    "ssir-adfs": {
        "metadata_url": "https://adfs.example.com/federationmetadata/2007-06/federationmetadata.xml",
        "attribute_mapping": {
            "email": "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/emailaddress",
            "custom:groups": "http://schemas.microsoft.com/ws/2008/06/identity/claims/groups",
        },
    },
}


def test_saml_providers_emitted_with_quoted_keys(tmp_path):
    """custom:groups 같은 콜론 포함 키는 반드시 따옴표 — bare 면 tfvars 파싱이 깨진다."""
    doc = dict(BASE, infra={"cognito_saml": SAML_SPEC},
               oidc={**BASE["oidc"], "groups_claim": "custom:groups"})
    cfg = schema.from_dict(doc)
    out = tmp_path / "gen" / "dev" / "eks"
    eks_render.render(cfg, out, repo_root=tmp_path)
    tfvars = (out / "terraform.tfvars").read_text()
    assert "cognito_saml_providers" in tfvars
    assert '"custom:groups"' in tfvars
    assert '"ssir-adfs"' in tfvars
    assert "federationmetadata.xml" in tfvars


def test_saml_not_emitted_when_undeclared(tmp_path):
    """미선언 시 키 자체를 쓰지 않는다 — env tfvars 값 보존(켜기만 소유 계약)."""
    _, out, _ = _render(tmp_path)
    tfvars = (out / "terraform.tfvars").read_text()
    assert "cognito_saml_providers" not in tfvars


def test_saml_env_tfvars_conflict_warns(tmp_path, capsys):
    env_dir = _env_dir(tmp_path)
    (env_dir / "terraform.tfvars").write_text('cognito_saml_providers = {}\n')
    doc = dict(BASE, infra={"cognito_saml": SAML_SPEC},
               oidc={**BASE["oidc"], "groups_claim": "custom:groups"})
    cfg = schema.from_dict(doc)
    out = tmp_path / "gen" / "dev" / "eks"
    eks_render.render(cfg, out, repo_root=tmp_path)
    assert "덮어씁니다" in capsys.readouterr().err


def test_saml_groups_claim_coherence_warning():
    """attribute-mode 필수 연계 — saml 선언 + groups_claim != custom:groups 는 경고."""
    doc = dict(BASE, infra={"cognito_saml": SAML_SPEC})
    cfg = schema.from_dict(doc)  # groups_claim 미설정 → cognito:groups 추론
    assert any("custom:groups" in w for w in cfg.warnings())
    doc2 = dict(BASE, infra={"cognito_saml": SAML_SPEC},
                oidc={**BASE["oidc"], "groups_claim": "custom:groups"})
    cfg2 = schema.from_dict(doc2)
    assert not any("cognito_saml" in w for w in cfg2.warnings())


# ── AICM stage-3 admin-api env derivation ────────────────────────────────
def _stage3_doc(env="stage", network=None):
    # BASE 의 장난감 issuer(ap-x)는 strict Cognito issuer 검증을 통과하지 못한다.
    # stage-3 fixture 는 endpoint region 과 pool-id prefix 가 일치하는 실제 형태를 쓴다.
    pool = "ap-south-1_StagePool1"
    doc = dict(BASE, env=env,
               network=network or {"mode": "public", "admin_internal": True},
               oidc={**BASE["oidc"],
                     "issuer_url": f"https://cognito-idp.ap-south-1.amazonaws.com/{pool}"},
               infra={"cognito_saml": SAML_SPEC},
               features={**BASE["features"], "aicm_adfs_provider": "ssir-adfs"})
    return doc


def test_aicm_stage3_renders_admin_api_env_provider(tmp_path):
    _, out, _ = _render(tmp_path, _stage3_doc())
    v = yaml.safe_load((out / "values.yaml").read_text())
    env = v["adminApi"]["env"]
    assert env["AICM_API_ENABLED"] == "true"
    assert env["COGNITO_FEDERATED_PROVIDER_NAME"] == "ssir-adfs"
    # Cognito sync 는 같은 pool 을 써야 한다 — 하위 env overlay 의 stale pool 이
    # 남지 않도록 schema 검증을 통과한 issuer 의 pool/region 을 gen 레이어가 핀다.
    assert env["COGNITO_USER_POOL_ID"] == "ap-south-1_StagePool1"
    assert env["COGNITO_REGION"] == "ap-south-1"
    assert v["adminApi"]["oidc"]["audience"] == "cid"


@pytest.mark.parametrize("network", [
    {"mode": "public", "admin_internal": True},
    {"mode": "private"},
], ids=["admin_internal", "private"])
def test_aicm_stage3_pins_admin_ingress_internal_at_per_ingress_precedence(tmp_path, network):
    _, out, _ = _render(tmp_path, _stage3_doc(network=network))
    v = yaml.safe_load((out / "values.yaml").read_text())
    for key in ("adminUi", "adminApi"):
        assert v["ingress"][key]["annotations"][
            "alb.ingress.kubernetes.io/scheme"] == "internal"
    # gateway 데이터플레인은 admin_internal 조합에서 public 으로 남는다 — gen 레이어가
    # gateway 전용 scheme 을 만들지 않고, private 에서만 기존 공통 internal 동작을 쓴다.
    if network["mode"] == "private":
        assert v["ingress"]["annotations"]["alb.ingress.kubernetes.io/scheme"] == "internal"
    else:
        assert "alb.ingress.kubernetes.io/scheme" not in v["ingress"]["annotations"]
        assert "alb.ingress.kubernetes.io/scheme" not in (
            v["ingress"].get("gateway", {}).get("annotations", {}))


def _helm_binary():
    exe = shutil.which("helm")
    if exe is None:
        if os.environ.get("CI"):
            raise AssertionError("CI 인데 helm 이 없다 — ingress precedence 회귀가 미검증으로 지나간다.")
        pytest.skip("helm 바이너리가 없다")
    return exe


def _helm_docs(*files):
    chart = eks_render.REPO_ROOT / eks_render.CHART_DIR
    cmd = [_helm_binary(), "template", "aicm-stage3-test", str(chart)]
    for f in files:
        cmd += ["-f", str(f)]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    assert proc.returncode == 0, f"helm template 실패:\n{proc.stderr[-2000:]}"
    docs = [d for d in yaml.safe_load_all(proc.stdout) if d]
    assert len(docs) > 5
    return docs


def _ingress_by_suffix(docs, suffix):
    matches = [d for d in docs if d.get("kind") == "Ingress"
               and d.get("metadata", {}).get("name", "").endswith(suffix)]
    assert len(matches) == 1, f"{suffix} Ingress 가 {len(matches)}개"
    return matches[0]


def _deployment_env_by_suffix(docs, suffix):
    matches = [d for d in docs if d.get("kind") == "Deployment"
               and d.get("metadata", {}).get("name", "").endswith(suffix)]
    assert len(matches) == 1, f"{suffix} Deployment 가 {len(matches)}개"
    env = matches[0]["spec"]["template"]["spec"]["containers"][0].get("env", [])
    return {e["name"]: e.get("value") for e in env if "name" in e}


@pytest.mark.parametrize("network", [
    {"mode": "public", "admin_internal": True},
    {"mode": "private"},
], ids=["admin_internal", "private"])
def test_helm_template_stale_per_ingress_internet_facing_does_not_reopen_admin(tmp_path, network):
    """실제 차트 merge 순서 회귀 — 하위 레이어의 stale per-ingress scheme 은
    공통 annotation 을 이기지만, stage-3 gen 레이어의 per-ingress internal 핀을
    이기지 못해야 한다. prod values 는 실제 운영 하위 레이어로 사용한다."""
    _, out, _ = _render(tmp_path / "genout", _stage3_doc(network=network))
    generated = out / "values.yaml"
    prod = eks_render.REPO_ROOT / eks_render.CHART_DIR / "values-eks-fargate-prod.yaml"
    stale = tmp_path / "stale-per-ingress.yaml"
    stale.write_text(yaml.safe_dump({"ingress": {
        "adminUi": {"annotations": {"alb.ingress.kubernetes.io/scheme": "internet-facing"}},
        "adminApi": {"annotations": {"alb.ingress.kubernetes.io/scheme": "internet-facing"}},
    }}))
    docs = _helm_docs(prod, stale, generated)
    for suffix in ("admin-ui", "admin-api"):
        ing = _ingress_by_suffix(docs, suffix)
        assert ing["metadata"]["annotations"][
            "alb.ingress.kubernetes.io/scheme"] == "internal"
    gateway = _ingress_by_suffix(docs, "gateway")
    gateway_scheme = gateway["metadata"]["annotations"].get("alb.ingress.kubernetes.io/scheme")
    if network["mode"] == "private":
        assert gateway_scheme == "internal"
    else:
        # admin_internal 경로는 gateway 데이터플레인을 건드리지 않는다 — prod 하위
        # 레이어의 기존 인터넷 노출 의도를 그대로 유지한다.
        assert gateway_scheme != "internal"

    # 같은 실제 렌더가 runtime activation 이 요구하는 값까지 내려오는지 확인한다 —
    # schema 성공 문서가 flag-only/stale-pool override 가 아니라 working gate 를 만든다.
    env = _deployment_env_by_suffix(docs, "admin-api")
    assert env["APP_ENV"] == "stage"
    assert env["AICM_API_ENABLED"] == "true"
    assert env["COGNITO_FEDERATED_PROVIDER_NAME"] == "ssir-adfs"
    assert env["COGNITO_USER_POOL_ID"] == "ap-south-1_StagePool1"
    assert env["COGNITO_REGION"] == "ap-south-1"
    assert env["OIDC_AUDIENCE"] == "cid"
    assert env["OIDC_GROUPS_CLAIM"] == "cognito:groups"


def test_aicm_disabled_render_explicitly_clears_stale_layer_values(tmp_path):
    # generated values 는 마지막 helm 레이어다 — off 일 때도 false/빈 문자열을
    # 명시해야 env overlay 의 stale true/provider 가 병합 결과에 살아남지 않는다.
    _, out, _ = _render(tmp_path)
    v = yaml.safe_load((out / "values.yaml").read_text())
    env = v["adminApi"]["env"]
    assert env["AICM_API_ENABLED"] == "false"
    assert env["COGNITO_FEDERATED_PROVIDER_NAME"] == ""
    assert env["SERVICE_KEYS_ENABLED"] == "false"
