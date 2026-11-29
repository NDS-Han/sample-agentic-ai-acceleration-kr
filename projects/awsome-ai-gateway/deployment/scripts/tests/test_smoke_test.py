#!/usr/bin/env python3

import contextlib
import io
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock

SCRIPT_DIR = Path(__file__).resolve().parents[1]
SMOKE_SCRIPT = SCRIPT_DIR / "smoke-test.sh"


def extract_bedrock_probe():
    source = SMOKE_SCRIPT.read_text(encoding="utf-8")
    match = re.search(r"cat <<'PYPROBE'\n(.*?)\nPYPROBE", source, re.S)
    if not match:
        raise AssertionError("PYPROBE heredoc not found in smoke-test.sh")
    return match.group(1) + "\n"


def smoke_rows(output):
    rows = []
    for line in output.splitlines():
        parts = line.split("|", 3)
        if len(parts) == 4 and parts[0] == "SMOKE":
            rows.append({"check": parts[1], "status": parts[2], "detail": parts[3]})
    return rows


def run_bedrock_probe(resolved_ips, vpc_cidrs):
    probe = extract_bedrock_probe()

    boto3 = types.ModuleType("boto3")
    botocore = types.ModuleType("botocore")
    botocore_config = types.ModuleType("botocore.config")

    class BotoConfig:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

    class FakeClient:
        def __init__(self, service):
            self.service = service

        def get_caller_identity(self):
            return {
                "Arn": "arn:aws:sts::123456789012:assumed-role/smoke-role/session",
                "Account": "123456789012",
            }

        def invoke_model(self, **kwargs):
            payload = {
                "content": [{"type": "text", "text": "PONG"}],
                "usage": {"input_tokens": 9, "output_tokens": 4},
                "stop_reason": "end_turn",
            }
            return {"body": io.BytesIO(json.dumps(payload).encode())}

    def boto_client(service, **kwargs):
        return FakeClient(service)

    boto3.client = boto_client
    botocore.__path__ = []
    botocore.config = botocore_config
    botocore_config.Config = BotoConfig

    def fake_getaddrinfo(host, port, family=0, *args):
        del host, family, args
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))
            for ip in resolved_ips
        ]

    env = {
        "AWS_REGION": "ap-northeast-2",
        "SMOKE_BEDROCK_MODEL_ID": "stub-model",
        "SMOKE_EXPECT_ROLE": "",
    }
    if vpc_cidrs is not None:
        env["SMOKE_VPC_CIDRS"] = vpc_cidrs
    stdout = io.StringIO()
    module_stubs = {
        "boto3": boto3,
        "botocore": botocore,
        "botocore.config": botocore_config,
    }
    with mock.patch.dict(sys.modules, module_stubs), \
            mock.patch.dict(os.environ, env), \
            mock.patch.object(socket, "getaddrinfo", side_effect=fake_getaddrinfo), \
            mock.patch.object(sys, "path", list(sys.path)), \
            contextlib.redirect_stdout(stdout):
        if vpc_cidrs is None:
            os.environ.pop("SMOKE_VPC_CIDRS", None)
        exec(compile(probe, "<bedrock-probe>", "exec"), {})
    return smoke_rows(stdout.getvalue())


class BedrockProbeDnsTests(unittest.TestCase):
    def dns_rows(self, rows):
        dns = [row for row in rows if row["check"].startswith("dns:")]
        self.assertEqual(
            {"dns:bedrock-runtime", "dns:sts", "dns:bedrock"},
            {row["check"] for row in dns},
        )
        return dns

    def assert_dns_status(self, rows, expected):
        dns = self.dns_rows(rows)
        self.assertEqual([expected] * 3, [row["status"] for row in dns])
        return dns

    def test_private_address_outside_vpc_cidr_fails(self):
        rows = run_bedrock_probe(["10.40.0.8"], "10.30.0.0/16")
        dns = self.assert_dns_status(rows, "FAIL")
        self.assertIn("outside", dns[0]["detail"].lower())

    def test_public_addressed_vpc_cidr_passes_when_answer_is_inside(self):
        rows = run_bedrock_probe(["107.97.130.15"], "107.97.128.0/20")
        self.assert_dns_status(rows, "PASS")

    def test_mixed_inside_and_other_private_network_answers_fail(self):
        rows = run_bedrock_probe(["10.30.0.8", "10.40.0.8"], "10.30.0.0/16")
        dns = self.assert_dns_status(rows, "FAIL")
        self.assertIn("outside", dns[0]["detail"].lower())

    def test_invalid_explicit_cidr_input_is_inconclusive(self):
        rows = run_bedrock_probe(["10.30.0.8"], "10.30.0.0/16,not-a-cidr")
        dns = self.assert_dns_status(rows, "WARN")
        for row in dns:
            self.assertIn("INCONCLUSIVE", row["detail"])

    def test_missing_cidr_input_is_inconclusive_not_private_pass(self):
        rows = run_bedrock_probe(["10.30.0.8"], None)
        dns = self.assert_dns_status(rows, "WARN")
        for row in dns:
            self.assertIn("INCONCLUSIVE", row["detail"])

    def test_secondary_vpc_cidr_passes(self):
        rows = run_bedrock_probe(["10.40.0.8"], "10.30.0.0/16,10.40.0.0/16")
        self.assert_dns_status(rows, "PASS")

    def test_ipv6_only_cidr_input_is_inconclusive_for_ipv4_answers(self):
        rows = run_bedrock_probe(["10.30.0.8"], "2001:db8::/32")
        dns = self.assert_dns_status(rows, "WARN")
        for row in dns:
            self.assertIn("INCONCLUSIVE", row["detail"])


KUBECTL_STUB = r'''#!/usr/bin/env python3
import json
import os
import sys

args = sys.argv[1:]

def log(extra=None):
    record = {"tool": "kubectl", "argv": args}
    if extra:
        record.update(extra)
    with open(os.environ["STUB_LOG"], "a", encoding="utf-8") as fh:
        fh.write(json.dumps(record) + "\n")

cmd = []
i = 0
while i < len(args):
    if args[i] == "--context":
        i += 2
        continue
    if args[i].startswith("--context="):
        i += 1
        continue
    cmd.append(args[i])
    i += 1

cluster_arn = "arn:aws:eks:ap-northeast-2:123456789012:cluster/llm-gateway-dev"
other_cluster_arn = "arn:aws:eks:us-east-1:123456789012:cluster/other-cluster"
contexts = [
    {"name": "other-context", "context": {"cluster": other_cluster_arn, "user": "stub"}},
    {"name": "llm-gateway-dev", "context": {"cluster": cluster_arn, "user": "stub"}},
]

if len(cmd) >= 2 and cmd[0] == "config" and cmd[1] == "current-context":
    log()
    print("other-context")
    raise SystemExit(0)

if len(cmd) >= 2 and cmd[0] == "config" and cmd[1] == "view":
    log()
    if "json" in cmd:
        print(json.dumps({"contexts": contexts}))
    elif "other-context" in "\n".join(cmd):
        print(other_cluster_arn)
    elif "llm-gateway-dev" in "\n".join(cmd):
        print(cluster_arn)
    else:
        print("")
    raise SystemExit(0)

if cmd and cmd[0] == "exec":
    joined = "\n".join(cmd)
    env_args = [arg for arg in cmd if arg.startswith("SMOKE_")]
    if env_args and "python" in cmd:
        stdin_text = sys.stdin.read()
        log({"stdin_len": len(stdin_text), "exec_env": env_args})
        print("SMOKE|exec|PASS|stub")
    else:
        log()
        if "/v1/models" in joined:
            print("401")
        elif "api/health" in joined:
            print("ok")
        elif "/health" in joined:
            print('{"status":"ok"}')
    raise SystemExit(0)

if len(cmd) >= 2 and cmd[0] == "get":
    log()
    resource = cmd[1]
    if resource in ("pods", "pod", "ingress", "ingresses"):
        print('{"items":[]}')
    elif resource in ("deploy", "deployment", "deployments"):
        if any("serviceAccountName" in arg for arg in cmd):
            print("")
        else:
            print('{"spec":{"template":{"spec":{"containers":[]}}}}')
    elif resource in ("sa", "serviceaccount", "serviceaccounts"):
        print("")
    else:
        print('{"items":[]}')
    raise SystemExit(0)

log()
'''

AWS_STUB = r'''#!/usr/bin/env python3
import json
import os
import sys

args = sys.argv[1:]
with open(os.environ["STUB_LOG"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps({"tool": "aws", "argv": args}) + "\n")

if args[:2] == ["eks", "describe-cluster"]:
    print("vpc-0123456789abcdef0")
elif args[:2] == ["ec2", "describe-vpcs"]:
    print(os.environ.get("STUB_VPC_CIDRS", "10.30.0.0/16"))
'''


class VpcCidrDiscoveryTests(unittest.TestCase):
    def run_smoke_with_stubs(self, extra_args, tmpdir):
        tmp = Path(tmpdir)
        bindir = tmp / "bin"
        bindir.mkdir()
        log_path = tmp / "calls.jsonl"
        for name, content in (("kubectl", KUBECTL_STUB), ("aws", AWS_STUB)):
            path = bindir / name
            path.write_text(content, encoding="utf-8")
            path.chmod(0o755)

        env = os.environ.copy()
        env["PATH"] = str(bindir) + os.pathsep + env.get("PATH", "")
        env["STUB_LOG"] = str(log_path)
        env["STUB_VPC_CIDRS"] = "10.30.0.0/16"
        env["AWS_DEFAULT_REGION"] = "us-east-1"
        env["SMOKE_SKIP_APP_PATH"] = "1"
        env.pop("AWS_REGION", None)
        env.pop("SMOKE_VPC_CIDRS", None)

        proc = subprocess.run(
            ["bash", str(SMOKE_SCRIPT)] + extra_args,
            env=env,
            text=True,
            capture_output=True,
            timeout=30,
        )
        calls = []
        if log_path.exists():
            calls = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
        return proc, calls

    def test_discovery_uses_cluster_arn_region_instead_of_default_region(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            proc, calls = self.run_smoke_with_stubs(
                ["--context", "llm-gateway-dev", "--with-bedrock"], tmpdir
            )
            self.assertEqual(0, proc.returncode, proc.stdout + proc.stderr)
            aws_calls = [call for call in calls if call["tool"] == "aws"]
            eks_calls = [call for call in aws_calls if call["argv"][:2] == ["eks", "describe-cluster"]]
            ec2_calls = [call for call in aws_calls if call["argv"][:2] == ["ec2", "describe-vpcs"]]
            self.assertTrue(eks_calls, "expected eks describe-cluster discovery call")
            self.assertTrue(ec2_calls, "expected ec2 describe-vpcs discovery call")
            for call in eks_calls + ec2_calls:
                self.assertIn("--region", call["argv"])
                region = call["argv"][call["argv"].index("--region") + 1]
                self.assertEqual("ap-northeast-2", region)
            self.assertIn("llm-gateway-dev", eks_calls[0]["argv"])

            exec_calls = [call for call in calls if call.get("exec_env")]
            self.assertTrue(exec_calls, "expected bedrock probe exec call")
            self.assertIn("SMOKE_VPC_CIDRS=10.30.0.0/16", exec_calls[0]["exec_env"])

    def test_no_aws_discovery_or_bedrock_probe_without_with_bedrock(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            proc, calls = self.run_smoke_with_stubs(["--context", "llm-gateway-dev"], tmpdir)
            self.assertEqual(0, proc.returncode, proc.stdout + proc.stderr)
            self.assertFalse([call for call in calls if call["tool"] == "aws"])
            self.assertFalse([call for call in calls if call.get("exec_env")])


if __name__ == "__main__":
    unittest.main()
