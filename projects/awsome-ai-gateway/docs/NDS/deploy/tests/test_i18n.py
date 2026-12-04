# Copyright 2026 © Amazon.com and Affiliates: This deliverable is considered Developed Content as defined in the AWS Service Terms.
"""`deploy --en` / DEPLOY_LANG=en 출력 계약 회귀 테스트."""
from __future__ import annotations

import ast
import os
import re
import subprocess
import sys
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
