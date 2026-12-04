# Copyright 2026 © Amazon.com and Affiliates: This deliverable is considered Developed Content as defined in the AWS Service Terms.

"""Manage the inbound federation Lambda and its User Pool attachment."""

import json
import tempfile
import time
from collections import Counter
from pathlib import Path

from .saml_email_handler import VERIFICATION_CLAIM, email_hash
from .i18n import tr


POOL_TYPE = "AWS::Cognito::UserPool"


def providers(infra):
    name = infra.cognito_saml_trusted_email_provider
    if not name:
        return infra.cognito_saml
    provider = infra.cognito_saml[name]
    mapping = {**provider["attribute_mapping"], "email_verified": VERIFICATION_CLAIM}
    return {**infra.cognito_saml, name: {**provider, "attribute_mapping": mapping}}


def _duplicate_email_hashes(users, provider):
    counts = Counter()
    federated = set()
    prefix = provider.casefold() + "_"
    for user in users:
        email = next((a["Value"] for a in user.get("Attributes", [])
                      if a["Name"] == "email"), "")
        if not email.strip():
            continue
        key = email_hash(email)
        counts[key] += 1
        if user["Username"].casefold().startswith(prefix):
            federated.add(key)
    return sorted(key for key in federated if counts[key] > 1)


def _template(name, pool_id, pool_arn, account, provider, mail_claim, excluded=()):
    return {"Resources": {
        "Role": {"Type": "AWS::IAM::Role", "Properties": {
            "AssumeRolePolicyDocument": {"Version": "2012-10-17", "Statement": [{
                "Effect": "Allow", "Principal": {"Service": "lambda.amazonaws.com"},
                "Action": "sts:AssumeRole",
            }]},
            "Policies": [{
                "PolicyName": "logs",
                "PolicyDocument": {"Version": "2012-10-17", "Statement": [
                    {"Effect": "Allow", "Action": "logs:CreateLogGroup",
                     "Resource": {"Fn::Sub": "arn:aws:logs:${AWS::Region}:${AWS::AccountId}:*"}},
                    {"Effect": "Allow", "Action": ["logs:CreateLogStream", "logs:PutLogEvents"],
                     "Resource": {"Fn::Sub": "arn:aws:logs:${AWS::Region}:${AWS::AccountId}:log-group:/aws/lambda/" + name + ":*"}},
                ]},
            }],
        }},
        "Function": {"Type": "AWS::Lambda::Function", "Properties": {
            "FunctionName": name,
            "Handler": "index.handler",
            "Runtime": "python3.12",
            "Role": {"Fn::GetAtt": ["Role", "Arn"]},
            "Timeout": 3,
            "Environment": {"Variables": {
                "USER_POOL_ID": pool_id,
                "SAML_PROVIDER": provider,
                "SAML_MAIL_CLAIM": mail_claim,
                "EXCLUDED_EMAIL_HASHES": ",".join(excluded),
            }},
            "Code": {"ZipFile": Path(__file__).with_name("saml_email_handler.py").read_text()},
        }},
        "InvokeFromPool": {"Type": "AWS::Lambda::Permission", "Properties": {
            "FunctionName": {"Ref": "Function"},
            "Action": "lambda:InvokeFunction",
            "Principal": "cognito-idp.amazonaws.com",
            "SourceAccount": account,
            "SourceArn": pool_arn,
        }},
    }}


def _patch_attachment(aws, pool_args, config, wanted):
    path = "/LambdaConfig/InboundFederation"
    if wanted is None:
        patch = [{"op": "remove", "path": path}]
    elif config is None:
        patch = [{"op": "add", "path": "/LambdaConfig", "value": {"InboundFederation": wanted}}]
    else:
        patch = [{"op": "add", "path": path, "value": wanted}]
    result = aws(["cloudcontrol", "update-resource", *pool_args,
                  "--patch-document", json.dumps(patch)])["ProgressEvent"]
    deadline = time.monotonic() + 180
    while result["OperationStatus"] in {"PENDING", "IN_PROGRESS"} and time.monotonic() < deadline:
        time.sleep(3)
        result = aws(["cloudcontrol", "get-resource-request-status",
                      "--request-token", result["RequestToken"]])["ProgressEvent"]
    if result["OperationStatus"] != "SUCCESS":
        raise SystemExit(tr('Cognito Inbound Federation 변경 상태: {0} {1} {2}', 'Cognito Inbound Federation change status: {0} {1} {2}', result['OperationStatus'], result.get('ErrorCode', ''), result.get('StatusMessage', '')))


def _configuration(aws, pool_args, function_arn):
    resource = aws(["cloudcontrol", "get-resource", *pool_args])["ResourceDescription"]
    config = json.loads(resource["Properties"]).get("LambdaConfig")
    current = (config or {}).get("InboundFederation")
    if current and current.get("LambdaArn") != function_arn:
        raise SystemExit(tr('User Pool에 별도로 관리되는 Inbound Federation 트리거가 있습니다.', 'There is a separately managed Inbound Federation trigger in the User Pool.'))
    return config, current


def reconcile(cfg, pool_id):
    provider = cfg.infra.cognito_saml_trusted_email_provider
    if provider is None:
        return
    if not pool_id or not pool_id.startswith(f"{cfg.aws.region}_"):
        raise SystemExit(tr('SAML 이메일 검증에 사용할 리전의 Terraform Cognito User Pool ID가 없습니다.', 'There is no Terraform Cognito User Pool ID in your region to use for SAML email validation.'))

    from . import bootstrap

    def aws(args):
        return json.loads(bootstrap._aws(args, cfg.aws.region).stdout)

    pool = aws(["cognito-idp", "describe-user-pool", "--user-pool-id", pool_id])["UserPool"]
    pool_arn = pool["Arn"]
    _, partition, _, region, account, _ = pool_arn.split(":", 5)
    caller_account = bootstrap.account_id(region)
    if account != caller_account or (cfg.aws.account_id and cfg.aws.account_id != account):
        raise SystemExit(tr('SAML 이메일 검증 대상 User Pool의 AWS 계정이 배포 계정과 다릅니다.', 'The AWS account for the SAML email validation target User Pool is different from the deployment account.'))
    name = "gateway-saml-email-" + pool_id.replace("_", "-")
    function_arn = f"arn:{partition}:lambda:{region}:{account}:function:{name}"
    pool_args = ["--type-name", POOL_TYPE, "--identifier", pool_id]
    config, current = _configuration(aws, pool_args, function_arn)
    if not provider:
        if current:
            _patch_attachment(aws, pool_args, config, None)
        return

    idp = aws(["cognito-idp", "describe-identity-provider", "--user-pool-id", pool_id,
               "--provider-name", provider])["IdentityProvider"]
    mapping = idp["AttributeMapping"]
    mail_claim = cfg.infra.cognito_saml[provider]["attribute_mapping"]["email"]
    if (idp["ProviderType"] != "SAML" or mapping.get("email") != mail_claim
            or mapping.get("email_verified") != VERIFICATION_CLAIM):
        raise SystemExit(tr('Cognito SAML 이메일 매핑을 확인할 수 없습니다. NDS Terraform 적용 결과를 확인하세요.', 'Cognito SAML email mapping could not be verified. Check the results of applying NDS Terraform.'))

    users = aws(["cognito-idp", "list-users", "--user-pool-id", pool_id])["Users"]
    excluded = _duplicate_email_hashes(users, provider)

    with tempfile.TemporaryDirectory() as directory:
        template = Path(directory) / "template.json"
        template.write_text(json.dumps(_template(name, pool_id, pool_arn, account, provider,
                                                mail_claim, excluded)))
        command = ["aws", "cloudformation", "deploy", "--region", region, "--stack-name", name,
                   "--template-file", str(template), "--capabilities", "CAPABILITY_IAM",
                   "--no-fail-on-empty-changeset"]
        result = bootstrap._quiet(command, timeout=600)
        if result.returncode:
            raise SystemExit(tr('SAML 이메일 Lambda 스택 적용 실패: {0}', 'SAML Email Lambda Stack Apply Failed: {0}', result.stderr.strip()))

    wanted = {"LambdaArn": function_arn, "LambdaVersion": "V1_0"}
    config, current = _configuration(aws, pool_args, function_arn)
    if current != wanted:
        _patch_attachment(aws, pool_args, config, wanted)

    updated = aws(["cognito-idp", "describe-user-pool", "--user-pool-id", pool_id])["UserPool"]
    if updated.get("LambdaConfig", {}).get("InboundFederation") != wanted:
        raise SystemExit(tr('Cognito Inbound Federation 연결 결과가 요청한 설정과 다릅니다.', 'Cognito Inbound Federation connection results are different from the requested settings.'))
    print(tr('Cognito Inbound Federation: {0} 이메일 검증 연결 확인 · 중복 주소 {1}개 제외', 'Cognito Inbound Federation: {0} email verification connection confirmed · {1} duplicate addresses excluded', provider, len(excluded)))
