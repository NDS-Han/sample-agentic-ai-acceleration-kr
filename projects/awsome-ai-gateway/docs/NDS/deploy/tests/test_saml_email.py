# Copyright 2026 © Amazon.com and Affiliates: This deliverable is considered Developed Content as defined in the AWS Service Terms.

import json
from types import SimpleNamespace

import pytest

from deploy import saml_email, saml_email_handler, schema


POOL = "ap-south-1_Example"
ACCOUNT = "123456789012"
PROVIDER = "SSIR-SAML"
MAIL = "http://schemas.sec.com/2018/05/identity/claims/Mail"
GROUPS = "http://schemas.sec.com/2018/05/identity/claims/DM"


@pytest.fixture
def federation_event(monkeypatch):
    monkeypatch.setenv("USER_POOL_ID", POOL)
    monkeypatch.setenv("SAML_PROVIDER", PROVIDER)
    monkeypatch.setenv("SAML_MAIL_CLAIM", MAIL)
    return {
        "triggerSource": "InboundFederation_ExternalProvider",
        "userPoolId": POOL,
        "request": {"providerName": PROVIDER, "providerType": "SAML",
                    "attributes": {"samlResponse": {
                        MAIL: "user@example.test", GROUPS: "SSIR_Claude_Users",
                    }}},
        "response": {},
    }


def test_only_signed_provider_mail_is_marked_verified(federation_event):
    result = saml_email_handler.handler(federation_event, None)
    assert result["response"]["userAttributesToMap"] == {
        MAIL: "user@example.test", GROUPS: "SSIR_Claude_Users",
        saml_email.VERIFICATION_CLAIM: "true",
    }


@pytest.mark.parametrize("field,value", [
    ("providerName", "Different-SAML"),
    ("providerType", "OIDC"),
])
def test_other_providers_pass_through(federation_event, field, value):
    federation_event["request"][field] = value
    assert saml_email_handler.handler(federation_event, None)["response"] == {}


@pytest.mark.parametrize("mail", [None, "", "user", ["user@example.test"], "a@b,c@d", "a\x00@b"])
def test_missing_or_ambiguous_mail_passes_through(federation_event, mail):
    federation_event["request"]["attributes"]["samlResponse"][MAIL] = mail
    assert saml_email_handler.handler(federation_event, None)["response"] == {}


def test_other_pool_passes_through(federation_event):
    federation_event["userPoolId"] = "ap-south-1_Other"
    assert saml_email_handler.handler(federation_event, None)["response"] == {}


def test_duplicate_mail_never_asserts_verification(federation_event, monkeypatch):
    saml = federation_event["request"]["attributes"]["samlResponse"]
    saml[saml_email.VERIFICATION_CLAIM] = "true"
    monkeypatch.setenv("EXCLUDED_EMAIL_HASHES", saml_email_handler.email_hash("USER@example.test"))
    mapped = saml_email_handler.handler(federation_event, None)["response"]["userAttributesToMap"]
    assert mapped == {MAIL: "user@example.test", GROUPS: "SSIR_Claude_Users"}


def test_detects_only_duplicate_addresses_that_involve_the_selected_provider():
    users = [
        {"Username": name, "Attributes": [{"Name": "email", "Value": email}]}
        for name, email in [
            ("ssir-saml_domain-user", "User@example.test"),
            ("SSIR-SAML_user", "user@example.test"),
            ("SSIR-SAML_single", "single@example.test"),
            ("local", "local@example.test"),
            ("Other_local", "local@example.test"),
        ]
    ]
    assert saml_email._duplicate_email_hashes(users, PROVIDER) == [
        saml_email_handler.email_hash("user@example.test"),
    ]


def test_overlay_preserves_existing_mappings_without_mutating_config():
    spec = {"attribute_mapping": {"email": MAIL, "custom:groups": GROUPS}}
    infra = schema.InfraConfig(cognito_saml={PROVIDER: spec, "Other": spec})
    assert saml_email.providers(infra) == infra.cognito_saml
    infra.cognito_saml_trusted_email_provider = PROVIDER
    rendered = saml_email.providers(infra)
    assert rendered[PROVIDER]["attribute_mapping"] == {
        "email": MAIL, "custom:groups": GROUPS, "email_verified": saml_email.VERIFICATION_CLAIM,
    }
    assert rendered["Other"] == spec and "email_verified" not in spec["attribute_mapping"]


@pytest.mark.parametrize("current,wanted,op", [({}, {"LambdaArn": "arn"}, "add"),
                                                ({"InboundFederation": {}}, None, "remove")])
def test_cloudcontrol_only_changes_the_inbound_trigger(current, wanted, op):
    def aws(args):
        patch = json.loads(args[args.index("--patch-document") + 1])
        assert [(item["op"], item["path"]) for item in patch] == [
            (op, "/LambdaConfig/InboundFederation"),
        ]
        return {"ProgressEvent": {"OperationStatus": "SUCCESS"}}

    saml_email._patch_attachment(aws, [], current, wanted)


def test_stack_can_only_be_invoked_by_its_user_pool():
    arn = f"arn:aws:cognito-idp:ap-south-1:{ACCOUNT}:userpool/{POOL}"
    template = saml_email._template("test", POOL, arn, ACCOUNT, PROVIDER, MAIL)
    permission = template["Resources"]["InvokeFromPool"]["Properties"]
    assert permission["SourceArn"] == arn and permission["SourceAccount"] == ACCOUNT
    # 로그 이외의 AWS 접근 권한은 없어야 한다 (로그 권한조차 없으면 장애 진단이 불가능)
    actions = [
        action
        for policy in template["Resources"]["Role"]["Properties"]["Policies"]
        for stmt in policy["PolicyDocument"]["Statement"]
        for action in (stmt["Action"] if isinstance(stmt["Action"], list) else [stmt["Action"]])
    ]
    assert sorted(actions) == ["logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents"]


def test_operator_managed_trigger_is_preserved():
    def aws(args):
        live = {"LambdaConfig": {"InboundFederation": {"LambdaArn": "other"}}}
        return {"ResourceDescription": {"Properties": json.dumps(live)}}

    with pytest.raises(SystemExit, match="별도로 관리"):
        saml_email._configuration(aws, [], "owned")


def test_unconfigured_deploy_does_not_read_aws():
    cfg = SimpleNamespace(infra=schema.InfraConfig())
    saml_email.reconcile(cfg, None)
