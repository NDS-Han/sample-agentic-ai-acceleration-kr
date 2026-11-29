# Copyright 2026 © Amazon.com and Affiliates: This deliverable is considered Developed Content as defined in the AWS Service Terms.
"""deploy 테스트의 플랫폼 경계 fail-closed 가드.

단위 테스트는 AWS/클러스터/Terraform/docker 에 절대 닿지 않아야 한다. 경계를
mock 하지 않은 테스트가 실제 CLI 를 호출하면 즉시 실패시켜 깨끗한 worktree
(자격증명 없음)에서도 결과가 개발자 로컬 상태에 따라 달라지지 않게 한다.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest


_PLATFORM_COMMANDS = {
    "aws", "kubectl", "helm", "terraform", "docker", "docker-compose",
}
_PROVISIONER_MARKERS = (
    "provision_agentcore_websearch.py",
    "provision_agentcore_chatagent.py",
    "provision_litellm_pricing_lambda.py",
)


def _argv_list(argv) -> list[str]:
    if isinstance(argv, (list, tuple)):
        return [str(a) for a in argv]
    return [str(argv)]


@pytest.fixture(autouse=True)
def _fail_closed_platform_boundaries(monkeypatch):
    real_run = subprocess.run

    def guarded_run(argv, *args, **kwargs):
        av = _argv_list(argv)
        exe = Path(av[0]).name.lower() if av else ""
        if exe == "helm" and len(av) > 1 and av[1] == "template":
            return real_run(argv, *args, **kwargs)
        if exe in _PLATFORM_COMMANDS:
            raise AssertionError(
                "deploy 테스트가 mock 되지 않은 플랫폼 명령을 호출했습니다: "
                + " ".join(av)
                + " — AWS/클러스터/Terraform/docker 경계를 명시적으로 mock 하세요")
        if any(marker in part for part in av for marker in _PROVISIONER_MARKERS):
            raise AssertionError(
                "deploy 테스트가 mock 되지 않은 AgentCore/provisioner를 실행했습니다: "
                + " ".join(av)
                + " — 프로비저닝 경계를 명시적으로 mock 하세요")
        return real_run(argv, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", guarded_run)
