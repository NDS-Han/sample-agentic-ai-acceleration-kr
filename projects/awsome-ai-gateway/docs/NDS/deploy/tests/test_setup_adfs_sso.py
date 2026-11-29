"""setup-adfs-sso helper stage-3 guards — temp config only, never real gateway.yaml."""
from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path

import pytest
import yaml

_HELPER = Path(__file__).resolve().parents[4] / "deployment" / "scripts" / "setup-adfs-sso.py"


def _load():
    spec = importlib.util.spec_from_file_location("setup_adfs_sso", _HELPER)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _base_doc(aicm=""):
    return {
        "version": 1, "env": "stage", "aws": {"region": "ap-northeast-2"},
        "deploy": {"target": "eks", "size_tier": "t2"},
        "network": {"mode": "public", "admin_internal": True},
        "images": {"tag": "x"},
        "oidc": {
            "issuer_url": "https://cognito-idp.ap-northeast-2.amazonaws.com/ap-northeast-2_pool",
            "client_id": "cid", "authorize_url": "https://a/oauth2/authorize",
            "token_url": "https://a/oauth2/token", "provider_name": "oidc:cognito",
        },
        "features": ({"aicm_adfs_provider": aicm} if aicm else {}),
    }


def _write(tmp_path, doc):
    p = tmp_path / "gateway.yaml"
    p.write_text(yaml.dump(doc, allow_unicode=True, sort_keys=False))
    return p


def test_teardown_selected_provider_refuses_without_mutation(tmp_path, capsys):
    mod = _load()
    doc = _base_doc("corp-adfs")
    doc["infra"] = {"cognito_saml": {"corp-adfs": {"metadata_url": "https://m", "attribute_mapping": {"email": "e"}}}}
    cfg = _write(tmp_path, doc)
    before = cfg.read_bytes()
    args = type("A", (), {"config": str(cfg), "provider_name": "corp-adfs"})()
    assert mod.cmd_teardown(args) == 1
    assert cfg.read_bytes() == before
    assert "AICM" in capsys.readouterr().err


def test_teardown_unselected_provider_still_supported(tmp_path):
    mod = _load()
    doc = _base_doc("corp-adfs")
    doc["infra"] = {"cognito_saml": {
        "corp-adfs": {"metadata_url": "https://m", "attribute_mapping": {"email": "e"}},
        "old-adfs": {"metadata_url": "https://o", "attribute_mapping": {"email": "e"}},
    }}
    cfg = _write(tmp_path, doc)
    args = type("A", (), {"config": str(cfg), "provider_name": "old-adfs"})()
    assert mod.cmd_teardown(args) == 0
    out = yaml.safe_load(cfg.read_text())
    assert set(out["infra"]["cognito_saml"]) == {"corp-adfs"}


def test_setup_refuses_stage3_without_replacing_pool_group_authority(tmp_path, capsys, monkeypatch):
    mod = _load()
    doc = _base_doc("corp-adfs")
    cfg = _write(tmp_path, doc)
    before = cfg.read_bytes()
    args = type("A", (), {
        "config": str(cfg), "provider_name": "corp-adfs",
        "metadata_url": "https://adfs.invalid/metadata.xml", "metadata_file": None,
    })()
    # fetch 전에 거부되어야 한다 — 네트워크/메타데이터 없이도 fail-fast.
    assert mod.cmd_setup(args) == 1
    assert cfg.read_bytes() == before
    assert "stage-3" in capsys.readouterr().err


def test_stage2_setup_writes_custom_groups_mode(tmp_path, monkeypatch):
    mod = _load()
    doc = _base_doc()
    cfg = _write(tmp_path, doc)
    xml = '<EntityDescriptor xmlns="urn:oasis:names:tc:SAML:2.0:metadata" entityID="e"/>'
    monkeypatch.setattr(mod, "fetch_and_validate_metadata", lambda args: (xml, "e"))
    monkeypatch.setattr(mod, "find_env_dir", lambda doc, env: None)
    args = type("A", (), {
        "config": str(cfg), "provider_name": "corp-adfs", "metadata_url": "https://m",
        "metadata_file": None, "idp_identifier": [], "email_claim": None,
        "name_claim": None, "groups_claim": None, "group_prefix": "ssir_",
        "admin_group": "ssir_admin", "import_existing": False, "execute_import": False,
    })()
    assert mod.cmd_setup(args) == 0
    out = yaml.safe_load(cfg.read_text())
    assert out["oidc"]["groups_claim"] == "custom:groups"
    assert out["infra"]["cognito_saml"]["corp-adfs"]["metadata_url"] == "https://m"
    assert "aicm_adfs_provider" not in out.get("features", {})
