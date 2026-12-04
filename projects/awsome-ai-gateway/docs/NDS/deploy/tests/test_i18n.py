# Copyright 2026 © Amazon.com and Affiliates: This deliverable is considered Developed Content as defined in the AWS Service Terms.
"""`deploy --en` / DEPLOY_LANG=en 출력 계약 회귀 테스트."""
from __future__ import annotations

import ast
import dataclasses
import os
import re
import string
import subprocess
import sys
from collections import Counter
from pathlib import Path

import pytest

from deploy import schema
from deploy.render import compose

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


def _literal_strings(expr: ast.AST) -> list[ast.Constant | ast.JoinedStr]:
    return [n for n in ast.walk(expr)
            if (isinstance(n, ast.Constant) and isinstance(n.value, str))
            or isinstance(n, ast.JoinedStr)]


def _inside_tr(tree: ast.AST, node: ast.AST) -> bool:
    for parent in ast.walk(tree):
        if isinstance(parent, ast.Call) and isinstance(parent.func, ast.Name) and parent.func.id == "tr":
            if any(child is node for child in ast.walk(parent)):
                return True
    return False


def _call_name(fn: ast.AST) -> str:
    parts = []
    while isinstance(fn, ast.Attribute):
        parts.append(fn.attr)
        fn = fn.value
    if isinstance(fn, ast.Name):
        parts.append(fn.id)
    return ".".join(reversed(parts))


def test_no_untranslated_hangul_in_output_call_literals():
    """print/log/input/argparse/raise 직접 인자의 한글 literal 은 전부 tr() 여야 한다.

    생성물 본문(write_text/f.write/_atomic_write/re.sub 에 넘기는 값)과
    regex/내부 상태 토큰은 화면 문자열이 아니라서 이 검사의 대상이 아니다.
    """
    roots = sorted((NDS_ROOT / "deploy").glob("*.py")) + sorted((NDS_ROOT / "deploy" / "render").glob("*.py"))
    offenders: list[str] = []
    output_bases = {"print", "input", "add_argument", "add_parser", "ArgumentParser"}
    output_suffixes = (".print", ".log", ".info", ".warning", ".error", ".critical", ".exception")
    for path in roots:
        if path.name == "i18n.py" or path.parent.name == "tests":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            call = None
            if isinstance(node, ast.Call):
                name = _call_name(node.func)
                base = name.rsplit(".", 1)[-1]
                if base in output_bases or any(name.endswith(s) for s in output_suffixes):
                    call = node
            elif isinstance(node, ast.Raise):
                if node.exc is not None:
                    for lit in _literal_strings(node.exc):
                        text = "".join(v.value for v in lit.values if isinstance(v, ast.Constant)) \
                            if isinstance(lit, ast.JoinedStr) else lit.value
                        if HANGUL.search(text) and not _inside_tr(tree, lit):
                            offenders.append(f"{path}:{lit.lineno}: raise")
                continue
            if call is not None:
                for arg in [*call.args, *(kw.value for kw in call.keywords)]:
                    for lit in _literal_strings(arg):
                        text = "".join(v.value for v in lit.values if isinstance(v, ast.Constant)) \
                            if isinstance(lit, ast.JoinedStr) else lit.value
                        if HANGUL.search(text) and not _inside_tr(tree, lit):
                            offenders.append(f"{path}:{lit.lineno}: {_call_name(call.func)}")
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
                    and node.func.id == "tr" and len(node.args) >= 2):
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
