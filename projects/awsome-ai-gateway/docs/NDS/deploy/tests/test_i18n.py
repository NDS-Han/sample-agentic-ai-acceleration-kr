# Copyright 2026 © Amazon.com and Affiliates: This deliverable is considered Developed Content as defined in the AWS Service Terms.
"""`deploy --en` / DEPLOY_LANG=en 출력 계약 회귀 테스트."""
from __future__ import annotations

import ast
import copy
import dataclasses
import os
import re
import string
import subprocess
import sys
from collections import Counter
from pathlib import Path

import pytest
import yaml

from deploy import schema
from deploy.render import compose, ecs, eks

NDS_ROOT = Path(__file__).resolve().parents[2]
HANGUL = re.compile(r"[\u1100-\u11ff\u3130-\u318f\uac00-\ud7a3]")
SUBCOMMANDS = (
    "init", "configure", "validate", "render", "apply", "bootstrap",
    "doctor", "client-values", "teardown", "upgrade",
)


def _run_deploy(*argv: str, env_extra: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env.pop("DEPLOY_LANG", None)
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        [sys.executable, "-m", "deploy", *argv],
        cwd=NDS_ROOT, env=env, capture_output=True, text=True, timeout=30)


@pytest.mark.parametrize("sub", SUBCOMMANDS)
@pytest.mark.parametrize("flag_position", ("before", "after"))
def test_en_help_has_no_hangul(sub: str, flag_position: str):
    argv = ("--en", sub, "--help") if flag_position == "before" else (sub, "--en", "--help")
    r = _run_deploy(*argv)
    assert r.returncode == 0, r.stderr
    assert not HANGUL.search(r.stdout + r.stderr)


@pytest.mark.parametrize("sub", SUBCOMMANDS)
def test_deploy_lang_env_help_has_no_hangul(sub: str):
    r = _run_deploy(sub, "--help", env_extra={"DEPLOY_LANG": "en"})
    assert r.returncode == 0, r.stderr
    assert not HANGUL.search(r.stdout + r.stderr)


def test_korean_mode_help_still_korean():
    r = _run_deploy("--help")
    assert r.returncode == 0, r.stderr
    assert HANGUL.search(r.stdout)


def _write_minimal_config(path: Path) -> None:
    path.write_text(
        "version: 1\n"
        "env: acme-i18n\n"
        "deploy:\n"
        "  target: compose\n"
        "  size_tier: t0\n",
        encoding="utf-8")


def test_en_validate_output_has_no_hangul(tmp_path):
    cfg = tmp_path / "gateway.yaml"
    _write_minimal_config(cfg)
    r = _run_deploy("--en", "validate", "--config", str(cfg))
    assert r.returncode == 0, r.stderr
    assert not HANGUL.search(r.stdout + r.stderr)


def test_en_validate_error_output_has_no_hangul(tmp_path):
    cfg = tmp_path / "gateway.yaml"
    cfg.write_text("version: 1\nenv: BAD_ENV\ndeploy:\n  target: compose\n  size_tier: t0\n",
                   encoding="utf-8")
    r = _run_deploy("--en", "validate", "--config", str(cfg))
    assert r.returncode == 1
    assert not HANGUL.search(r.stdout + r.stderr)


def test_compose_rendered_files_identical_in_english(tmp_path, monkeypatch):
    from deploy import i18n

    doc = {"version": 1, "env": "acme-i18n",
           "deploy": {"target": "compose", "size_tier": "t0"}}
    cfg = schema.from_dict(doc)

    def snapshot(root: Path) -> dict[str, bytes]:
        return {str(p.relative_to(root)): p.read_bytes()
                for p in sorted(root.rglob("*")) if p.is_file()}

    monkeypatch.setattr(i18n, "_LANG", "ko", raising=False)
    compose.render(cfg, tmp_path)
    before = snapshot(tmp_path)
    monkeypatch.setattr(i18n, "_LANG", "en", raising=False)
    compose.render(cfg, tmp_path)
    after = snapshot(tmp_path)
    assert after == before


def test_doctor_missing_artifacts_are_english(monkeypatch):
    from deploy import doctor, i18n

    monkeypatch.setattr(i18n, "_LANG", "en", raising=False)
    cfg = schema.from_dict({"version": 1, "env": "acme-i18n",
                            "deploy": {"target": "compose", "size_tier": "t0"}})
    rep = doctor.check_compose(cfg, Path("/definitely/missing"))
    text = doctor.format_report(cfg, rep)
    assert not HANGUL.search(text)



_GENERATED_ENV_KEYS = (
    "POSTGRES_PASSWORD", "NEXTAUTH_SECRET", "INTERNAL_API_TOKEN",
    "VIRTUAL_KEY_ENCRYPTION_KEY", "GF_SECURITY_ADMIN_PASSWORD",
)


def _deep_update(doc: dict, patch: dict) -> dict:
    out = copy.deepcopy(doc)
    for key, value in patch.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_update(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


def _snapshot_tree(root: Path) -> dict[str, bytes]:
    snap: dict[str, bytes] = {}
    generated_re = re.compile(
        rb"(?m)^(" + b"|".join(k.encode() for k in _GENERATED_ENV_KEYS) + rb")=.*$")
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        data = path.read_bytes()
        # out_dir 경로와 무작위 생성 시크릿만 마스킹한다 — 나머지 모든 바이트는
        # 언어와 무관하게 동일해야 한다.
        data = data.replace(str(root).encode(), b"<OUT_DIR>")
        if path.name == ".env":
            data = generated_re.sub(rb"\1=<generated>", data)
        snap[str(path.relative_to(root))] = data
    return snap


def _assert_language_invariant_render(cfg, tmp_path: Path, monkeypatch, render_fn) -> None:
    from deploy import i18n

    ko_dir = tmp_path / "ko"
    en_dir = tmp_path / "en"
    monkeypatch.setattr(i18n, "_LANG", "ko", raising=False)
    render_fn(cfg, ko_dir)
    monkeypatch.setattr(i18n, "_LANG", "en", raising=False)
    render_fn(cfg, en_dir)
    assert _snapshot_tree(en_dir) == _snapshot_tree(ko_dir)


_VARIANT_PATCHES = (
    {},
    {"features": {"web_search": True}},
    {"network": {"admin_internal": True}},
    {"aws": {"allowed_roles": []}},
)
_VARIANT_IDS = ("base", "web-search", "admin-internal", "empty-allowed-roles")


def _compose_doc() -> dict:
    return {"version": 1, "env": "acme-i18n",
            "aws": {"region": "ap-northeast-2", "account_id": "111122223333",
                    "allowed_roles": ["role-a"]},
            "deploy": {"target": "compose", "size_tier": "t0"}}


def _ecs_doc() -> dict:
    doc = _compose_doc()
    doc["deploy"] = {"target": "ecs", "size_tier": "t1"}
    doc["network"] = {"mode": "public", "allowed_cidrs": ["10.0.0.0/8"]}
    doc["domain"] = {"mode": "none"}
    doc["features"] = {"notifications": {"provider": "mock"}}
    doc["images"] = {"tag": "v1"}
    doc["clients"] = {"models_profile": "global"}
    return doc


def _eks_doc() -> dict:
    doc = _compose_doc()
    doc["aws"] = {"region": "ap-south-1", "allowed_roles": ["role-a"]}
    doc["deploy"] = {"target": "eks", "size_tier": "t3"}
    doc["network"] = {"mode": "public", "allowed_cidrs": ["10.0.0.0/8"]}
    doc["domain"] = {"mode": "route53-acm", "name": "gw.example.com"}
    doc["features"] = {"notifications": {"provider": "ses", "ses_from": "ops@x.io"}}
    doc["images"] = {"tag": "1.0.170"}
    doc["clients"] = {"models_profile": "global"}
    doc["oidc"] = {"issuer_url": "https://cognito-idp.ap-south-1.amazonaws.com/ap-x",
                   "client_id": "cid",
                   "authorize_url": "https://a/oauth2/authorize",
                   "token_url": "https://a/oauth2/token"}
    return doc


@pytest.mark.parametrize("patch", _VARIANT_PATCHES, ids=_VARIANT_IDS)
def test_compose_render_tree_is_byte_identical_in_english(tmp_path, monkeypatch, patch):
    cfg = schema.from_dict(_deep_update(_compose_doc(), patch))
    _assert_language_invariant_render(cfg, tmp_path, monkeypatch, compose.render)


@pytest.mark.parametrize("patch", _VARIANT_PATCHES, ids=_VARIANT_IDS)
def test_ecs_render_tree_is_byte_identical_in_english(tmp_path, monkeypatch, patch):
    cfg = schema.from_dict(_deep_update(_ecs_doc(), patch))
    _assert_language_invariant_render(cfg, tmp_path, monkeypatch, ecs.render)


@pytest.mark.parametrize("patch", _VARIANT_PATCHES, ids=_VARIANT_IDS)
def test_eks_render_tree_is_byte_identical_in_english(tmp_path, monkeypatch, patch):
    cfg = schema.from_dict(_deep_update(_eks_doc(), patch))
    _assert_language_invariant_render(cfg, tmp_path, monkeypatch, eks.render)



def _write_config(path: Path, doc: dict) -> Path:
    path.write_text(yaml.safe_dump(doc, sort_keys=False, allow_unicode=True),
                    encoding="utf-8")
    return path


def _run_cli_en(argv: list[str], capsys) -> tuple[int, str]:
    from deploy import cli, i18n

    try:
        rc = cli.main(["--en", *argv])
    finally:
        i18n.set_language("ko")
    out = capsys.readouterr()
    return rc, out.out + out.err


@pytest.mark.parametrize("target,doc_fn", (
    ("compose", _compose_doc), ("ecs", _ecs_doc), ("eks", _eks_doc)))
def test_en_render_command_output_has_no_hangul(tmp_path, monkeypatch, capsys, target, doc_fn):
    from deploy import cli

    monkeypatch.setattr(cli, "GEN_ROOT", tmp_path / "gen")
    cfg_path = _write_config(tmp_path / "gateway.yaml", doc_fn())
    rc, text = _run_cli_en(["render", "--config", str(cfg_path)], capsys)
    assert rc == 0
    assert not HANGUL.search(text)


@pytest.mark.parametrize("target,doc_fn", (
    ("compose", _compose_doc), ("ecs", _ecs_doc), ("eks", _eks_doc)))
def test_en_apply_plan_output_has_no_hangul(tmp_path, monkeypatch, capsys, target, doc_fn):
    from deploy import cli, ecs_apply, eks_apply

    monkeypatch.setattr(cli, "GEN_ROOT", tmp_path / "gen")
    monkeypatch.setattr(ecs_apply, "terraform_plan", lambda *a, **k: None)
    monkeypatch.setattr(eks_apply, "plan", lambda *a, **k: None)
    cfg_path = _write_config(tmp_path / "gateway.yaml", doc_fn())
    rc, text = _run_cli_en(["apply", "--plan", "--config", str(cfg_path)], capsys)
    assert rc == 0
    assert not HANGUL.search(text)


def test_en_doctor_ecs_mocked_aws_output_has_no_hangul(tmp_path, monkeypatch, capsys):
    import subprocess
    from deploy import cli, doctor

    doc = _ecs_doc()
    cfg_path = _write_config(tmp_path / "gateway.yaml", doc)
    gen = tmp_path / "gen" / doc["env"] / "ecs"
    gen.mkdir(parents=True)
    (gen / "terraform.tfvars").write_text("environment = \"x\"\n")
    (gen / "backend.hcl").write_text("bucket = \"x\"\n")
    monkeypatch.setattr(cli, "GEN_ROOT", tmp_path / "gen")
    monkeypatch.setattr(
        doctor, "_aws",
        lambda argv, region: subprocess.CompletedProcess(argv, 1, "", "expired token"))
    rc, text = _run_cli_en(["doctor", "--config", str(cfg_path)], capsys)
    assert rc == 1
    assert not HANGUL.search(text)


def test_en_doctor_eks_mocked_kubectl_output_has_no_hangul(tmp_path, monkeypatch, capsys):
    import subprocess
    from deploy import cli, doctor

    doc = _eks_doc()
    cfg_path = _write_config(tmp_path / "gateway.yaml", doc)
    gen = tmp_path / "gen" / doc["env"] / "eks"
    gen.mkdir(parents=True)
    (gen / "deploy.yaml").write_text(
        "release: llm-gateway\nnamespace: llm-gateway\nenv_dir: missing-env\n")
    monkeypatch.setattr(cli, "GEN_ROOT", tmp_path / "gen")
    monkeypatch.setattr(
        doctor, "_run",
        lambda argv, **kw: subprocess.CompletedProcess(argv, 1, "", "connection refused"))
    rc, text = _run_cli_en(["doctor", "--config", str(cfg_path)], capsys)
    assert rc == 1
    assert not HANGUL.search(text)


def test_en_capture_output_has_no_hangul(tmp_path, monkeypatch, capsys):
    from deploy import capture, cli

    cfg_path = _write_config(tmp_path / "gateway.yaml", _compose_doc())
    out_path = tmp_path / "capture.yaml"

    def fake_capture(out_dir, unknown):
        return _compose_doc(), []

    monkeypatch.setattr(capture, "capture_compose", fake_capture)
    monkeypatch.setattr(cli, "GEN_ROOT", tmp_path / "gen")
    gen = tmp_path / "gen" / "capture-compose"
    gen.mkdir(parents=True)
    (gen / "docker-compose.yml").write_text("services: {}\n")
    rc, text = _run_cli_en([
        "doctor", "--capture", "--target", "compose", "--gen-dir", str(gen),
        "--config", str(cfg_path), "--out", str(out_path)], capsys)
    assert rc == 0
    assert not HANGUL.search(text)


def test_en_teardown_panel_with_mocked_confirmation_has_no_hangul(tmp_path, monkeypatch, capsys):
    from deploy import cli

    doc = _compose_doc()
    cfg_path = _write_config(tmp_path / "gateway.yaml", doc)
    out = tmp_path / "gen" / doc["env"]
    out.mkdir(parents=True)
    (out / "docker-compose.yml").write_text("services: {}\n")
    (out / ".env").write_text("POSTGRES_PASSWORD=x\n")
    monkeypatch.setattr(cli, "GEN_ROOT", tmp_path / "gen")
    monkeypatch.setattr(cli, "_confirm_destroy", lambda env, args: False)
    rc, text = _run_cli_en(["teardown", "--config", str(cfg_path)], capsys)
    assert rc == 130
    assert not HANGUL.search(text)


def _literal_strings(expr: ast.AST) -> list[ast.Constant | ast.JoinedStr]:
    return [n for n in ast.walk(expr)
            if (isinstance(n, ast.Constant) and isinstance(n.value, str))
            or isinstance(n, ast.JoinedStr)]


def _parent_map(tree: ast.AST) -> dict[ast.AST, ast.AST]:
    return {child: parent for parent in ast.walk(tree)
            for child in ast.iter_child_nodes(parent)}


# tr_lazy(ko, en) 는 표시 시점에 tr() 로 고르는 쌍 — 번역 검사에서는 tr() 과 같다
_TR_FUNCS = frozenset({"tr", "tr_lazy"})


def _inside_tr_fast(parents: dict[ast.AST, ast.AST], node: ast.AST) -> bool:
    cur = node
    while cur in parents:
        cur = parents[cur]
        if isinstance(cur, ast.Call) and isinstance(cur.func, ast.Name) and cur.func.id in _TR_FUNCS:
            return True
    return False


def _docstring_nodes(tree: ast.AST) -> set[int]:
    out: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.body:
            first = node.body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, (ast.Constant, ast.JoinedStr)):
                out.add(id(first.value))
    return out


def _top_string_nodes(tree: ast.AST) -> list[ast.Constant | ast.JoinedStr]:
    parents = _parent_map(tree)
    out: list[ast.Constant | ast.JoinedStr] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.Constant, ast.JoinedStr)):
            if isinstance(node, ast.Constant) and isinstance(parents.get(node), ast.JoinedStr):
                continue
            out.append(node)
    return out


def _is_allowed_hangul_literal(path: Path, text: str) -> bool:
    """생성물 본문/내부 토큰만 예외 — 화면 출력은 예외 없이 tr() 여야 한다."""
    stripped = text.lstrip()
    generated = (
        stripped.startswith("#")
        or "generated by" in stripped
        or stripped.startswith("cognito_groups =")
        or stripped.startswith("\\g<1>")
        or stripped.startswith("치환을 못 했습니다")
    )
    capture_yaml_comments = path.name == "cli.py" and (
        stripped.startswith("캡처된 ")
        or stripped.startswith("terraform env 디렉토리")
        or stripped.startswith("eks 용량 밴드")
        or stripped.startswith("capacity_tier 프리셋")
        or stripped.startswith("allowedAwsAccounts")
        or stripped.startswith("서비스별 핀")
        or stripped.startswith("admin-ui 사이드바")
        or stripped.startswith("라이브 EKS 버전")
        or stripped.startswith("⚠ 0.0.0.0/0")
    )
    internal_tokens = stripped in {
        "미배포", "조회 실패", "미생성", "존재", "미부여", "부여됨",
        "문자열",
    }
    return generated or capture_yaml_comments or internal_tokens


def test_no_untranslated_hangul_screen_strings_including_concatenation_and_assignments():
    """print 여부와 무관하게 화면으로 흐를 수 있는 한글 literal 을 전부 잡는다.

    AST 의 Constant/JoinedStr 을 직접 보기 때문에 BinOp 연결, AugAssign,
    변수에 먼저 대입한 문자열도 빠짐없이 검사한다. 예외는 generated artifact
    (compose/tfvars/helm/capture yaml 주석 — SPEC 상 한국어 유지)과 로직 비교용
    내부 토큰/입력 답변뿐이다.
    """
    offenders: list[str] = []
    for path in _deploy_source_files():
        if path.name == "i18n.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        parents = _parent_map(tree)
        docstrings = _docstring_nodes(tree)
        for node in _top_string_nodes(tree):
            if id(node) in docstrings or _inside_tr_fast(parents, node):
                continue
            text = _literal_text(node) or ""
            if HANGUL.search(text) and not _is_allowed_hangul_literal(path, text):
                offenders.append(f"{path}:{node.lineno}: {text[:100]!r}")
    assert offenders == []

def _literal_text(node: ast.AST) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        parts = []
        for value in node.values:
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                parts.append(value.value)
            else:
                parts.append("{?}")
        return "".join(parts)
    return None


def _deploy_source_files() -> list[Path]:
    root = NDS_ROOT / "deploy"
    return sorted(root.glob("*.py")) + sorted((root / "render").glob("*.py"))


def _tr_pairs() -> list[tuple[Path, int, str, str]]:
    pairs: list[tuple[Path, int, str, str]] = []
    for path in _deploy_source_files():
        if path.name == "i18n.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                    and node.func.id in _TR_FUNCS and len(node.args) >= 2):
                continue
            ko = _literal_text(node.args[0])
            en = _literal_text(node.args[1])
            if ko is not None and en is not None:
                pairs.append((path, node.lineno, ko, en))
    return pairs


def _outer_whitespace(text: str) -> tuple[str, str]:
    return (text[:len(text) - len(text.lstrip())],
            text[len(text.rstrip()):])


def _placeholders(template: str) -> Counter:
    fields: Counter = Counter()
    automatic = 0
    try:
        parsed = list(string.Formatter().parse(template))
    except ValueError:
        return Counter({("<format-error>", "", ""): 1})
    for _literal, field, spec, conversion in parsed:
        if field is None:
            continue
        if field == "":
            field = str(automatic)
            automatic += 1
        fields[(field, spec or "", conversion or "")] += 1
    return fields


def test_tr_pairs_preserve_whitespace_and_format_placeholders():
    bad = []
    for path, line, ko, en in _tr_pairs():
        problems = []
        if _outer_whitespace(ko) != _outer_whitespace(en):
            problems.append(
                f"outer whitespace ko={_outer_whitespace(ko)!r} en={_outer_whitespace(en)!r}")
        if ko.count("\n") != en.count("\n"):
            problems.append(f"newline count ko={ko.count(chr(10))} en={en.count(chr(10))}")
        if _placeholders(ko) != _placeholders(en):
            problems.append(f"placeholders ko={sorted(_placeholders(ko))} en={sorted(_placeholders(en))}")
        if problems:
            bad.append(f"{path}:{line}: " + "; ".join(problems))
    assert bad == []


_RICH_TAG = re.compile(
    r"\[/?(?:bold|dim|red|green|yellow|cyan|magenta|blue|white|italic|underline)[^\]]*\]")


def test_tr_pairs_preserve_rich_markup():
    """Rich 태그 집합과 '문장 맨 앞 태그' 여부가 한↔영에서 같아야 한다."""
    bad = []
    for path, line, ko, en in _tr_pairs():
        if Counter(_RICH_TAG.findall(ko)) != Counter(_RICH_TAG.findall(en)):
            bad.append(f"{path}:{line}: tags ko={_RICH_TAG.findall(ko)} en={_RICH_TAG.findall(en)}")
        elif bool(_RICH_TAG.match(ko.lstrip())) != bool(_RICH_TAG.match(en.lstrip())):
            bad.append(f"{path}:{line}: leading tag moved: {en[:60]!r}")
    assert bad == []


def test_tr_english_has_no_invisible_formatting_chars():
    invisible = re.compile(r"[\u200b-\u200f\u2060\ufeff]")
    bad = [f"{path}:{line}: {invisible.findall(en)!r}"
           for path, line, _ko, en in _tr_pairs() if invisible.search(en)]
    assert bad == []


_DOTTED_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z0-9_]+)+")
_ENV_NAME = re.compile(r"(?<![A-Za-z0-9_])[A-Z][A-Z0-9]*_[A-Z0-9_]*(?![A-Za-z0-9_])")


def _config_names(text: str) -> Counter:
    # e.g. 는 영어 관용구라 dotted config key 가 아니다. 나머지 dotted 이름은
    # gateway.yaml 키/helm 값 키/파일명/도메인이므로 번역에서 대소문자·철자가
    # 바뀌면 안 된다.
    return Counter(token for token in _DOTTED_NAME.findall(text)
                   if token.lower() != "e.g")


def test_tr_pairs_preserve_config_and_env_names():
    bad = []
    for path, line, ko, en in _tr_pairs():
        ko_config, en_config = _config_names(ko), _config_names(en)
        ko_env, en_env = Counter(_ENV_NAME.findall(ko)), Counter(_ENV_NAME.findall(en))
        if ko_config != en_config or ko_env != en_env:
            bad.append(
                f"{path}:{line}: "
                f"config ko-only={sorted((ko_config - en_config).elements())} "
                f"en-only={sorted((en_config - ko_config).elements())}; "
                f"env ko-only={sorted((ko_env - en_env).elements())} "
                f"en-only={sorted((en_env - ko_env).elements())}")
    assert bad == []


_BASE_SCHEMA_KEYS = frozenset("""
version env
aws aws.region aws.account_id aws.allowed_roles
deploy deploy.target deploy.size_tier deploy.sizing deploy.capacity_tier
deploy.tfstate_bucket deploy.tfstate_table deploy.release deploy.namespace deploy.tf_env_dir
network network.mode network.allowed_cidrs network.admin_internal network.ports
network.ports.http network.ports.https network.ports.gateway network.ports.admin_api network.ports.admin_ui
domain domain.mode domain.name domain.zone_id domain.hosts
features features.notifications features.notifications.provider features.notifications.smtp_host
features.notifications.smtp_port features.notifications.smtp_from features.notifications.ses_from
features.notifications.sender_name features.notifications.internal_api_url
features.notifications.internal_api_from features.notifications.smtp_credentials_secret
features.alerting features.alerting.enabled features.alerting.emails features.alerting.log_shipping
features.bi_insight features.pricing_lambda features.web_search features.body_logging
features.observability features.dev_login features.service_keys features.aicm_adfs_provider
features.aicm_test_attribute_groups features.business_alerts features.business_alerts.enabled
features.business_alerts.reconciliation_mismatch features.business_alerts.dead_letter_growth
features.business_alerts.pricing_missing features.business_alerts.slack
images images.registry images.tag images.tags
clients clients.models_profile
branding branding.name branding.managed_login
oidc oidc.issuer_url oidc.audience oidc.client_id oidc.client_secret oidc.authorize_url
oidc.token_url oidc.provider_name oidc.required_group oidc.groups_claim oidc.group_prefix
oidc.team_group_aliases oidc.reject_unmatched_groups oidc.admin_groups oidc.admin_emails oidc.vk_ttl_hours
infra infra.azs infra.vpc_cidr infra.cognito_domain_suffix infra.cognito_groups infra.cognito_saml
infra.cognito_saml_trusted_email_provider infra.bedrock_allowed_model_arns infra.mantle_regions
infra.eks_version infra.db infra.db.mode infra.db.min_acu infra.db.max_acu infra.db.instance_class
infra.db.engine_version infra.cache infra.cache.mode infra.cache.node_type infra.cache.num_clusters
infra.cache.num_node_groups infra.cache.replicas_per_node_group
observability observability.alerting observability.alerting.enabled observability.alerting.slack_secret_name
""".split())


def _schema_key_set() -> frozenset[str]:
    nested = {
        "aws": schema.AwsConfig,
        "deploy": schema.DeployConfig,
        "network": schema.NetworkConfig,
        "network.ports": schema.PortsConfig,
        "domain": schema.DomainConfig,
        "features": schema.FeaturesConfig,
        "features.notifications": schema.NotificationConfig,
        "features.alerting": schema.AlertingConfig,
        "features.business_alerts": schema.BusinessAlertsConfig,
        "images": schema.ImagesConfig,
        "clients": schema.ClientsConfig,
        "branding": schema.BrandingConfig,
        "oidc": schema.OidcConfig,
        "infra": schema.InfraConfig,
        "infra.db": schema.InfraDbConfig,
        "infra.cache": schema.InfraCacheConfig,
        "observability": schema.ObservabilityConfig,
        "observability.alerting": schema.ObservabilityAlertingConfig,
    }
    keys = {"version", "env"}

    def walk(cls, prefix: str) -> None:
        for field in dataclasses.fields(cls):
            path = f"{prefix}.{field.name}" if prefix else field.name
            keys.add(path)
            child = nested.get(path)
            if child is not None:
                walk(child, path)

    walk(schema.GatewayConfig, "")
    return frozenset(keys)


def test_schema_key_set_is_byte_identical_to_base_inventory():
    assert _schema_key_set() == _BASE_SCHEMA_KEYS


# --- capture 생성물 동일성 (MED-1) ------------------------------------------------
# capture notes 는 화면과 gateway.captured-*.yaml 양쪽에 들어간다. 노트 안에
# 번역된 값(CaptureError 메시지, tr("읽지 못함","unread"))이 포맷 인자로 끼어도
# 파일에 쓰이는 주석은 --en 여부와 무관하게 바이트 동일해야 한다.

_ECS_OUTPUTS = {
    "ecs_cluster_name": "llm-gateway-acme",
    "admin_ui_url": "",
    "https_enabled": False,
    "service_names": {"admin-api": "admin-api", "gateway-proxy": "gw"},
    "db_endpoint": "acme.cluster-xyz.rds.amazonaws.com",
    "redis_endpoint": "acme.cache.amazonaws.com",
}


def _use_language(lang: str) -> None:
    from deploy import i18n

    i18n.set_language(lang)


def _fake_ecs_denied(monkeypatch) -> None:
    """terraform output 은 성공, 모든 aws 호출은 AccessDenied — 실제 _aws_json 이
    번역된 CaptureError 를 올리고 notes 가 그 메시지를 인자로 포함한다."""
    import json
    from deploy import capture

    def fake_sp(argv, *, cwd=None, timeout=60, tool=""):
        if argv[:2] == ["terraform", "output"]:
            body = json.dumps({k: {"value": v} for k, v in _ECS_OUTPUTS.items()})
            return subprocess.CompletedProcess(argv, 0, body, "")
        return subprocess.CompletedProcess(argv, 255, "", "AccessDenied: not authorized")

    monkeypatch.setattr(capture, "_sp", fake_sp)


def _capture_yaml_bytes(tmp_path: Path, name: str, doc: dict, notes: list[str]) -> bytes:
    from deploy import cli

    out = tmp_path / f"{name}.yaml"
    cli._captured_to_yaml(out, doc, notes)
    return out.read_bytes()


def _run_capture(kind: str, tmp_path: Path, monkeypatch, lang: str):
    from deploy import capture
    from deploy.tests import test_capture as tc

    _use_language(lang)
    try:
        if kind == "ecs-denied":
            _fake_ecs_denied(monkeypatch)
            env_dir = tmp_path / "env"
            env_dir.mkdir(exist_ok=True)
            doc, notes = capture.capture_ecs(env_dir, "ap-northeast-2", set())
        elif kind == "eks":
            tc._fake_eks(monkeypatch)
            doc, notes = capture.capture_eks(unknown=set())
        else:
            gen = tmp_path / "gen" / "acme"
            gen.mkdir(parents=True, exist_ok=True)
            (gen / "docker-compose.yml").write_text(
                "name: llm-gateway-acme\nservices: {}\n", encoding="utf-8")
            doc, notes = capture.capture_compose(gen, set())
        return doc, notes, _capture_yaml_bytes(tmp_path, f"{kind}-{lang}", doc, notes)
    finally:
        from deploy import i18n
        i18n.set_language("ko")


@pytest.mark.parametrize("kind", ("ecs-denied", "eks", "compose"))
def test_capture_yaml_is_byte_identical_in_english(tmp_path, monkeypatch, kind):
    ko_doc, ko_notes, ko_bytes = _run_capture(kind, tmp_path, monkeypatch, "ko")
    en_doc, en_notes, en_bytes = _run_capture(kind, tmp_path, monkeypatch, "en")
    assert en_doc == ko_doc
    assert len(en_notes) == len(ko_notes)
    assert en_bytes == ko_bytes
    # 영어 모드가 실제로 켜졌는지 — 화면용 notes 는 영어여야 한다
    assert not any(HANGUL.search(n) for n in en_notes)


def test_capture_yaml_nested_error_and_unread_notes_stay_korean(tmp_path, monkeypatch):
    _, ko_notes, ko_bytes = _run_capture("ecs-denied", tmp_path, monkeypatch, "ko")
    _, en_notes, en_bytes = _run_capture("ecs-denied", tmp_path, monkeypatch, "en")
    text = ko_bytes.decode("utf-8")
    # 중첩 CaptureError(capture.py admin-api/서비스 상태 노트)와 tier 신호 없음
    assert "admin-api task def 조회 실패 — env 기반 항목은 추정입니다: aws ecs describe-services 실패: AccessDenied" in text
    assert "서비스 상태 조회 실패" in text
    assert "추론 근거: gateway task 1개, 읽지 못함." in text
    assert any("aws ecs describe-services failed: AccessDenied" in n for n in en_notes)
    assert any("could not read." in n for n in en_notes)
    assert en_bytes == ko_bytes


def test_cli_capture_file_is_byte_identical_in_english(tmp_path, monkeypatch, capsys):
    """cmd_capture 전체 경로 — dropped-key 노트(포맷 인자로 키 목록)까지 포함."""
    from deploy import cli

    existing = _ecs_doc()
    existing["env"] = "acme"
    existing["features"] = {"notifications": {"provider": "mock"},
                            "alerting": {"enabled": True, "emails": ["ops@x.io"]}}
    cfg_path = _write_config(tmp_path / "gateway.yaml", existing)
    env_dir = tmp_path / "env"
    env_dir.mkdir()
    monkeypatch.setattr(cli, "GEN_ROOT", tmp_path / "gen")

    def run(lang: str) -> tuple[int, bytes, str]:
        _use_language("ko")
        _fake_ecs_denied(monkeypatch)
        out = tmp_path / f"captured-{lang}.yaml"
        argv = ["doctor", "--capture", "--target", "ecs", "--env-dir", str(env_dir),
                "--region", "ap-northeast-2", "--config", str(cfg_path), "--out", str(out)]
        try:
            rc = cli.main((["--en"] if lang == "en" else []) + argv)
        finally:
            from deploy import i18n
            i18n.set_language("ko")
        captured = capsys.readouterr()
        return rc, out.read_bytes(), captured.out + captured.err

    ko_rc, ko_bytes, _ = run("ko")
    en_rc, en_bytes, en_screen = run("en")
    assert ko_rc == en_rc == 0
    assert "채택(cp)하면 삭제되는 yaml 전용 키" in ko_bytes.decode("utf-8")
    assert "yaml-only keys that adopting (cp) would delete" in en_screen
    assert en_bytes == ko_bytes


# --- canonical_text: tr() 결과의 한국어 원문은 내용이 아니라 객체가 든다 ----------

def _canonical_in(lang: str, build):
    from deploy import i18n

    i18n.set_language(lang)
    try:
        return i18n.canonical_text(build())
    finally:
        i18n.set_language("ko")


def test_canonical_text_leaves_plain_data_strings_alone():
    """L1 — 'chart' 같은 일반 데이터 인자는 같은 영어가 등록돼 있어도 바뀌지 않는다."""
    from deploy.i18n import tr

    def build():
        tr("chart 기본값", "chart")  # 같은 프로세스에서 먼저 쓰인 번역
        return tr("라이브 값: {0}", "live value: {0}", "chart")

    assert _canonical_in("ko", build) == _canonical_in("en", build) == "라이브 값: chart"
    from deploy import i18n
    assert i18n.canonical_text("chart") == "chart"
    assert type(i18n.canonical_text("chart")) is str


@pytest.mark.parametrize("conv", ("{0}", "{0!s}", "{0!r}"))
def test_canonical_text_keeps_exception_conversion(conv):
    """L2 — 예외 인자는 템플릿의 변환(!r/!s)을 한국어 모드와 같게 유지한다."""
    from deploy.capture import CaptureError
    from deploy.i18n import tr

    def build():
        err = CaptureError(tr("조회 실패", "lookup failed"))
        return tr("오류 " + conv, "error " + conv, err)

    ko = _canonical_in("ko", build)
    assert _canonical_in("en", build) == ko
    if conv == "{0!r}":
        assert ko == "오류 CaptureError('조회 실패')"
    else:
        assert ko == "오류 조회 실패"


def test_canonical_text_same_english_different_korean_do_not_collide():
    """L3 — 영어가 같은 두 번역도 각자의 한국어 원문으로 돌아간다."""
    from deploy import i18n
    from deploy.capture import CaptureError
    from deploy.i18n import tr

    ko_a = "{0} 응답 없음({1}s) — 네트워크/자격증명 확인 필요"
    ko_b = "{0} 응답 없음({1}s) — 네트워크/자격 확인 필요"
    en = "{0}: no response ({1}s)"
    for lang in ("ko", "en"):
        i18n.set_language(lang)
        try:
            first = tr(ko_a, en, "aws", 60)  # 먼저 쓰인 쪽이 이기지 않는다
            note = tr("조회 실패: {0}", "lookup failed: {0}", CaptureError(tr(ko_b, en, "aws", 60)))
            assert i18n.canonical_text(first) == "aws 응답 없음(60s) — 네트워크/자격증명 확인 필요"
            assert i18n.canonical_text(note) == "조회 실패: aws 응답 없음(60s) — 네트워크/자격 확인 필요"
        finally:
            i18n.set_language("ko")


def test_tr_marker_survives_note_paths():
    """capture notes 경로 — 직접 append, `or` 폴백, str()/f-string, copy 뒤에도 원문 유지."""
    import pickle

    from deploy import i18n
    from deploy.i18n import tr

    i18n.set_language("en")
    try:
        unread = "" or tr("읽지 못함", "could not read")
        assert type(i18n.canonical_text(unread)) is str
        for value in (unread, str(unread), f"{unread}", copy.copy(unread),
                      copy.deepcopy(unread), pickle.loads(pickle.dumps(unread))):
            assert value == "could not read"
            assert i18n.canonical_text(value) == "읽지 못함"
        note = tr("추론 근거: {0}.", "inferred from: {0}.", unread)
        assert note == "inferred from: could not read."
        assert i18n.canonical_text(note) == "추론 근거: 읽지 못함."
        # 영어와 한국어가 같으면 표식 없이 일반 문자열 — 원문도 그대로
        same = tr("{0}", "{0}", "eks")
        assert type(same) is str and i18n.canonical_text(same) == "eks"
    finally:
        i18n.set_language("ko")
    # 한국어 모드의 tr() 결과는 일반 str 그대로다
    assert type(tr("읽지 못함", "could not read")) is str
    assert type(tr("값 {0}", "value {0}", 1)) is str


def test_tr_result_dumps_to_yaml_and_json_as_plain_text():
    """영어 모드 tr() 결과(_Tr)가 yaml/json 덤프에 들어가도 일반 문자열로 쓰인다."""
    import json

    from deploy import i18n
    from deploy.i18n import tr
    from deploy.render.eks import _HelmSafeDumper

    i18n.set_language("en")
    try:
        doc = {"note": tr("읽지 못함", "could not read"), "flag": tr("예", "yes")}
    finally:
        i18n.set_language("ko")
    assert yaml.safe_dump(doc, sort_keys=False) == "note: could not read\nflag: 'yes'\n"
    assert yaml.dump(doc, sort_keys=False) == "note: could not read\nflag: 'yes'\n"
    assert yaml.dump(doc, Dumper=_HelmSafeDumper, sort_keys=False) == (
        "note: could not read\nflag: 'yes'\n")
    assert json.dumps(doc) == '{"note": "could not read", "flag": "yes"}'


def test_tr_english_maps_to_one_korean_text():
    """같은 영어 문구가 다른 한국어 문구 둘에 쓰이지 않는다(화면에서 구분되도록)."""
    seen: dict[str, tuple[str, str]] = {}
    clashes = []
    for path, line, ko, en in _tr_pairs():
        where = f"{path.relative_to(NDS_ROOT)}:{line}"
        prev = seen.setdefault(en, (ko, where))
        if prev[0] != ko:
            clashes.append(f"{en!r}: {prev[1]} vs {where}")
    assert clashes == []


@pytest.mark.parametrize("argv,expected_lang,expected_rest", (
    (["--en", "validate"], "en", ["validate"]),
    (["validate", "--en"], "en", ["validate"]),
    (["validate", "--", "--en"], "ko", ["validate", "--", "--en"]),
    (["--en", "validate", "--", "--en", "x"], "en", ["validate", "--", "--en", "x"]),
))
def test_configure_from_argv_keeps_en_after_double_dash(monkeypatch, argv, expected_lang, expected_rest):
    """L7 — `--` 뒤의 `--en` 은 옵션이 아니라 값이므로 제거하지 않는다."""
    from deploy import i18n

    monkeypatch.delenv("DEPLOY_LANG", raising=False)
    try:
        assert i18n.configure_from_argv(argv) == expected_rest
        assert i18n.language() == expected_lang
    finally:
        i18n.set_language("ko")


# --- 확인 프롬프트 답변 정책: 영어 y/yes · n/no 만 (양쪽 출력 모드 공통) ----------

_YES_INPUTS = ("y", "yes", "Y", "YES", " yes ", "Yes")
_NO_INPUTS = ("n", "no", "N", "NO", " no ")
_KOREAN_INPUTS = ("예", "ㅇ", "아니오", "ㄴ", "네")


@pytest.mark.parametrize("lang", ("ko", "en"))
def test_yes_no_answer_accepts_english_only(monkeypatch, lang):
    from deploy import i18n

    monkeypatch.setattr(i18n, "_LANG", lang, raising=False)
    for default in (False, True):
        for text in _YES_INPUTS:
            assert i18n.yes_no_answer(text, default) is True, text
        for text in _NO_INPUTS:
            assert i18n.yes_no_answer(text, default) is False, text
        for text in _KOREAN_INPUTS + ("ye", "yess", "1", "true"):
            assert i18n.yes_no_answer(text, default) is None, text
        assert i18n.yes_no_answer("", default) is default
        assert i18n.yes_no_answer("   ", default) is default


_DRIVE_TIMEOUT_S = 20


def _drive_confirm(keys: str, default: bool, message: str = "진행할까요?"):
    """실제 questionary 프롬프트에 keys 를 모두 넣고 입력을 닫은 뒤 답을 받는다.

    입력이 모자라면 EOF 로 EOFError 가 나고(대기하지 않음), 그래도 멈추면
    SIGALRM 감시가 테스트를 실패시킨다 — 프롬프트 테스트가 막히지 않게.
    """
    import signal

    import questionary
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    from deploy import i18n

    def _timed_out(signum, frame):
        raise TimeoutError(f"confirm prompt blocked > {_DRIVE_TIMEOUT_S}s on {keys!r}")

    previous = signal.signal(signal.SIGALRM, _timed_out)
    signal.alarm(_DRIVE_TIMEOUT_S)
    try:
        with create_pipe_input() as pipe:
            pipe.send_text(keys)
            pipe.close()
            return i18n.confirm_yes_no(questionary, message, default=default,
                                       input=pipe, output=DummyOutput()).ask()
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)


def test_drive_confirm_cannot_block_on_short_input():
    """입력이 끝났는데 답이 확정되지 않으면 기다리지 않고 EOFError 로 끝난다."""
    with pytest.raises(EOFError):
        _drive_confirm("예\r", False)
    with pytest.raises(EOFError):
        _drive_confirm("", True)


@pytest.mark.parametrize("lang", ("ko", "en"))
def test_confirm_yes_no_prompt_answers(monkeypatch, lang):
    from deploy import i18n

    monkeypatch.setattr(i18n, "_LANG", lang, raising=False)
    for default in (False, True):
        for text in _YES_INPUTS:
            assert _drive_confirm(text + "\r", default) is True, text
        for text in _NO_INPUTS:
            assert _drive_confirm(text + "\r", default) is False, text
        # 빈 입력 = 기존 기본값
        assert _drive_confirm("\r", default) is default


@pytest.mark.parametrize("lang", ("ko", "en"))
@pytest.mark.parametrize("korean", _KOREAN_INPUTS)
def test_confirm_yes_no_rejects_korean_answers(monkeypatch, lang, korean):
    from deploy import i18n

    monkeypatch.setattr(i18n, "_LANG", lang, raising=False)
    # 무효 입력은 확정되지 않고 새 입력 줄로 다시 묻는다 — 이어서 n 이면 False
    assert _drive_confirm(korean + "\rn\r", True) is False
    # 다시 묻는 중 빈 입력으로 확정하면 기본값 (No 기본 → False)
    assert _drive_confirm(korean + "\r\r", False) is False
    # 무효 입력 후 Ctrl-C 는 취소(None) — yes 가 되지 않는다
    assert _drive_confirm(korean + "\r\x03", True) is None


def test_confirm_yes_no_shows_default_hint_and_keeps_message(capsys):
    import types

    from deploy import i18n

    seen: list[dict] = []
    answers = iter(["", "", "예", "yes"])

    def fake_text(message, **kw):
        seen.append({"message": message, **kw})
        answer = next(answers)
        return types.SimpleNamespace(ask=lambda: answer, unsafe_ask=lambda: answer)

    fake = types.SimpleNamespace(text=fake_text)
    assert i18n.confirm_yes_no(fake, "위 계획을 실제 환경에 적용합니까?", default=False).ask() is False
    assert i18n.confirm_yes_no(fake, "지금 배포 절차를 진행합니까?", default=True).ask() is True
    # 무효 답은 안내 후 새 프롬프트(빈 입력 줄)로 다시 묻는다 — validate 로 버퍼를 붙잡지 않음
    assert i18n.confirm_yes_no(fake, "위 계획을 실제 환경에 적용합니까?", default=False).ask() is True
    assert [s["instruction"] for s in seen] == ["[y/N]", "[Y/n]", "[y/N]", "[y/N]"]
    assert [s["message"] for s in seen] == [
        "위 계획을 실제 환경에 적용합니까?", "지금 배포 절차를 진행합니까?",
        "위 계획을 실제 환경에 적용합니까?", "위 계획을 실제 환경에 적용합니까?"]
    assert all("validate" not in s and "default" not in s for s in seen)
    assert capsys.readouterr().out == "y/yes 또는 n/no 로 답하세요\n"


@pytest.mark.parametrize("lang", ("ko", "en"))
def test_confirm_yes_no_reasks_with_empty_buffer(monkeypatch, lang):
    """L4 — '예' Enter 뒤 'y' Enter 는 '예y' 가 아니라 새 입력 'y' 로 확정된다."""
    from deploy import i18n

    monkeypatch.setattr(i18n, "_LANG", lang, raising=False)
    assert _drive_confirm("예\ry\r", False) is True
    assert _drive_confirm("ㅇ\rno\r", True) is False
    assert _drive_confirm("yy\rx\r\r", True) is True  # 두 번 무효 후 빈 입력 = 기본값


def test_confirm_yes_no_does_not_delegate_to_questionary_confirm():
    """L5 — questionary.confirm 이 무엇이든 정책 프롬프트(text)만 쓴다."""
    import types

    from deploy import i18n

    def boom(*a, **k):
        raise AssertionError("questionary.confirm 을 쓰면 안 된다")

    fake = types.SimpleNamespace(
        confirm=boom, text=lambda m, **kw: types.SimpleNamespace(ask=lambda: "y"))
    assert i18n.confirm_yes_no(fake, "진행할까요?").ask() is True


def test_no_korean_answer_tokens_left_in_prompts():
    """예/ㅇ/아니오/ㄴ 를 답변으로 받는 코드가 남아 있지 않다."""
    offenders = []
    for path in _deploy_source_files():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and node.value in {"예", "ㅇ", "아니오", "ㄴ", "아"}:
                offenders.append(f"{path}:{node.lineno}: {node.value!r}")
    assert offenders == []


def _upgrade_until_confirm(monkeypatch, tmp_path, answer: str):
    from deploy import eks_upgrade

    class Proceeded(Exception):
        pass

    cfg = schema.from_dict(_eks_doc())
    for name, value in {
        "_check_env_dir_declared": lambda *a, **k: None,
        "_tf_init": lambda *a, **k: subprocess.CompletedProcess([], 0, "", ""),
        "tf_outputs": lambda *a, **k: {"cluster_name": "c1"},
        "_describe": lambda *a, **k: {"version": "1.30", "status": "ACTIVE"},
        "_insight_blockers": lambda *a, **k: [],
        "_addon_current": lambda *a, **k: {},
        "_addon_defaults": lambda *a, **k: {"coredns": "v1"},
        "_verify_context": lambda *a, **k: None,
    }.items():
        monkeypatch.setattr(eks_upgrade, name, value)

    def proceed(*a, **k):
        raise Proceeded

    monkeypatch.setattr(eks_upgrade, "_write_version_tfvars", proceed)
    monkeypatch.setattr("builtins.input", lambda prompt="": answer)
    try:
        rc = eks_upgrade.cmd_upgrade_eks(
            cfg, tmp_path, tmp_path, tmp_path / "gateway.yaml",
            to="1.31", yes=False, plan=False)
    except Proceeded:
        return "proceeded"
    return rc


@pytest.mark.parametrize("answer", ("y", "yes", "Y", "YES", " yes "))
def test_eks_upgrade_prompt_accepts_english_yes(monkeypatch, tmp_path, answer):
    assert _upgrade_until_confirm(monkeypatch, tmp_path, answer) == "proceeded"


@pytest.mark.parametrize("answer", ("", "n", "no", "예", "ㅇ", "아니오", "네", "yess"))
def test_eks_upgrade_prompt_aborts_on_anything_else(monkeypatch, tmp_path, answer):
    assert _upgrade_until_confirm(monkeypatch, tmp_path, answer) == 1


# --- tiers 라벨은 표시 시점에 번역 (import 시점 고정 금지) -------------------------

def test_tier_labels_follow_language_at_display_time(monkeypatch):
    from deploy import i18n, tiers

    monkeypatch.setattr(i18n, "_LANG", "en", raising=False)
    t3 = tiers.preset("t3")
    assert t3.label == "Large scale — EKS + cluster mode (current prod)"
    assert t3.users == "1000+ users"
    assert t3.monthly_cost_usd == "Current prod level"
    monkeypatch.setattr(i18n, "_LANG", "ko", raising=False)
    assert t3.label == "대규모 — EKS + cluster mode (현재 prod)"
    assert t3.users == "1000명+"
    assert tiers.preset("t0").monthly_cost_usd == "~$120"
    # 값/로직 키는 그대로 — 표시 문구 외 필드는 바뀌지 않는다
    assert tiers.eks_capacity_sizing(schema.from_dict(_deep_update(
        _eks_doc(), {"deploy": {"capacity_tier": "500"}}))) == {
            "gateway-proxy": {"min_replicas": 1, "max_replicas": 3},
            "redis": {"pool_size": 150}}


def test_programmatic_main_en_without_argv_flag_shows_english_tier_label(
        tmp_path, monkeypatch, capsys):
    from deploy import cli

    monkeypatch.setattr(sys, "argv", ["deploy"])  # 프로세스 argv 에는 --en 없음
    monkeypatch.delenv("DEPLOY_LANG", raising=False)
    cfg_path = _write_config(tmp_path / "gateway.yaml", _compose_doc())
    rc, text = _run_cli_en(["validate", "--config", str(cfg_path)], capsys)
    assert rc == 0
    # Rich 표는 폭에 맞춰 줄바꿈한다 — 줄바꿈 위치와 무관한 조각으로 확인
    assert "Evaluation" in text and "single EC2" in text
    assert "~50 users" in text
    assert not HANGUL.search(text)
    # 같은 프로세스에서 한국어로 다시 실행하면 한국어 라벨
    try:
        rc = cli.main(["validate", "--config", str(cfg_path)])
    finally:
        from deploy import i18n
        i18n.set_language("ko")
    out = capsys.readouterr().out
    assert rc == 0 and "평가 — 단일 EC2" in out


@pytest.mark.parametrize("lang,expected", [
    ("ko", "기존 시크릿 유지 — 선언값과 달라 적용하지 않았습니다. 이 시크릿을 바꾸면 기존 데이터나 발급된 키가 깨질 수 있으니 교체 절차로만 바꾸세요: POSTGRES_PASSWORD"),
    ("en", "Existing secret kept: the declared value differs and was NOT applied. "
           "Changing this secret can break existing data or issued keys; "
           "rotate it only through the rotation procedure: POSTGRES_PASSWORD"),
])
def test_render_compose_preserved_secret_message_says_declared_value_not_applied(
        monkeypatch, tmp_path, lang, expected):
    """compose 재렌더 시 GENERATED_KEYS 가 기존 값과 다르면 기존 값을 유지하고 선언값은
    적용하지 않는다(render/common.merge_env) — 화면 문구가 그 사실을 그대로 말해야 한다."""
    import io

    from rich.console import Console

    from deploy import cli, i18n

    cfg = schema.from_dict({"version": 1, "env": "acme",
                            "deploy": {"target": "compose", "size_tier": "t0"}})
    buf = io.StringIO()
    monkeypatch.setattr(cli, "console", Console(file=buf, width=400, no_color=True))
    monkeypatch.setattr(cli, "_load_config", lambda args: cfg)
    monkeypatch.setattr(cli, "GEN_ROOT", tmp_path)
    monkeypatch.setattr(cli.compose_render, "render", lambda c, out: {
        "files": [], "filled": [], "updated": [], "preserved": ["POSTGRES_PASSWORD"], "notes": []})
    monkeypatch.setattr(cli, "_compose_port_conflicts", lambda c: [])
    _use_language(lang)
    try:
        cli.cmd_render(type("A", (), {})())
    finally:
        i18n.set_language("ko")
    out = buf.getvalue()
    assert expected in out
    if lang == "en":
        assert not re.search(r"[가-힣]", out)
