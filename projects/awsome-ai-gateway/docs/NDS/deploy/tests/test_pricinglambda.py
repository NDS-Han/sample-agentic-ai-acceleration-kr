# Copyright 2026 © Amazon.com and Affiliates: This deliverable is considered Developed Content as defined in the AWS Service Terms.
"""pricinglambda — LiteLLM 단가 Lambda 프로비저닝 단위 테스트."""
import types

import pytest

from deploy import pricinglambda


class _NoSuch(Exception):
    pass


class _NotFound(Exception):
    pass


class FakeIam:
    def __init__(self):
        self.exceptions = types.SimpleNamespace(NoSuchEntityException=_NoSuch)
        self.roles = {}
        self.attached = []
        self.inline = {}

    def get_role(self, RoleName):
        if RoleName not in self.roles:
            raise _NoSuch(RoleName)
        return {"Role": self.roles[RoleName]}

    def create_role(self, RoleName, **kw):
        self.roles[RoleName] = kw

    def attach_role_policy(self, RoleName, PolicyArn):
        self.attached.append((RoleName, PolicyArn))

    def list_attached_role_policies(self, RoleName):
        return {"AttachedPolicies": [
            {"PolicyArn": arn} for (r, arn) in self.attached
            if r == RoleName]}

    def update_assume_role_policy(self, RoleName, PolicyDocument):
        if RoleName not in self.roles:
            raise _NoSuch(RoleName)

    def put_role_policy(self, RoleName, PolicyName, PolicyDocument):
        self.inline[(RoleName, PolicyName)] = PolicyDocument

    def get_role_policy(self, RoleName, PolicyName):
        if (RoleName, PolicyName) not in self.inline:
            raise _NoSuch(PolicyName)

    def delete_role_policy(self, RoleName, PolicyName):
        self.inline.pop((RoleName, PolicyName), None)

    def detach_role_policy(self, RoleName, PolicyArn):
        try:
            self.attached.remove((RoleName, PolicyArn))
        except ValueError:
            raise _NoSuch(PolicyArn)

    def list_role_policies(self, RoleName):
        return {"PolicyNames": [p for (r, p) in self.inline if r == RoleName]}

    def get_paginator(self, _name):
        iam = self
        class _P:
            def paginate(self, RoleName):
                return [{"PolicyNames": [
                    p for (r, p) in iam.inline if r == RoleName]}]
        return _P()

    def delete_role(self, RoleName):
        self.roles.pop(RoleName, None)

    def get_waiter(self, _):
        return types.SimpleNamespace(wait=lambda **k: None)


class FakeLambda:
    def __init__(self):
        self.exceptions = types.SimpleNamespace(
            ResourceNotFoundException=_NotFound)
        self.functions = {}
        self.calls = []

    def get_function(self, FunctionName):
        if FunctionName not in self.functions:
            raise _NotFound(FunctionName)
        return {"Configuration": self.functions[FunctionName]}

    def create_function(self, **kw):
        self.functions[kw["FunctionName"]] = kw
        self.calls.append("create")

    def update_function_code(self, **kw):
        self.calls.append("update_code")

    def update_function_configuration(self, **kw):
        self.calls.append("update_config")
        self.config_kw = kw

    def delete_function(self, FunctionName):
        self.functions.pop(FunctionName, None)

    def get_waiter(self, _):
        return types.SimpleNamespace(wait=lambda **k: None)


class FakeSts:
    def get_caller_identity(self):
        return {"Account": "123456789012"}


@pytest.fixture
def fakes(monkeypatch):
    lam, iam = FakeLambda(), FakeIam()
    monkeypatch.setattr(pricinglambda, "_clients",
                        lambda region: (lam, iam, FakeSts()))
    monkeypatch.setattr("time.sleep", lambda s: None)
    return lam, iam


def _cfg(**over):
    from deploy import schema
    doc = {
        "version": 1, "env": "dev",
        "aws": {"region": "ap-northeast-2", "account_id": "123456789012"},
        "deploy": {"target": "eks", "size_tier": "t3"},
        "features": {"notifications": {"provider": "mock"},
                     "pricing_lambda": True},
        "images": {"tag": "v1"},
    }
    doc.update(over)
    return schema.from_dict(doc)


def test_ensure_creates_role_fn_and_invoke_policy(fakes, tmp_path):
    lam, iam = fakes
    (tmp_path / "litellm-pricing-lambda").mkdir()
    (tmp_path / "litellm-pricing-lambda/lambda_function.py").write_text("x=1")
    fn = pricinglambda.ensure(
        _cfg(), tmp_path,
        admin_role_arn="arn:aws:iam::123456789012:role/llm-gateway-dev-admin-api")
    assert fn == "llm-gateway-dev-litellm-pricing"
    assert "create" in lam.calls
    # role 은 BasicExecutionRole 만 — DB/Secret 접근 없음 (ops 와 동일)
    assert iam.attached == [("llm-gateway-dev-litellm-pricing",
                           pricinglambda.BASIC_EXEC)]
    pol = iam.inline[("llm-gateway-dev-admin-api",
                      pricinglambda.INVOKE_POLICY)]
    assert "InvokeFunction" in pol
    assert "function:llm-gateway-dev-litellm-pricing" in pol


def test_ensure_existing_fn_updates_code_only(fakes, tmp_path):
    lam, iam = fakes
    lam.functions["llm-gateway-dev-litellm-pricing"] = {
        "Description": "llm-gateway pricing"}
    iam.roles["llm-gateway-dev-litellm-pricing"] = {
        "Description": "llm-gateway pricing"}
    (tmp_path / "litellm-pricing-lambda").mkdir()
    (tmp_path / "litellm-pricing-lambda/lambda_function.py").write_text("x=1")
    pricinglambda.ensure(_cfg(), tmp_path, attach_invoke=False)
    assert "create" not in lam.calls
    assert "update_code" in lam.calls
    # api.litellm.ai 종료 — cost-map URL 이 env 로 관리된다 (전체 교체 의도)
    env = lam.config_kw["Environment"]["Variables"]
    assert env["LITELLM_COST_MAP_URL"].endswith(
        "model_prices_and_context_window.json")


def test_cost_map_url_is_tag_pinned():
    """상류 main 추적은 배포마다 단가 소스가 조용히 바뀐다 — 릴리스 태그 핀."""
    url = pricinglambda.FN_ENV["LITELLM_COST_MAP_URL"]
    assert "/main/" not in url
    assert url.endswith("model_prices_and_context_window.json")


def test_ensure_sets_cost_map_env_on_create(fakes, tmp_path):
    lam, _ = fakes
    (tmp_path / "litellm-pricing-lambda").mkdir()
    (tmp_path / "litellm-pricing-lambda/lambda_function.py").write_text("x=1")
    pricinglambda.ensure(_cfg(), tmp_path)
    env = lam.functions["llm-gateway-dev-litellm-pricing"][
        "Environment"]["Variables"]
    assert "LITELLM_COST_MAP_URL" in env


def test_ensure_failure_is_graceful_empty(fakes, tmp_path):
    lam, iam = fakes
    (tmp_path / "litellm-pricing-lambda").mkdir()
    (tmp_path / "litellm-pricing-lambda/lambda_function.py").write_text("x=1")
    def boom(**kw):
        raise RuntimeError("AccessDenied")
    lam.create_function = boom
    assert pricinglambda.ensure(_cfg(), tmp_path) == ""


def test_ensure_missing_source_returns_empty(fakes, tmp_path):
    assert pricinglambda.ensure(_cfg(), tmp_path) == ""


def test_teardown_removes_in_order(fakes):
    lam, iam = fakes
    lam.functions["llm-gateway-dev-litellm-pricing"] = {
        "Description": "llm-gateway pricing"}
    iam.roles["llm-gateway-dev-litellm-pricing"] = {
        "Description": "llm-gateway pricing"}
    iam.inline[("llm-gateway-dev-admin-api",
                pricinglambda.INVOKE_POLICY)] = "{}"
    ok = pricinglambda.teardown(
        _cfg(),
        admin_role_arn="arn:aws:iam::123456789012:role/llm-gateway-dev-admin-api")
    assert ok
    assert not lam.functions
    assert not iam.roles
    assert not iam.inline


def test_teardown_idempotent_on_empty(fakes):
    assert pricinglambda.teardown(_cfg()) is True


def test_status_keeps_language_neutral_internal_values(monkeypatch):
    """로직 비교용 상태값은 화면 언어와 무관하게 base 내부값을 유지한다."""
    def no_clients(region):
        raise RuntimeError("no boto3")
    monkeypatch.setattr(pricinglambda, "_clients", no_clients)
    monkeypatch.setattr("deploy.i18n._LANG", "en")
    assert pricinglambda.status("ap-northeast-2", "dev") == {
        "function": "미배포", "role": "미생성", "invoke": "미부여"}


def test_status_display_translates_only_at_print_time(monkeypatch):
    monkeypatch.setattr("deploy.i18n._LANG", "en")
    assert pricinglambda.display_status("미배포") == "not deployed"
    assert pricinglambda.display_status("조회 실패") == "lookup failed"
    assert pricinglambda.display_status("Active") == "Active"
    monkeypatch.setattr("deploy.i18n._LANG", "ko")
    assert pricinglambda.display_status("미배포") == "미배포"
