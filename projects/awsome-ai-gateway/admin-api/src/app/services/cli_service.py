# Copyright 2026 © Amazon.com and Affiliates: This deliverable is considered Developed Content as defined in the AWS Service Terms.

from __future__ import annotations

import fnmatch
import hashlib
import re
import uuid
from datetime import date
from decimal import Decimal
from urllib.parse import parse_qs, urlparse

import httpx
import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.cache_invalidation import bump_budget_generation_and_delete
from app.core.auth import CurrentUser
from app.core.config import get_settings
from app.core.exceptions import ForbiddenError, STSVerificationError
from app.models.auth import User, UserRole
from app.models.budget import BudgetConfig, BudgetPolicy, BudgetScope, PeriodType
from app.repositories.budget_repository import BudgetRepository
from app.repositories.user_repository import UserRepository
from app.schemas.cli import SetupRequest, SetupResponse, ToolConfig, VirtualKeyIssueRequest, VirtualKeyIssueResponse
from app.services.key_service import KeyService

logger = structlog.get_logger()

# IAM Arn patterns:
#   SSO:      arn:aws:sts::{account}:assumed-role/{role_name}/{session_name}
#   IAM user: arn:aws:iam::{account}:user/{user_name}
ARN_ASSUMED_ROLE = re.compile(r"arn:aws:sts::(\d+):assumed-role/([^/]+)/(.+)")
ARN_IAM_USER = re.compile(r"arn:aws:iam::(\d+):user/(.+)")


class CLIService:
    def __init__(self, key_service: KeyService) -> None:
        self._key_service = key_service

    async def verify_sts_and_issue_key(
        self,
        session: AsyncSession,
        *,
        redis=None,
        data: VirtualKeyIssueRequest,
        ip_address: str = "0.0.0.0",
        request_id: str = "",
    ) -> VirtualKeyIssueResponse:
        settings = get_settings()

        # ── SSRF Prevention: validate STS URL host ──
        parsed = urlparse(data.sts_request.url)
        # http://sts.*.amazonaws.com 도 호스트 allowlist 를 통과하므로 scheme 을
        # 별도로 강제한다 — 평문 STS 요청은 경로상 공격자가 위조
        # GetCallerIdentityResponse 로 응답해 허용 계정/롤 ARN 을 주장할 수 있다.
        if parsed.scheme != "https":
            raise STSVerificationError("STS URL must use https")
        host = parsed.hostname or ""
        allowed_hosts = {f"sts.{r}.amazonaws.com" for r in settings.ALLOWED_STS_REGIONS}
        allowed_hosts.add("sts.amazonaws.com")  # global endpoint
        if host not in allowed_hosts:
            raise STSVerificationError(f"STS URL host not allowed: {host}")

        # Validate Action=GetCallerIdentity only
        qs = parse_qs(parsed.query)
        action = qs.get("Action", [None])[0]
        if action != "GetCallerIdentity":
            raise STSVerificationError("Only GetCallerIdentity action is allowed")

        # ── Forward pre-signed request to AWS STS ──
        # Presigned URL (query-string auth): GET without headers
        # Header-signed request (SigV4): POST with Authorization header
        is_presigned = "X-Amz-Signature" in parsed.query
        import os
        ca_bundle = os.environ.get("SSL_CERT_FILE", True)
        async with httpx.AsyncClient(timeout=10.0, verify=ca_bundle) as client:
            try:
                if is_presigned:
                    resp = await client.get(data.sts_request.url)
                else:
                    resp = await client.post(
                        data.sts_request.url,
                        headers=data.sts_request.headers,
                    )
            except httpx.RequestError as e:
                raise STSVerificationError(f"STS request failed: {e}")

        if resp.status_code != 200:
            raise STSVerificationError(f"STS returned status {resp.status_code}")
        # 위조/이상 응답의 거대 본문이 defusedxml 파서에 그대로 들어가는 것을 막는다
        # (정상 GetCallerIdentity 응답은 수백 바이트다).
        if len(resp.content) > 256 * 1024:
            raise STSVerificationError("STS response too large")

        # Parse STS XML response to extract Arn
        arn = self._extract_arn_from_sts_response(resp.text)
        if not arn:
            raise STSVerificationError("Could not extract Arn from STS response")

        # ── IAM identity check ──
        match_role = ARN_ASSUMED_ROLE.match(arn)
        match_user = ARN_IAM_USER.match(arn)

        account_id = ""
        if match_role:
            account_id = match_role.group(1)
            role_name = match_role.group(2)
            session_name = match_role.group(3)
        elif match_user:
            account_id = match_user.group(1)
            role_name = None  # IAM users don't have a role name
            session_name = match_user.group(2)
        else:
            raise STSVerificationError(f"Unexpected Arn format: {arn}")

        # ⚠️ 계정 검증 — role 이름 비교만으로는 부족하다: 공격자가 자기 AWS
        #    계정에 'admin' 같은 allowlist 이름의 role 을 만들거나 IAM user 로
        #    (role_name=None → role 검사 우회) 들어오면 임의 외부 계정이 VK 를
        #    발급받아 이 게이트웨이의 Bedrock 비용을 쓸 수 있었다.
        #
        #    빈 allowlist 는 **거부**(fail-closed)다 — 과거엔 "비어 있으면 미적용"
        #    이라 설정 누락된 배포가 임의 AWS 계정에 VK + 자동 프로비저닝을 허용했다
        #    (R16). install-eks.sh 는 배포자 계정을 자동 주입하므로 정상 배포는
        #    항상 비어있지 않다.
        if not settings.ALLOWED_AWS_ACCOUNTS:
            raise ForbiddenError(
                "AWS account allowlist is empty — CLI login is disabled. "
                "Set aws.allowedAwsAccounts (install-eks.sh 주입 항목)."
            )
        if account_id not in settings.ALLOWED_AWS_ACCOUNTS:
            raise ForbiddenError(f"AWS account not allowed: {account_id}")

        # ⚠️ role allowlist 도 빈 리스트는 **거부**(fail-closed)다 — 과거엔
        #    `if settings.ALLOWED_IAM_ROLES:` 만 검사해 비어 있으면 역할 검사와
        #    IAM-user 거부가 통째로 스킵돼, 허용 계정 안의 임의 assumed-role
        #    (EC2 인스턴스 role·Lambda role·CI role)이나 IAM user 가 VK 를
        #    발급받을 수 있었다(R16-M2). 차트 NOTES 도 "비어 있으면 전량 거부" 를
        #    명시한다.
        if not settings.ALLOWED_IAM_ROLES:
            raise ForbiddenError(
                "IAM role allowlist is empty — CLI login is disabled. "
                "Set aws.allowedIamRoles."
            )
        # IAM user ARN(role_name=None)은 role 검사 자체를 우회할 수 있어 항상 거부.
        if role_name is None:
            raise ForbiddenError("IAM user identities are not allowed")
        # allowlist 항목은 bare role 이름(정확) 또는 `*` 와일드카드 패턴 —
        # `TeamLead*` 같은 prefix 패턴과 role ARN 형태 모두 매칭한다. 정확
        # `in` 비교만 하면 wildcard/ARN 항목이 영구 불일치로 죽는다.
        role_arn = f"arn:aws:iam::{account_id}:role/{role_name}"
        if not any(
            fnmatch.fnmatchcase(role_name, allowed)
            or fnmatch.fnmatchcase(role_arn, allowed)
            for allowed in settings.ALLOWED_IAM_ROLES
        ):
            raise ForbiddenError(f"IAM role not allowed: {role_name}")

        # ── Auto-provisioning ──
        user_repo = UserRepository(session)
        user = await user_repo.get_by_sso_subject(arn)

        if user is None:
            # ⚠️ session_name 은 미검증 호출자 입력이다 — "@corp.com" 형태로 지으면
            #    신뢰 컬럼 users.email 에 피해자 이메일이 들어가 email-squatting 이
            #    된다(나중에 피해자의 verified-email rebind 시 행+VK 통째 이관).
            #    ARN 해시 기반 합성 주소로 저장해 어떤 실제 이메일과도 충돌하지
            #    않게 한다(OIDC 의 {sub}@unknown 과 같은 계약).
            email = f"sts-{hashlib.sha256(arn.encode()).hexdigest()[:16]}@unknown"
            user = User(
                id=uuid.uuid4(),
                email=email,
                display_name=session_name,
                role=UserRole.DEVELOPER,
                sso_subject=arn,
                team_id=uuid.UUID(settings.DEFAULT_TEAM_ID) if settings.DEFAULT_TEAM_ID else None,
                is_active=True,
            )
            user = await user_repo.create_user(user)
            logger.info("cli.user_auto_provisioned", user_id=str(user.id), email=email, role="DEVELOPER")

            # Create default budget
            if settings.DEFAULT_USER_BUDGET_USD > 0 and settings.DEFAULT_TEAM_ID:
                budget_repo = BudgetRepository(session)
                budget = BudgetConfig(
                    id=uuid.uuid4(),
                    scope=BudgetScope.USER,
                    scope_id=user.id,
                    max_budget_usd=Decimal(str(settings.DEFAULT_USER_BUDGET_USD)),
                    period_type=PeriodType.MONTHLY,
                    policy=BudgetPolicy.HARD_BLOCK,
                    allocated_by=user.id,
                    effective_from=date.today(),
                    is_active=True,
                )
                await budget_repo.upsert_config(budget)

        if not user.is_active:
            raise ForbiddenError("User account is deactivated")

        # ── Issue VK ──
        actor = CurrentUser(
            user_id=user.id,
            email=user.email,
            role=user.role,
            team_id=user.team_id,
        )
        key_result = await self._key_service.issue_key(
            session,
            user_id=user.id,
            actor=actor,
            sso_session_expires_at=data.sso_session_expires_at,
            ip_address=ip_address,
            request_id=request_id,
            user=user,  # STS 경로도 같은 session 의 user 객체 재사용 (issue_key 내부 재조회 skip)
            kind="sts",
        )

        # Gather rate limit / budget info for response
        budget_repo = BudgetRepository(session)
        user_budget = await budget_repo.get_first_active_config(BudgetScope.USER, user.id)

        # ── Cache budget config and model configs in Redis for Gateway Proxy ──
        if redis is not None:
            # issue_key 가 세션에 유저/예산/키를 함께 flush 하므로, 이 warm-write
            # 는 outer commit 뒤로 지연한다 — 커밋 전 SET 은 롤백 시 미커밋 예산을
            # ≤TTL 동안 광고한다.
            from app.core.budget_cache import defer_redis_write_until_commit

            await defer_redis_write_until_commit(
                session,
                lambda: self._cache_for_gateway(redis, user, user_budget),
            )

        return VirtualKeyIssueResponse(
            virtual_key=key_result.virtual_key or "",
            expires_at=key_result.expires_at,
            gateway_endpoint=f"http://gateway-proxy:8000",
            otel_endpoint="",
            user_id=str(user.id),
            team_id=str(user.team_id) if user.team_id else None,
            max_budget_usd=user_budget.max_budget_usd if user_budget else None,
            used_usd=None,
            tpm_limit=None,
            rpm_limit=None,
        )

    def get_setup_config(self, data: SetupRequest) -> SetupResponse:
        tool_configs: dict[str, ToolConfig] = {}
        for tool in data.detected_tools:
            if tool == "claude-code":
                tool_configs[tool] = ToolConfig(type="bedrock", use_api_key_helper=True)
            else:
                tool_configs[tool] = ToolConfig(type="openai", auth="jwt")

        return SetupResponse(
            bedrock_endpoint="http://gateway-proxy:8000",
            openai_endpoint="http://gateway-proxy:8000/v1",
            otel_endpoint="",
            tool_configs=tool_configs,
        )

    @staticmethod
    async def _cache_for_gateway(redis, user, user_budget) -> None:
        """Invalidate the user's budget config cache for Gateway Proxy."""

        # ⚠️ 이 키는 SET 하지 않는다 — DEL 만 한다(H3).
        #    ``budget:config:user:{uid}`` 는 총액 필드와 ``app_clients`` 게이트를
        #    공유하는데, 로그인 경로의 SET 은 세 가지로 깨졌다: app_clients 없는
        #    페이로드로 클로버, 하드코딩 thresholds [80,90,100] 으로 운영자 설정
        #    덮어쓰기, admin 커밋 후 DEL 과의 순서 경합으로 stale 스냅샷 잔류.
        #    게이트웨이는 키 미스 시 ``ensure_config_cached`` 로 DB 에서 완전한
        #    설정을 원자 재도출하므로 DEL 만 하면 된다 — 오래된 버전이 남긴
        #    TTL 없는 잔존 키도 이 경로에서 자가치유된다.
        if user_budget:
            try:
                await bump_budget_generation_and_delete(redis, [f"budget:config:user:{{{user.id}}}"])
            except Exception:
                logger.warning("cli_budget_config_invalidate_failed", user_id=str(user.id))

        # NOTE: Model config Redis cache 는 gateway-proxy 의 router_service 가 DB 에서
        # 동적으로 로드하여 관리 (ModelConfigSchema 포맷). admin-api 가 여기서 미리 넣던
        # 하드코딩 fallback 은 옛 스키마 (`model_id` / `api_format: "BEDROCK"` / `status: "active"`)
        # 를 쓰고 있어, gateway-proxy 가 read 시 ModelConfigSchema validation 실패 → 401.
        # 이미 정상 DB seed 가 있으므로 이 fallback populate 는 제거.

    @staticmethod
    def _extract_arn_from_sts_response(xml_text: str) -> str | None:
        # Use defusedxml instead of stdlib xml.etree.
        # EN: stdlib `xml.etree` is vulnerable to XML attacks (XXE, billion
        #     laughs, external entity expansion). The XML we parse here is
        #     the response body of an STS GetCallerIdentity call signed by
        #     the operator, but a man-in-the-middle or compromised STS
        #     endpoint could in principle inject malicious XML. defusedxml
        #     disables entity resolution and DTD loading by default and is
        #     the standard hardened drop-in replacement.
        # KO: stdlib `xml.etree` 는 XML 공격(XXE, billion laughs, 외부
        #     엔티티 확장)에 취약합니다. 여기서 파싱하는 XML 은 운영자가
        #     서명한 STS GetCallerIdentity 호출의 응답이지만, 중간자 공격
        #     또는 STS endpoint 가 변조될 가능성을 고려해 강화된
        #     drop-in replacement 인 defusedxml 을 사용합니다. defusedxml
        #     은 기본적으로 엔티티 resolution 과 DTD 로딩을 비활성화합니다.
        from defusedxml import ElementTree as ET
        from xml.etree.ElementTree import ParseError

        try:
            root = ET.fromstring(xml_text)
            ns = {"sts": "https://sts.amazonaws.com/doc/2011-06-15/"}
            arn_elem = root.find(".//sts:Arn", ns)
            if arn_elem is not None and arn_elem.text:
                return arn_elem.text
            # Try without namespace
            arn_elem = root.find(".//{*}Arn")
            if arn_elem is not None and arn_elem.text:
                return arn_elem.text
        except ParseError:
            pass
        return None
