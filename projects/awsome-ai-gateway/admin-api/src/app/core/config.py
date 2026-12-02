# Copyright 2026 © Amazon.com and Affiliates: This deliverable is considered Developed Content as defined in the AWS Service Terms.

from __future__ import annotations

from functools import lru_cache
from typing import Annotated

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

# 흔히 쓰는 비-IANA 약어/레거시 alias → 정규 IANA 이름 힌트 (검증은 그대로 엄격하게
# 유지하되, 실수했을 때 바로 고칠 수 있도록 에러 메시지에 제안을 붙인다).
_TZ_ALIAS_HINTS: dict[str, str] = {
    "KST": "Asia/Seoul",
    "JST": "Asia/Tokyo",
    "IST": "Asia/Kolkata",
    "PST": "America/Los_Angeles",
    "PDT": "America/Los_Angeles",
    "EST": "America/New_York",
    "EDT": "America/New_York",
    "CST": "America/Chicago",
    "CDT": "America/Chicago",
    "MST": "America/Denver",
    "MDT": "America/Denver",
    "GMT": "UTC",
    "CET": "Europe/Berlin",
    "CEST": "Europe/Berlin",
    "BST": "Europe/London",
    "EST5EDT": "America/New_York",
    "PST8PDT": "America/Los_Angeles",
    "US/PACIFIC": "America/Los_Angeles",
    "US/EASTERN": "America/New_York",
    "US/CENTRAL": "America/Chicago",
    "US/MOUNTAIN": "America/Denver",
}


# 정규 IANA 이름의 지역 접두사. 이 밖의 이름("EST", "MST", "HST", "EST5EDT", "CET",
# "US/Pacific", "GMT" …)은 tzdata 의 레거시/backward 항목이라 **설치된 tzdata 에 따라
# 통과 여부가 갈린다** — Debian slim(런타임 이미지)은 tzdata 에 포함해 ZoneInfo 가
# 받아 주지만, tzdata-legacy 를 분리한 배포판에선 거부된다. 특히 "EST"/"MST"/"HST"
# 는 **DST 없는 고정 오프셋**이라 미국 배포가 America/New_York 대신 "EST" 를 쓰면
# 여름 내내 일·월 경계가 1시간 어긋난다. 그래서 ZoneInfo 로드 가능 여부와 별개로
# 모양부터 고정한다.
_IANA_AREAS = (
    "Africa", "America", "Antarctica", "Arctic", "Asia", "Atlantic",
    "Australia", "Europe", "Indian", "Pacific", "Etc",
)


def _is_canonical_iana_shape(v: str) -> bool:
    if v == "UTC":
        return True
    area, sep, rest = v.partition("/")
    return bool(sep and rest) and area in _IANA_AREAS


def _reporting_timezone_error(v: str) -> str:
    """REPORTING_TIMEZONE 검증 실패 메시지 — 흔한 실수(약어/레거시 alias/대소문자)에
    대해 정규 IANA 이름을 제안한다."""
    hint = _TZ_ALIAS_HINTS.get(v.strip().upper())
    if hint is None and v.upper() == "UTC" and v != "UTC":
        hint = "UTC"  # 대소문자 오타 (예: "utc")
    msg = f"Invalid REPORTING_TIMEZONE {v!r}: not a valid IANA timezone name"
    if hint:
        msg += f" (did you mean {hint!r}?)"
    msg += ". Use a canonical IANA name, e.g. 'Asia/Seoul', 'UTC', 'America/Los_Angeles'."
    return msg


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    @field_validator(
        "ALLOWED_STS_REGIONS", "ALLOWED_IAM_ROLES", "ALLOWED_AWS_ACCOUNTS",
        "ADMIN_EMAILS", "ADMIN_GROUPS",
        "CORS_ALLOW_ORIGINS",
        mode="before",
    )
    @classmethod
    def _split_csv(cls, v: object) -> object:
        """Accept comma-separated env var values as lists.

        `NoDecode` on the field disables pydantic-settings' default JSON parsing,
        so this validator is responsible for turning strings into lists.
        """
        if isinstance(v, str):
            stripped = v.strip()
            if not stripped:
                return []
            if stripped.startswith("["):
                import json
                return json.loads(stripped)
            return [item.strip() for item in stripped.split(",") if item.strip()]
        return v

    # ── Web search (AgentCore) — deploy 가 기능 선언과 프로비저닝 URL 을
    #    둘 다 주입했을 때만 "배포됨". admin UI 토글 표시에만 쓰인다.
    WEB_SEARCH_ENABLED: bool = False
    AGENTCORE_GATEWAY_URL: str = ""
    #: 웹 검색 요청당 상한의 기본값 — budget.web_search_policies 에 per_request_cap 이 없을 때.
    #: gateway-proxy 의 web_search_max_searches_per_request 와 같아야 한다(둘 다 기본 5).
    WEB_SEARCH_MAX_SEARCHES_PER_REQUEST: int = 5

    # ── Application ──
    APP_NAME: str = "llm-gateway-admin-api"
    APP_ENV: str = "development"  # development | staging | production — Helm 은 dev|staging|prod 주입
    DEBUG: bool = False
    LOG_LEVEL: str = "INFO"

    @property
    def is_production(self) -> bool:
        """Helm values(global.environment)는 prod|dev|staging, 코드 기본값은
        development|production — 두 표기를 모두 수용해 prod 가드를 실효화한다.
        (이전엔 `== "production"` 비교가 `prod` 에 매칭되지 않아 prod 가드가
        무력화됐다 — internal 디버그 엔드포인트가 열리는 사전 버그.)"""
        return self.APP_ENV in ("production", "prod")

    @property
    def is_development(self) -> bool:
        """APP_ENV 의 개발 판정 — `dev`/`development` 모두 수용.

        ⚠️ 배포된 dev(APP_ENV=dev)도 참이다. CORS 개방 같은 "로컬 전용" 완화에는
           쓰지 말 것 — 그 용도는 CORS_ALLOW_ORIGINS 에 있다."""
        return self.APP_ENV in ("development", "dev")

    # CORS 허용 오리진 명시 목록. 비어 있으면(기본) 와일드카드 없음 — credentials 와
    # `*` 조합은 Starlette 가 요청 Origin 을 그대로 echo 하므로 임의 사이트의
    # credentialed fetch 가 허용돼 절대 기본값으로 열지 않는다. 로컬 개발에서
    # localhost:3000 → localhost:8080 직접 호출이 필요할 때만 채운다
    # (admin-ui 는 /api/* 자체 프록시로 same-origin 접근하므로 배포 환경은 불필요).
    CORS_ALLOW_ORIGINS: Annotated[list[str], NoDecode] = []

    # 허용 Host 헤더 목록. 비어 있으면(기본) 검사하지 않는다 — ALB/Ingress 가 Host 를
    # 덮어쓰는 배포가 정상 경로이고, 목록이 틀리면 관리 화면 전체가 400 이 되므로
    # opt-in. ALB 규칙이 제거됐을 때 Host 스푸핑 기반 리다이렉트/캐시 키 오염을
    # 막는 심층 방어다. 와일드카드 `*.example.com` 도 Starlette 규칙대로 지원.
    TRUSTED_HOSTS: Annotated[list[str], NoDecode] = []

    # ── Internal endpoints (/internal/*) ──
    # ⚠️ 공유 시크릿 게이트. admin-api 는 ALB 로 전 경로가 공개 노출되므로
    #    `/internal/*`(ops/test)는 인증 없이 열리면 안 된다 — dev 에서
    #    `/internal/test/issue-key` 가 무인증 VK 발급기가 되는 것이 라이브로 확인됐다.
    #    이 값이 비어 있으면 해당 엔드포인트는 항상 403(fail-closed). 배포 환경은
    #    `<release>-app` Secret 의 `internal_api_token` 키로 주입한다.
    INTERNAL_API_TOKEN: str = ""

    # GitHub webhook 수신 검증용 공유 시크릿(`/webhooks/git` 의
    # `X-Hub-Signature-256` HMAC). 미설정이면 그 엔드포인트는 403(fail-closed) —
    # 서명 없는 수신 경로를 공개 ALB 에 열어두면 git_events 가 위조 적재된다.
    GITHUB_WEBHOOK_SECRET: str = ""

    # ── Database (PostgreSQL) ──
    DATABASE_URL: str = "postgresql+asyncpg://admin_api_user:changeme@localhost:5432/ds_gateway"
    DB_POOL_SIZE: int = 10
    DB_MAX_OVERFLOW: int = 20
    DB_POOL_TIMEOUT: int = 30
    DB_POOL_RECYCLE: int = 1800
    DB_ECHO: bool = False
    # RDS Proxy 경유 시 0 으로 설정 (PostgreSQL pinning 회피). Aurora 직접 연결 시엔 기본값 유지.
    DB_STATEMENT_CACHE_SIZE: int = 100
    # asyncpg connect/command 상한 — 블랙홀 장애(무응답)에서 asyncpg 기본값
    # (connect 60s·명령 무제한) 대기가 풀을 물고 요청을 붙잡는다.
    # command 는 analytics 집계/export 대비 60s.
    DB_CONNECT_TIMEOUT: float = 5.0
    DB_COMMAND_TIMEOUT: float = 60.0

    # ── Analytics read pool (Dashboard·Analytics·웹 검색 사용량·사용자×모델) ──
    # 기본 풀과 **분리된** 작은 풀 — 관리자 분석 화면이 아무리 몰려도 /v1/auth/exchange 등
    # 기본 풀 사용자는 이 풀을 기다리지 않는다(새 인프라 없이 코드·설정만으로 격리).
    # pool_timeout 이 짧은 이유: 풀이 차면 오래 줄 서는 대신 빨리 503 을 돌려주고, 같은 키의
    # 동시 요청은 single-flight 로 한 질의를 기다린다(core/read_cache.py).
    ANALYTICS_DB_POOL_SIZE: int = 3
    ANALYTICS_DB_MAX_OVERFLOW: int = 2
    ANALYTICS_DB_POOL_TIMEOUT: float = 10.0
    # 문장 상한 — 트랜잭션 안의 `SET LOCAL statement_timeout`(서버 측 취소). RDS Proxy 는
    # 명시 트랜잭션 안의 SET LOCAL 로는 세션을 pin 하지 않는다(AWS 문서 "Avoiding pinning",
    # PostgreSQL 항목). asyncpg command_timeout 은 그보다 5초 긴 클라이언트 측 백스톱.
    ANALYTICS_STATEMENT_TIMEOUT_MS: int = 30_000
    # 하이브리드 읽기 결과 캐시(Redis) TTL — 오늘이 포함된 범위 / 다 지난 범위.
    ANALYTICS_CACHE_TTL_SEC: int = 30
    ANALYTICS_CACHE_TTL_PAST_SEC: int = 300

    # ── Redis ──
    REDIS_URL: str = "redis://localhost:6379/0"
    # None = auto-detect (startup probe). True = ElastiCache cluster mode, False = standalone
    REDIS_CLUSTER_MODE: bool | None = None
    REDIS_POOL_SIZE: int = 50

    # ── Encryption ──
    # SecretStr wrapping prevents accidental exposure via repr/__str__/logs.
    # Always unwrap via .get_secret_value() at the single boundary (main.py lifespan).
    VIRTUAL_KEY_ENCRYPTION_KEY: SecretStr = SecretStr("")  # 64-char hex for AES-256-GCM DEK
    # 로테이션용 이전 키들 — JSON {"v0":"<64hex>",...} 형태. 현재 키를 바꾼 뒤
    # 구 암호문 복호화가 계속 동작해야 폐기/repair 가 깨지지 않는다(0056 대비책;
    # 저장 해시가 주 방어선이고 이건 구 키 폴백용).
    VIRTUAL_KEY_ENCRYPTION_EXTRA_KEYS: str = ""
    # encrypt() 가 붙이는 버전 태그 — 로테이션은 "새 키 + 새 버전 + 구버전을
    # EXTRA_KEYS 에" 로 env 만으로 표현한다. v<N> 형식.
    VIRTUAL_KEY_ENCRYPTION_KEY_VERSION: str = "v1"

    @property
    def vk_extra_keys(self) -> dict[str, str]:
        """VIRTUAL_KEY_ENCRYPTION_EXTRA_KEYS(JSON {"ver":"hex"}) → 복호화용 키맵.

        형식 오류는 {} 로 삼키지 않고 raise 한다 — 무음 {} 는 로테이션 폴백이
        조용히 사라져 구 암호문 행의 폐기/수리가 전부 불가능해진다.
        """
        import json
        if not self.VIRTUAL_KEY_ENCRYPTION_EXTRA_KEYS.strip():
            return {}
        try:
            data = json.loads(self.VIRTUAL_KEY_ENCRYPTION_EXTRA_KEYS)
        except json.JSONDecodeError as exc:
            raise ValueError(
                "VIRTUAL_KEY_ENCRYPTION_EXTRA_KEYS must be a JSON object "
                '{"v1":"<64-hex>",...}'
            ) from exc
        if not isinstance(data, dict):
            raise ValueError(
                "VIRTUAL_KEY_ENCRYPTION_EXTRA_KEYS must be a JSON object "
                '{"v1":"<64-hex>",...}'
            )
        return {str(k): str(v) for k, v in data.items()}

    # ── JWT Verification ──
    JWT_ALGORITHM: str = "RS256"
    JWT_ISSUER: str = ""
    JWT_AUDIENCE: str = ""

    # ── STS / CLI Auth (legacy, dual-mode 유지) ──
    ALLOWED_STS_REGIONS: Annotated[list[str], NoDecode] = ["ap-northeast-2"]
    ALLOWED_IAM_ROLES: Annotated[list[str], NoDecode] = []
    # VK 를 발급받을 수 있는 AWS 계정 ID allowlist. ARN 의 계정 부분이 여기 없으면
    # 거부 — role 이름만으로는 검증이 안 된다(공격자 계정에도 'admin' role 을
    # 만들 수 있고, IAM user ARN 은 role 검사 자체를 우회한다). 비어 있으면
    # CLI 로그인 자체가 거부된다(fail-closed, R16) — 과거엔 "미적용" 이라 설정
    # 누락 배포가 임의 계정에 VK 를 열어줬다. install-eks.sh 가 배포자 계정을
    # 자동 주입하므로 정상 배포는 항상 채워져 있다.
    ALLOWED_AWS_ACCOUNTS: Annotated[list[str], NoDecode] = []

    # ── OIDC Auth (신규) ──
    # OIDC_ISSUER_URL 이 비어있으면 OIDC 비활성. 채워지면 활성 (POST /v1/auth/exchange 노출).
    OIDC_ISSUER_URL: str = ""
    OIDC_AUDIENCE: str = ""
    # users.provider 컬럼에 들어가는 값. 다중 IDP 운영 시 식별자.
    # 예: 'oidc:keycloak', 'oidc:cognito', 'oidc:identity_center'
    OIDC_PROVIDER_NAME: str = "oidc"
    OIDC_JWKS_CACHE_TTL_SECONDS: int = 3600
    # Dev 환경 (docker network) 등에서 issuer URL 을 직접 fetch 못 할 때 우회용.
    # 비워두면 OIDC_ISSUER_URL 로 fetch. 채우면 그 URL 의 .well-known 로 fetch.
    # 토큰의 iss claim 검증은 여전히 OIDC_ISSUER_URL 기준.
    OIDC_DISCOVERY_URL_OVERRIDE: str = ""

    # OIDC 흐름으로 발급되는 VK 의 TTL (시간). STS legacy 흐름은 rotation_policies 의
    # expiry_days (기본 90일) 그대로 사용. OIDC 는 짧게 두는 것이 권장 — 도용 영향 최소화.
    # 1h: Cognito group 변경이 최대 [VK TTL + id_token TTL] = ~2h 안에 자동 반영됨.
    # apiKeyHelper 가 silent 하게 refresh_token 으로 새 id_token 받아 admin-api 재호출 →
    # _resolve_team 이 현재 그룹으로 transfer_user 트리거 → admin UI 자동 동기화.
    OIDC_VK_TTL_HOURS: int = 1

    # 서비스 계정(앱) 장기 VK — POST /admin/keys 발급 TTL 상한(일).
    # 로테이션 없는 장기키라 상한은 경제 경계 역할도 한다(migration 0050).
    APP_KEY_MAX_TTL_DAYS: int = 365

    # scheduler 의 service-account VK Redis 복구 잡 — key:vk:{hash} 는
    # VK 인증의 유일한 소스라 volatile-lru 축출/failover 로 유실되면
    # 유효한 장기키가 죽은 채가 된다. 주기적으로 ACTIVE service 키의
    # 엔트리를 재기록한다.
    SERVICE_KEY_REPAIR_CRON: str = "*/15 * * * *"
    SERVICE_KEY_REPAIR_ENABLED: bool = True

    # 배포 플래그(gateway.yaml features.service_keys) — false 면 서비스 계정
    # 표지·장기키 발급 엔드포인트를 전부 403 거부한다. 기존 ACTIVE 키는
    # 폐기/만료 전까지 유효하므로 repair 잡은 계속 돌린다.
    # 기본 false(fail-closed): 켜는 배포는 env 로 명시한다 — NDS 렌더·차트
    # 기본값 모두 이 키를 항상 내린다.
    SERVICE_KEYS_ENABLED: bool = False

    # IDP 별 claim 이름 차이 흡수 (Cognito 면 'cognito:groups')
    OIDC_USER_ID_CLAIM: str = "sub"
    OIDC_EMAIL_CLAIM: str = "email"
    OIDC_NAME_CLAIM: str = "name"
    OIDC_GROUPS_CLAIM: str = "groups"

    # 그룹 → 팀 매핑 — underscore 개수 기반 결정론적 파싱:
    #   "Claude_<team>"          (underscore 1개) → Default Department 하위 <team> 팀
    #   "Claude_<dept>_<team>"   (underscore 2개) → <dept> 부서 자동 생성 후 <team> 팀
    #   (underscore 3개+ 또는 "Claude_" prefix 없음) → reject
    # 팀명/부서명에 underscore 사용 금지 (Cognito group 네이밍 규약).
    # ClaudeAdmin 은 팀 매핑 제외 (ADMIN_GROUPS 부트스트랩 전용, _parse_group 이 None 반환).
    OIDC_GROUP_PREFIX: str = "Claude_"
    OIDC_TEAM_GROUP_ALIASES: dict[str, str] = Field(default_factory=dict)

    # 매칭되는 그룹이 하나도 없을 때 동작
    #   False           → DEFAULT_TEAM_ID 로 fallback
    #   True  (default) → 거부 (403 no_matching_team_group).
    #                     Cognito 가 팀 구조의 single source of truth 가 되려면 true 권장.
    OIDC_REJECT_UNMATCHED_GROUPS: bool = True

    # 게이팅 (옵션). 비우면 모든 사용자 통과.
    OIDC_REQUIRED_GROUP: str = ""

    # Admin 부트스트랩 (둘 중 하나라도 매칭되면 ADMIN role 부여)
    ADMIN_EMAILS: Annotated[list[str], NoDecode] = []
    ADMIN_GROUPS: Annotated[list[str], NoDecode] = []

    # TEAM_LEADER 는 Cognito 그룹으로 부트스트랩하지 않는다 (의도적). "역할" 과 "어느
    # 팀" 두 가지를 그룹명만으로 모호함 없이 표현하려면 팀 매핑 그룹과 별도로 또 하나의
    # 그룹에 동시 가입해야 해 운영 부담이 크다. 대신 admin-ui 에서 관리자가 팀원 한 명을
    # 리더로 지정한다 (PUT /admin/teams/{id}/leader) — 팀이 고정되어 있어 모호하지 않다.
    # oidc_service._upsert_user / cognito_sync_service._upsert_one_user 가 이 수동
    # 지정을 Cognito 재로그인/재동기화 때 덮어쓰지 않도록 보존한다.

    # ── Auto-provisioning Defaults ──
    # 기본 시드 (db/init/03_seed_data.sql) 의 UUID 와 정확히 일치해야 함.
    DEFAULT_TEAM_ID: str = "00000000-0000-4000-a000-000000000003"  # "Default Team"
    DEFAULT_DEPT_ID: str = "00000000-0000-4000-a000-000000000002"  # "Default Department"
    DEFAULT_USER_BUDGET_USD: float = 1000.0
    # OIDC 자동 생성 팀의 BudgetConfig.allocated_by — system user (admin@dev.local)
    SYSTEM_USER_ID: str = "00000000-0000-4000-a000-000000000010"

    # ── Cognito Sync ──
    # Cognito User Pool ID (ap-northeast-2_XXXXXXXXX). 비어있으면 sync 비활성.
    COGNITO_USER_POOL_ID: str = ""
    # AWS region for Cognito API calls
    COGNITO_REGION: str = "ap-northeast-2"
    # Cognito 에 없는 OIDC 사용자를 비활성화할지 여부
    COGNITO_SYNC_DEACTIVATE_MISSING: bool = False

    # ── AICM integration (/aicm/v1) ──
    # 기본 OFF. false 면 /aicm/v1 라우터를 **마운트하지 않는다** — 라우트·OpenAPI·동작이
    # 이 기능이 없던 때와 같다(tests/unit/test_aicm_flag_off.py). 켜면 itg- 통합 토큰만
    # /aicm/v1 에서 통한다(svc- 토큰·사람 JWT 는 401, 토큰 발급 라우트만 사람 admin).
    AICM_API_ENABLED: bool = False
    # 테스트 브릿지 — true 면 stage-3 게이트의 cognito:groups 정본 검사만 건너뛴다
    # (SAML attribute 모드 환경의 API 테스트용 임시 조치). 정식 stage-3 전환 시 제거.
    AICM_TEST_ATTRIBUTE_GROUPS: bool = False
    # 토큰 계보(lineage)당 분당 상한 — read(GET) / write(그 외 mutation) / lifecycle
    # (provision·deactivate). 토큰의 rate_limit_per_min 이 write 를 덮는다.
    AICM_RL_READ_PER_MIN: int = 600
    AICM_RL_WRITE_PER_MIN: int = 120
    AICM_RL_LIFECYCLE_PER_MIN: int = 30
    # sync-cognito 는 오래 걸리는 제어면 배치다 — read/write 와 분리해 sync 폭주가
    # 일반 예산/정책 쓰기 예산을 소진하지 않게 한다.
    AICM_RL_SYNC_PER_MIN: int = 10
    # 통합이 쓰는 Cognito 호출 몫(초당, 전 replica 합산 — Redis 공유 버킷). Cognito 쿼터는
    # 계정·리전 단위라 로그인 보강·sync 와 공유한다(UserUpdate 25 RPS, UserList 30 RPS 는
    # 조정 불가). Redis 장애 시 프로세스 로컬 버킷 cap // DIVISOR(=replica 수 가정).
    AICM_COGNITO_RPS_USER_UPDATE: int = 10
    AICM_COGNITO_RPS_USER_LIST: int = 10
    AICM_COGNITO_RPS_USER_CREATION: int = 10
    AICM_COGNITO_RPS_USER_READ: int = 30
    AICM_COGNITO_FALLBACK_DIVISOR: int = 3
    # boto3 Cognito 호출 타임아웃(초)과 재시도 상한(standard 모드, 최초 시도 포함).
    AICM_COGNITO_CONNECT_TIMEOUT_S: float = 3.0
    AICM_COGNITO_READ_TIMEOUT_S: float = 5.0
    AICM_COGNITO_MAX_ATTEMPTS: int = 3
    # 고객 풀의 SAML IdP 이름(예: ADFS). 비우면 provision 은 연결 없이 네이티브 프로필만
    # 만든다(state=created_unlinked) — link 필드를 주면 400.
    COGNITO_FEDERATED_PROVIDER_NAME: str = ""
    # provision 이 그룹을 쓰는 사용자 속성. 게이트웨이 팀/역할 해석은 OIDC_GROUPS_CLAIM 을
    # 읽으므로 두 값이 다르면 provision 한 그룹이 팀에 반영되지 않는다(HANDOFF 참고).
    AICM_PROVISION_GROUPS_ATTRIBUTE: str = "custom:groups"
    # Idempotency-Key 보존 기간(일). 오래된 행은 같은 통합의 새 키 기록 때 조금씩 지운다.
    AICM_IDEMPOTENCY_RETENTION_DAYS: int = 7
    # AICM 이 마지막으로 쓴 필드를 사람 admin 쓰기에서 409 로 잠근다. 기본 OFF —
    # OFF 에서는 기존 응답 바이트/상태코드가 그대로고, 기록만 조용히 남는다.
    AICM_MANAGED_LOCK_ENABLED: bool = False

    # AWS Price List API 리전(GetProducts). Price List 는 us-east-1/ap-south-1/
    # eu-central-1 엔드포인트만 지원 — 우리 홈리전 ap-northeast-2 가 아니어도 정상.
    # 가격 동기화(모델관리 화면 버튼)용. IAM: admin-api 역할에 pricing:GetProducts.
    PRICING_API_REGION: str = "us-east-1"

    # LiteLLM 카탈로그 조회를 맡는 Lambda 프록시 함수 이름/ARN
    # (llm-gateway-<env>-litellm-pricing). 비어 있으면 litellm 소스는 503 —
    # admin-api 가 외부 인터넷을 직접 호출하는 폴백은 없다.
    # 카탈로그 URL/provider 필터는 Lambda 쪽 환경변수(LITELLM_BASE_URL 등)가 담당.
    # 배포/권한: update-scripts/NDS-01-deploy-litellm-pricing-lambda.sh
    LITELLM_PRICING_LAMBDA: str = ""

    # ── Bedrock model-invocation logging (audit reconcile) ──
    # Bedrock 이 남기는 invocation log 는 **호출이 일어난 Region 의 계정 단위**로 켜진다
    # (모델별/주체별 스위치 없음). 그래서 log group 과 Region 을 따로 설정한다 — 로그는
    # 게이트웨이 홈리전이 아니라 그 모델이 실행된 Region 에 쌓인다(GPT-5.6 runtime plane
    # = us-east-2). 비워 두면 감사 엔드포인트가 503 으로 "미설정" 을 명확히 알린다.
    BEDROCK_INVOCATION_LOG_GROUP: str = ""
    BEDROCK_INVOCATION_LOG_REGION: str = "us-east-2"
    # 요청/응답 **본문** 조회 엔드포인트. 프롬프트 원문이 노출되므로 기본 비활성이고,
    # 켠 뒤 호출하면 호출 자체가 audit_logs 에 기록된다.
    BEDROCK_INVOCATION_LOG_BODIES_ENABLED: bool = False
    # Logs Insights StartQuery 폴링 상한(초). 초과 시 부분결과가 아니라 실패로 알린다.
    BEDROCK_INVOCATION_LOG_QUERY_TIMEOUT_S: int = 30
    # Logs Insights 가 한 쿼리에서 돌려줄 수 있는 상한은 10 000 이다. 잘렸는지를
    # 응답에 명시하려고 우리도 같은 값을 들고 있는다(조용한 truncation 금지).
    BEDROCK_INVOCATION_LOG_MAX_RECORDS: int = 10_000
    # 위 log group 이 **실제로 담는 provider 집합**(쉼표 구분). invocation log 는
    # 호출이 실행된 계정·리전에 쌓이므로, 다른 계정/리전에서 도는 provider 행은
    # bedrock_request_id 가 있어도 이 그룹에 영원히 없다 — reconcile 이 그 행을
    # `missing` 으로 세면 전부 거짓양성이다(예: BEDROCK native 가 cross-account
    # ap-northeast-2 로 실행되는데 group 은 us-east-2). 기본값은 이 자산이 실제로
    # 프로비저닝한 runtime plane(us-east-2)만(R25-S4).
    # ── Gateway body logging (S3 본문 뷰어) ──
    # Firehose → S3 본문 버킷. 비어 있으면 본문 뷰어 엔드포인트가 503(미설정).
    # NDS 경로는 terraform output 에서 자동 주입하고, install-eks.sh/values 직접
    # 배포는 차트 values 의 adminApi.env.BODY_LOG_S3_BUCKET 에 수동으로 적는다.
    BODY_LOG_S3_BUCKET: str = ""
    BEDROCK_INVOCATION_LOG_PROVIDERS: str = "BEDROCK_RUNTIME_OPENAI"

    # ── Server ──
    HOST: str = "0.0.0.0"
    PORT: int = 8080
    WORKERS: int = 2

    # ── Monitoring ──
    # 사용로그 "지연(SLOW_REQUEST)" 판정 임계값 (TTFT 기준, ms).
    TTFT_SLOW_MS: int = 3000

    # ── Reporting timezone (§59) ──
    # 비용/사용량 집계의 "월/일 경계" 기준 타임존. **정규 IANA TZ database 이름만
    # 허용** (예: "Asia/Seoul", "UTC", "America/Los_Angeles"). "KST"/"US/Pacific"/
    # "PST" 같은 약어·레거시 alias 는 배포 이미지(Debian slim 계열)의 tzdata 에
    # 없을 수 있어 거부됨 — 대소문자도 구분(예: "utc"(X) / "UTC"(O)).
    # 기본값은 기존 하드코딩된 한국 운영 기준(KST)을 그대로 유지하되, 다른
    # 리전에 배포할 땐 env로 바꿀 수 있게 함.
    REPORTING_TIMEZONE: str = "Asia/Seoul"

    @field_validator("REPORTING_TIMEZONE")
    @classmethod
    def _validate_reporting_timezone(cls, v: str) -> str:
        """Fail fast at boot on an invalid IANA TZ name (e.g. "KST", "US/Pacific"
        aren't always valid `ZoneInfo` keys) instead of a 500 at query time."""
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

        if not _is_canonical_iana_shape(v):
            raise ValueError(_reporting_timezone_error(v))
        try:
            ZoneInfo(v)
        except (ZoneInfoNotFoundError, ValueError) as e:
            raise ValueError(_reporting_timezone_error(v)) from e
        return v

    # ── Scheduler ──
    # ROI 집계 잡(usage.roi_aggregations) — 읽는 곳이 없다(Analytics ROI 카드는 하이브리드
    # 롤업에서 직접 계산). 15분마다 월 스캔 3회 + 팀당 2회를 쓰기만 하므로 기본 OFF.
    # 코드와 테이블은 남겨 두고, 켜면 종전대로 ROI_AGGREGATION_CRON 에 돈다.
    ROI_AGGREGATION_ENABLED: bool = False
    ROI_AGGREGATION_CRON: str = "*/15 * * * *"
    KEY_EXPIRY_CRON: str = "0 * * * *"
    # 되돌릴 수 없는 물리 DELETE 라 기본 OFF — 운영 검토 후 명시적으로 켠다.
    KEY_PURGE_ENABLED: bool = False
    KEY_PURGE_CRON: str = "30 3 * * *"
    KEY_PURGE_RETENTION_DAYS: int = 90
    # DAILY_USAGE_AGG_CRON: 2026-04-21 cost-recorder-worker 로 이관됨. 이 setting
    # 은 worker 서비스 환경변수로 관리.


@lru_cache
def get_settings() -> Settings:
    return Settings()
