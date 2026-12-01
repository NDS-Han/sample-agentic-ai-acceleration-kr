-- Copyright 2026 © Amazon.com and Affiliates: This deliverable is considered Developed Content as defined in the AWS Service Terms.

-- 02_create_tables.sql
-- LLM Gateway — Table creation (all schemas)
-- Shared by: U1 Gateway Proxy, U2 Admin API
--
-- Idempotent: 매 migration Job 재실행에도 안전.
--   - CREATE TYPE: PostgreSQL 이 IF NOT EXISTS 미지원 → DO block + EXCEPTION
--   - CREATE TABLE / INDEX / UNIQUE INDEX: IF NOT EXISTS
--   - ALTER TABLE ADD CONSTRAINT: DO block + EXCEPTION

-- ============================================================
-- auth schema — Enums
-- ============================================================

DO $$ BEGIN CREATE TYPE auth.user_role AS ENUM ('ADMIN', 'TEAM_LEADER', 'DEVELOPER'); EXCEPTION WHEN duplicate_object THEN null; END $$;
DO $$ BEGIN CREATE TYPE auth.key_status AS ENUM ('ACTIVE', 'EXPIRED', 'REVOKED'); EXCEPTION WHEN duplicate_object THEN null; END $$;
DO $$ BEGIN CREATE TYPE auth.rotation_scope AS ENUM ('GLOBAL', 'TEAM', 'USER'); EXCEPTION WHEN duplicate_object THEN null; END $$;

-- ============================================================
-- auth schema — Tables
-- ============================================================

CREATE TABLE IF NOT EXISTS auth.organizations (
    id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    name        VARCHAR(255) NOT NULL,
    created_at  TIMESTAMPTZ  NOT NULL DEFAULT now(),
    updated_at  TIMESTAMPTZ  NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS auth.departments (
    id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    org_id      UUID         NOT NULL REFERENCES auth.organizations(id),
    name        VARCHAR(255) NOT NULL,
    created_at  TIMESTAMPTZ  NOT NULL DEFAULT now(),
    updated_at  TIMESTAMPTZ  NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS auth.teams (
    id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    dept_id         UUID         NOT NULL REFERENCES auth.departments(id),
    name            VARCHAR(255) NOT NULL,
    leader_user_id  UUID,  -- FK added after auth.users is created
    created_at      TIMESTAMPTZ  NOT NULL DEFAULT now(),
    updated_at      TIMESTAMPTZ  NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS auth.users (
    id            UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    team_id       UUID         REFERENCES auth.teams(id),
    email         VARCHAR(320) NOT NULL UNIQUE,
    saml_email    VARCHAR(320),
    display_name  VARCHAR(255) NOT NULL,
    role          auth.user_role NOT NULL DEFAULT 'DEVELOPER',
    sso_subject   VARCHAR(512) NOT NULL UNIQUE,
    -- Auth origin: 'sts' (legacy) 또는 'oidc:<idp>' (예: 'oidc:cognito').
    -- 다중 IDP 동시 운영 시 식별자.
    provider      VARCHAR(64)  NOT NULL DEFAULT 'sts',
    is_active     BOOLEAN      NOT NULL DEFAULT true,
    created_at    TIMESTAMPTZ  NOT NULL DEFAULT now(),
    updated_at    TIMESTAMPTZ  NOT NULL DEFAULT now()
);

-- Deferred FK: teams.leader_user_id -> users.id
DO $$ BEGIN
    ALTER TABLE auth.teams
        ADD CONSTRAINT fk_teams_leader_user
        FOREIGN KEY (leader_user_id) REFERENCES auth.users(id);
EXCEPTION WHEN duplicate_object THEN null; END $$;

CREATE TABLE IF NOT EXISTS auth.virtual_keys (
    id                   UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id              UUID         NOT NULL REFERENCES auth.users(id),
    key_value_encrypted  BYTEA        NOT NULL,
    key_prefix           VARCHAR(16)  NOT NULL,
    status               auth.key_status NOT NULL DEFAULT 'ACTIVE',
    issued_at            TIMESTAMPTZ  NOT NULL DEFAULT now(),
    expires_at           TIMESTAMPTZ  NOT NULL,
    last_used_at         TIMESTAMPTZ,
    revoked_at           TIMESTAMPTZ,
    revoked_by           UUID         REFERENCES auth.users(id),
    created_at           TIMESTAMPTZ  NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_virtual_keys_user_status ON auth.virtual_keys (user_id, status);
CREATE INDEX IF NOT EXISTS idx_virtual_keys_expires_at  ON auth.virtual_keys (expires_at) WHERE status = 'ACTIVE';

CREATE TABLE IF NOT EXISTS auth.rotation_policies (
    id                  UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    scope               auth.rotation_scope NOT NULL,
    scope_id            UUID,
    expiry_days         INTEGER      NOT NULL DEFAULT 90,
    auto_renew          BOOLEAN      NOT NULL DEFAULT true,
    notify_days_before  INTEGER[]    NOT NULL DEFAULT '{7,1}',
    is_active           BOOLEAN      NOT NULL DEFAULT true,
    created_by          UUID         NOT NULL REFERENCES auth.users(id),
    created_at          TIMESTAMPTZ  NOT NULL DEFAULT now()
);

DO $$
BEGIN
        -- COALESCE 필수 — scope_id IS NULL(GLOBAL 정책)은 유니크 인덱스에서
        -- 서로 다른 값으로 취급돼 NULL 행 중복을 못 잡는다(uq_rate_limit_configs_active
        -- 와 같은 규칙, 10차 리뷰).
        -- ⚠️ 업그레이드 경로: 같은 이름의 구 정의((scope, scope_id) — COALESCE 없음)가
        --    있으면 IF NOT EXISTS 가 조용히 스킵해 새 정의가 영구 미적용된다.
        --    indexdef 를 비교해 stale 하면 drop 후 재생성한다(11차 리뷰 MAJOR).
        IF EXISTS (
            SELECT 1 FROM pg_indexes
            WHERE schemaname = 'auth' AND indexname = 'idx_rotation_policies_scope'
              -- to_regclass 는 부재 시 NULL — regclass 캐스트는 평가 순서에
              -- 관계없이 인덱스가 없으면 여기서 죽는다(11차 리뷰).
              AND strpos(COALESCE(
                  pg_get_indexdef(to_regclass('auth.idx_rotation_policies_scope')),
                  ''
              ), 'COALESCE') = 0
        ) THEN
            DROP INDEX auth.idx_rotation_policies_scope;
        END IF;
        CREATE UNIQUE INDEX IF NOT EXISTS idx_rotation_policies_scope ON auth.rotation_policies (scope, COALESCE(scope_id, '00000000-0000-0000-0000-000000000000'::uuid)) WHERE is_active = true;
EXCEPTION WHEN unique_violation THEN
    RAISE WARNING 'idx_rotation_policies_scope: 기존 중복 데이터로 유니크 인덱스 생성 건너뜀 — 운영 remediation 필요';
END $$;

CREATE TABLE IF NOT EXISTS auth.admin_jwt_configs (
    id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    issuer          VARCHAR(512) NOT NULL,
    audience        VARCHAR(512) NOT NULL,
    public_key_pem  TEXT         NOT NULL,
    algorithm       VARCHAR(16)  NOT NULL DEFAULT 'RS256',
    is_active       BOOLEAN      NOT NULL DEFAULT true,
    updated_at      TIMESTAMPTZ  NOT NULL DEFAULT now()
);

-- ============================================================
-- budget schema — Enums
-- ============================================================

DO $$ BEGIN CREATE TYPE budget.budget_scope  AS ENUM ('TEAM', 'USER'); EXCEPTION WHEN duplicate_object THEN null; END $$;
DO $$ BEGIN CREATE TYPE budget.period_type   AS ENUM ('MONTHLY'); EXCEPTION WHEN duplicate_object THEN null; END $$;
DO $$ BEGIN CREATE TYPE budget.budget_policy AS ENUM ('HARD_BLOCK', 'SOFT_WARNING', 'THROTTLE'); EXCEPTION WHEN duplicate_object THEN null; END $$;

-- ============================================================
-- budget schema — Tables
-- ============================================================

CREATE TABLE IF NOT EXISTS budget.budget_configs (
    id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    scope           budget.budget_scope  NOT NULL,
    scope_id        UUID                 NOT NULL,
    client          VARCHAR(32)          NULL,
    max_budget_usd  NUMERIC(12,4)        NOT NULL,
    period_type     budget.period_type   NOT NULL DEFAULT 'MONTHLY',
    policy          budget.budget_policy NOT NULL DEFAULT 'HARD_BLOCK',
    allocated_by    UUID                 NOT NULL REFERENCES auth.users(id),
    effective_from  DATE                 NOT NULL,
    is_active       BOOLEAN              NOT NULL DEFAULT true,
    created_at      TIMESTAMPTZ          NOT NULL DEFAULT now(),
    CONSTRAINT ck_budget_configs_client CHECK (client IS NULL OR client IN ('claude-code','cowork','codex'))
);

-- ⚠️ 이 backfill 은 아래 COALESCE(client, ...) 인덱스보다 **반드시 먼저** 와야 한다.
-- CREATE TABLE IF NOT EXISTS 는 테이블이 이미 있으면 통째로 no-op 이라 위의 인라인
-- `client` 컬럼이 안 생긴다(라이브 DB 업그레이드). 그 상태에서 COALESCE 인덱스를 만들면
-- "column client does not exist" 로 init SQL 이 죽고 → 마이그레이션 Job 실패 →
-- helm pre-upgrade hook 실패로 배포 전체가 중단된다.
-- 실제로 prod(revision 0004, client 컬럼 도입 전) 배포에서 이 순서 때문에 실패했다.
-- fresh DB 에서는 컬럼이 이미 인라인으로 있어 no-op 이므로 양쪽 모두 안전(멱등).
-- 기존 테이블의 인덱스 교체 + CHECK 제약 추가는 alembic 0011 이 담당한다(init SQL 이후 실행).
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                   WHERE table_schema = 'budget' AND table_name = 'budget_configs'
                     AND column_name = 'client') THEN
        ALTER TABLE budget.budget_configs ADD COLUMN client VARCHAR(32);
    END IF;
EXCEPTION WHEN duplicate_column THEN NULL;  -- 동시 init 경합 수렴
END $$;

CREATE INDEX IF NOT EXISTS idx_budget_configs_scope ON budget.budget_configs (scope, scope_id) WHERE is_active = true;

-- 같은 키에 is_active=true 행이 2개 생기면 이후 모든 조회가 scalar_one_or_none() 에서
-- MultipleResultsFound → 500 이 된다 (migration 0024 참조). COALESCE 는 필수 —
-- client IS NULL 인 조직 전체 예산 행은 그냥 (scope, scope_id, client) 로는 보호되지 않는다.
DO $$
BEGIN
        -- 업그레이드 경로: client 컬럼 도입(0011) 전의 구 정의((scope, scope_id)
        -- WHERE is_active)가 같은 이름으로 남아 있으면 IF NOT EXISTS 가 조용히
        -- 스킵한다 — idx_rotation_policies_scope 와 같은 패턴으로 indexdef
        -- 를 비교해 stale 하면 drop 후 재생성(12차 리뷰).
        IF EXISTS (
            SELECT 1 FROM pg_indexes
            WHERE schemaname = 'budget' AND indexname = 'uq_budget_configs_active'
              AND strpos(COALESCE(
                  pg_get_indexdef(to_regclass('budget.uq_budget_configs_active')),
                  ''
              ), 'COALESCE') = 0
        ) THEN
            DROP INDEX budget.uq_budget_configs_active;
        END IF;
        CREATE UNIQUE INDEX IF NOT EXISTS uq_budget_configs_active
        ON budget.budget_configs (scope, scope_id, COALESCE(client, ''))
        WHERE is_active = true;
EXCEPTION WHEN unique_violation THEN
    RAISE WARNING 'uq_budget_configs_active: 기존 중복 데이터로 유니크 인덱스 생성 건너뜀 — 운영 remediation 필요';
END $$;

CREATE TABLE IF NOT EXISTS budget.budget_usages (
    id                      UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    scope                   budget.budget_scope NOT NULL,
    scope_id                UUID                NOT NULL,
    period                  VARCHAR(7)          NOT NULL,  -- YYYY-MM
    client                  VARCHAR(32)         NULL,
    -- NUMERIC(16,6)(0062) — 행 비용(NUMERIC(10,6))과 같은 소수 6자리. 4자리면 배치 합산마다 반올림 드리프트.
    used_usd                NUMERIC(16,6)       NOT NULL DEFAULT 0,
    limit_usd               NUMERIC(12,4)       NOT NULL,
    last_updated            TIMESTAMPTZ         NOT NULL DEFAULT now(),
    threshold_notified_pcts INTEGER[]           NOT NULL DEFAULT '{}',
    CONSTRAINT ck_budget_usages_client CHECK (client IS NULL OR client IN ('claude-code','cowork','codex'))
);

-- budget_usages 쪽 backfill 도 아래 COALESCE 인덱스보다 먼저 와야 한다(위 budget_configs 와 동일 이유).
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                   WHERE table_schema = 'budget' AND table_name = 'budget_usages'
                     AND column_name = 'client') THEN
        ALTER TABLE budget.budget_usages ADD COLUMN client VARCHAR(32);
    END IF;
EXCEPTION WHEN duplicate_column THEN NULL;  -- 동시 init 경합 수렴
END $$;

DO $$
BEGIN
        -- 업그레이드 경로: 0011 이 전의 구 정의((scope, scope_id, period) —
        -- client COALESCE 없음)가 같은 이름으로 남아 있으면 IF NOT EXISTS 가
        -- 조용히 스킵한다. 구 정의는 per-app 행과 total 행이 (scope, scope_id,
        -- period) 에서 충돌해 INSERT unique_violation → 500 을 낸다(0011 주석).
        IF EXISTS (
            SELECT 1 FROM pg_indexes
            WHERE schemaname = 'budget' AND indexname = 'idx_budget_usages_unique'
              AND strpos(COALESCE(
                  pg_get_indexdef(to_regclass('budget.idx_budget_usages_unique')),
                  ''
              ), 'COALESCE') = 0
        ) THEN
            DROP INDEX budget.idx_budget_usages_unique;
        END IF;
        CREATE UNIQUE INDEX IF NOT EXISTS idx_budget_usages_unique ON budget.budget_usages (scope, scope_id, period, COALESCE(client,''));
EXCEPTION WHEN unique_violation THEN
    RAISE WARNING 'idx_budget_usages_unique: 기존 중복 데이터로 유니크 인덱스 생성 건너뜀 — 운영 remediation 필요';
END $$;

-- AICM/admin 공용 app-group 예산(0070). gateway 는 이 cap 을 같은 이름의 앱의
-- per-app cap 과 min() 으로 합성해 집행한다. 별도 group spent/reservation counter 는 없다.
CREATE TABLE IF NOT EXISTS budget.user_app_group_budgets (
    user_id           UUID                  NOT NULL REFERENCES auth.users(id) ON DELETE CASCADE,
    app_group         VARCHAR(64)           NOT NULL,
    max_budget_usd    NUMERIC(12,4)         NOT NULL,
    policy            budget.budget_policy  NOT NULL DEFAULT 'HARD_BLOCK',
    alert_thresholds  INTEGER[]             NOT NULL DEFAULT '{80,90,100}',
    allocated_by      UUID                  NOT NULL REFERENCES auth.users(id),
    created_at        TIMESTAMPTZ           NOT NULL DEFAULT now(),
    updated_at        TIMESTAMPTZ           NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, app_group),
    CONSTRAINT ck_user_app_group_budget_name
        CHECK (app_group ~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$')
);

-- NOTE: budget.downgrade_policies는 model.model_aliases FK를 참조하므로
--       model 스키마 블록 이후에 정의됨 (파일 하단 참조).

-- ============================================================
-- model schema — Enums
-- ============================================================

-- ⚠️ fresh-init DB 와 migrated DB 는 **같은 라벨 집합**으로 수렴해야 한다
-- (03_seed_data.sql:91 의 수렴 규약). 아래 두 enum 은 마이그레이션에서도 라벨이 늘어난다:
--   provider    +BEDROCK_MANTLE(0008) +BEDROCK_MANTLE_OPENAI(0016) +BEDROCK_RUNTIME_OPENAI(0031)
--   api_format  +ANTHROPIC_MESSAGES(0008) +OPENAI_RESPONSES(0016)
-- 세 마이그레이션 모두 `ADD VALUE IF NOT EXISTS` 라서, 여기서 미리 만들어 두어도 재실행이 안전하다
-- (fresh-init → 5라벨 생성 후 ADD VALUE 는 no-op / 기존 DB → CREATE TYPE 자체가 no-op).
--
-- 여기 빠뜨리면 조용히 갈린다: fresh-init 뒤 alembic 을 아직 안 돌린 DB 에 새 plane 행을 넣는
-- 순간 `invalid input value for enum` 이고, 반대로 SQLAlchemy 미러는 **읽을 때** 검증하므로
-- 라벨이 실제로 쓰이기 전까지는 아무 증상이 없다(tests/regression/test_high_db_enum_mirror_drift.py).
DO $$ BEGIN CREATE TYPE model.provider          AS ENUM ('BEDROCK', 'OPENMODEL', 'BEDROCK_MANTLE', 'BEDROCK_MANTLE_OPENAI', 'BEDROCK_RUNTIME_OPENAI'); EXCEPTION WHEN duplicate_object THEN null; END $$;
DO $$ BEGIN CREATE TYPE model.api_format        AS ENUM ('BEDROCK_NATIVE', 'OPENAI_COMPATIBLE', 'ANTHROPIC_MESSAGES', 'OPENAI_RESPONSES'); EXCEPTION WHEN duplicate_object THEN null; END $$;
DO $$ BEGIN CREATE TYPE model.model_status      AS ENUM ('ACTIVE', 'INACTIVE'); EXCEPTION WHEN duplicate_object THEN null; END $$;
DO $$ BEGIN CREATE TYPE model.rate_limit_scope  AS ENUM ('USER', 'TEAM', 'GLOBAL'); EXCEPTION WHEN duplicate_object THEN null; END $$;

-- ============================================================
-- model schema — Tables
-- ============================================================

CREATE TABLE IF NOT EXISTS model.model_aliases (
    alias              VARCHAR(128)     PRIMARY KEY,
    provider           model.provider   NOT NULL,
    provider_model_id  VARCHAR(512)     NOT NULL,
    endpoint_url       VARCHAR(1024),
    api_format         model.api_format NOT NULL,
    status             model.model_status NOT NULL DEFAULT 'ACTIVE',
    description        TEXT,
    display_name       VARCHAR(128),
    created_by         UUID             NOT NULL REFERENCES auth.users(id),
    created_at         TIMESTAMPTZ      NOT NULL DEFAULT now(),
    updated_at         TIMESTAMPTZ      NOT NULL DEFAULT now()
);

-- display_name added by migration 0012; ADD COLUMN IF NOT EXISTS keeps init SQL idempotent
-- on pre-existing tables (CREATE TABLE IF NOT EXISTS above is a no-op there).
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                   WHERE table_schema = 'model' AND table_name = 'model_aliases'
                     AND column_name = 'display_name') THEN
        ALTER TABLE model.model_aliases ADD COLUMN display_name VARCHAR(128);
    END IF;
EXCEPTION WHEN duplicate_column THEN NULL;  -- 동시 init 경합 수렴
END $$;

-- allowed_clients added by migration 0035 (model × app allow-list).
--
-- ⚠️ This ALTER is load-bearing, not tidiness. Both gateway-proxy and admin-api declare
--    the column on their ModelAlias ORM class, so it appears in EVERY SELECT of
--    model_aliases. A database built from this init SQL alone — compose, a local dev
--    stack, any environment where alembic has not reached 0035 — would raise
--    UndefinedColumn on every model resolution, i.e. 500 on the entire inference path,
--    not just on the allow-list feature.
--
-- No DEFAULT. NULL means "unrestricted"; DEFAULT '{}' would mean "no app may use this
-- model" and would deny every app on every existing alias the moment it applied.
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                   WHERE table_schema = 'model' AND table_name = 'model_aliases'
                     AND column_name = 'allowed_clients') THEN
        ALTER TABLE model.model_aliases ADD COLUMN allowed_clients TEXT[];
    END IF;
EXCEPTION WHEN duplicate_column THEN NULL;  -- 동시 init 경합 수렴
END $$;

-- Model-level cross-account routing added by migration 0049. Same load-bearing
-- rule as allowed_clients above: both services' ORM declare these columns, so
-- every model_aliases SELECT includes them — a DB built from init SQL alone
-- would UndefinedColumn on the whole inference path without these ALTERs.
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                   WHERE table_schema = 'model' AND table_name = 'model_aliases'
                     AND column_name = 'account_role_arn') THEN
        ALTER TABLE model.model_aliases ADD COLUMN account_role_arn VARCHAR(512);
    END IF;
EXCEPTION WHEN duplicate_column THEN NULL;  -- 동시 init 경합 수렴
END $$;
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                   WHERE table_schema = 'model' AND table_name = 'model_aliases'
                     AND column_name = 'external_id') THEN
        ALTER TABLE model.model_aliases ADD COLUMN external_id VARCHAR(256);
    END IF;
EXCEPTION WHEN duplicate_column THEN NULL;  -- 동시 init 경합 수렴
END $$;
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                   WHERE table_schema = 'model' AND table_name = 'model_aliases'
                     AND column_name = 'region') THEN
        ALTER TABLE model.model_aliases ADD COLUMN region VARCHAR(64);
    END IF;
EXCEPTION WHEN duplicate_column THEN NULL;  -- 동시 init 경합 수렴
END $$;
CREATE TABLE IF NOT EXISTS model.model_pricings (
    id                                  UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    model_alias                         VARCHAR(128)  NOT NULL REFERENCES model.model_aliases(alias),
    input_price_per_1k_tokens           NUMERIC(12,8) NOT NULL,
    output_price_per_1k_tokens          NUMERIC(12,8) NOT NULL,
    cache_creation_5m_price_per_1k_tokens NUMERIC(12,8) NOT NULL DEFAULT 0,
    cache_creation_1h_price_per_1k_tokens NUMERIC(12,8) NOT NULL DEFAULT 0,
    cache_read_price_per_1k_tokens      NUMERIC(12,8) NOT NULL DEFAULT 0,
    effective_from                      TIMESTAMPTZ   NOT NULL,
    effective_until                     TIMESTAMPTZ,
    created_by                          UUID          NOT NULL REFERENCES auth.users(id)
);

CREATE INDEX IF NOT EXISTS idx_model_pricings_alias ON model.model_pricings (model_alias, effective_from DESC);

CREATE TABLE IF NOT EXISTS model.rate_limit_configs (
    id            UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    scope         model.rate_limit_scope NOT NULL,
    scope_id      UUID,
    model_alias   VARCHAR(128)  REFERENCES model.model_aliases(alias),
    rpm_limit     INTEGER,
    tpm_limit     INTEGER,
    cpm_limit_usd NUMERIC(10,4),
    cph_limit_usd NUMERIC(10,4),
    is_active     BOOLEAN       NOT NULL DEFAULT true,
    created_by    UUID          NOT NULL REFERENCES auth.users(id),
    created_at    TIMESTAMPTZ   NOT NULL DEFAULT now(),
    updated_at    TIMESTAMPTZ   NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_rate_limit_configs_scope ON model.rate_limit_configs (scope, scope_id) WHERE is_active = true;

-- migration 0024 와 동일. model_alias 는 키에 넣지 않는다 — upsert 가 alias 무관하게
-- 해당 scope 의 활성 행 전부를 비활성화하므로, alias 를 넣으면 실제 중복 창이 열린다.
-- COALESCE(scope_id, ...) 는 필수 — GLOBAL scope 는 scope_id IS NULL 이고,
-- unique index 에서 NULL 은 서로 구별되므로 그냥 (scope, scope_id) 로는 보호되지 않는다.
DO $$
BEGIN
        -- 업그레이드 경로: COALESCE 도입 전의 구 정의((scope, scope_id) —
        -- 10차 리뷰에서 추가됨)가 같은 이름으로 남아 있으면 IF NOT EXISTS 가
        -- 조용히 스킵하고 GLOBAL(scope_id NULL) 중복이 계속 허용된다.
        IF EXISTS (
            SELECT 1 FROM pg_indexes
            WHERE schemaname = 'model' AND indexname = 'uq_rate_limit_configs_active'
              AND strpos(COALESCE(
                  pg_get_indexdef(to_regclass('model.uq_rate_limit_configs_active')),
                  ''
              ), 'COALESCE') = 0
        ) THEN
            DROP INDEX model.uq_rate_limit_configs_active;
        END IF;
        CREATE UNIQUE INDEX IF NOT EXISTS uq_rate_limit_configs_active
        ON model.rate_limit_configs (scope, COALESCE(scope_id, '00000000-0000-0000-0000-000000000000'::uuid))
        WHERE is_active = true;
EXCEPTION WHEN unique_violation THEN
    RAISE WARNING 'uq_rate_limit_configs_active: 기존 중복 데이터로 유니크 인덱스 생성 건너뜀 — 운영 remediation 필요';
END $$;

-- ------------------------------------------------------------
-- 팀별 모델 접근 제어
-- 정책: team_id 기준 행 0개 = 전체 허용 (하위 호환), 행 존재 = 화이트리스트
-- ------------------------------------------------------------

CREATE TABLE IF NOT EXISTS model.team_allowed_models (
    team_id      UUID         NOT NULL REFERENCES auth.teams(id) ON DELETE CASCADE,
    model_alias  VARCHAR(128) NOT NULL REFERENCES model.model_aliases(alias),
    created_by   UUID         NOT NULL REFERENCES auth.users(id),
    created_at   TIMESTAMPTZ  NOT NULL DEFAULT now(),
    PRIMARY KEY (team_id, model_alias)
);

CREATE INDEX IF NOT EXISTS idx_team_allowed_models_team ON model.team_allowed_models (team_id);

-- 사용자별 모델 접근 제어(팀 정책의 개별 사용자 override). 우선순위: user > team > none.
--   user 행 존재  → 이 화이트리스트만 적용(팀 무시).
--   user 행 0개   → team_allowed_models 로 폴백(override 해제).
-- ★ team_allowed_models 와 달리 "0행=전체허용"이 아니라 "0행=팀 폴백"이다(스냅샷 시점 해결).
--   국가핵심기술 등 동일 팀 내 개별 인원 제한용. (260626_comm_customer 항목2)
CREATE TABLE IF NOT EXISTS model.user_allowed_models (
    user_id      UUID         NOT NULL REFERENCES auth.users(id) ON DELETE CASCADE,
    model_alias  VARCHAR(128) NOT NULL REFERENCES model.model_aliases(alias),
    created_by   UUID         NOT NULL REFERENCES auth.users(id),
    created_at   TIMESTAMPTZ  NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, model_alias)
);
CREATE INDEX IF NOT EXISTS idx_user_allowed_models_user ON model.user_allowed_models (user_id);

-- 사용자별 허용 클라이언트(앱) 정책. 행 0개 = 전체 허용(claude-code + cowork + codex).
-- team_allowed_models 와 동일 관례(0행=allow-all). client 는 client_identifier 토큰만.
-- codex 는 opt-in 권장: allow-all(0행) 이면 누구나 UA 만으로 GPT-5.5 접근 가능하므로
-- 운영에서는 명시 행으로 entitlement 제어(신뢰축 = allowed_clients/model allowlist).
CREATE TABLE IF NOT EXISTS auth.user_allowed_clients (
    user_id    UUID        NOT NULL REFERENCES auth.users(id) ON DELETE CASCADE,
    client     VARCHAR(32) NOT NULL CHECK (client IN ('claude-code','cowork','codex')),
    created_by UUID        NOT NULL REFERENCES auth.users(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, client)
);
CREATE INDEX IF NOT EXISTS idx_user_allowed_clients_user ON auth.user_allowed_clients (user_id);

-- 팀/조직별 허용 클라이언트(앱) 정책 — user_allowed_clients 의 상위 정책.
-- 우선순위 user > team > org > 제한없음 (alembic 0038). 행 0개 = 상위로 폴백,
-- 최종적으로도 없으면 전체 허용. model_aliases.allowed_clients 의 {}=전면거부와
-- 반대 의미이므로 혼동 금지.
CREATE TABLE IF NOT EXISTS auth.team_allowed_clients (
    team_id    UUID        NOT NULL REFERENCES auth.teams(id) ON DELETE CASCADE,
    client     VARCHAR(32) NOT NULL CHECK (client IN ('claude-code','cowork','codex')),
    created_by UUID        NOT NULL REFERENCES auth.users(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (team_id, client)
);
CREATE INDEX IF NOT EXISTS idx_team_allowed_clients_team ON auth.team_allowed_clients (team_id);

CREATE TABLE IF NOT EXISTS auth.org_allowed_clients (
    org_id     UUID        NOT NULL REFERENCES auth.organizations(id) ON DELETE CASCADE,
    client     VARCHAR(32) NOT NULL CHECK (client IN ('claude-code','cowork','codex')),
    created_by UUID        NOT NULL REFERENCES auth.users(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (org_id, client)
);

-- ------------------------------------------------------------
-- Budget-aware 모델 다운그레이드 (model.model_aliases FK 때문에 model 블록 이후 정의)
-- 사용자/팀의 월 예산 소진율이 임계치(threshold_pct) 초과 시 상위→하위 모델 자동 전환.
-- One-hop only (chain follow 없음). scope+scope_id 패턴 일관.
-- ------------------------------------------------------------

CREATE TABLE IF NOT EXISTS budget.downgrade_policies (
    id                UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    scope             budget.budget_scope NOT NULL,
    scope_id          UUID                NOT NULL,
    threshold_pct     INTEGER             NOT NULL,
    from_model_alias  VARCHAR(128)        NOT NULL REFERENCES model.model_aliases(alias),
    to_model_alias    VARCHAR(128)        NOT NULL REFERENCES model.model_aliases(alias),
    is_active         BOOLEAN             NOT NULL DEFAULT true,
    created_by        UUID                NOT NULL REFERENCES auth.users(id),
    created_at        TIMESTAMPTZ         NOT NULL DEFAULT now(),
    CONSTRAINT ck_downgrade_threshold_range CHECK (threshold_pct BETWEEN 1 AND 100),
    CONSTRAINT ck_downgrade_no_self_loop   CHECK (from_model_alias <> to_model_alias)
);

CREATE INDEX IF NOT EXISTS idx_downgrade_policies_scope
    ON budget.downgrade_policies (scope, scope_id)
    WHERE is_active;

DO $$
BEGIN
        -- 업그레이드 경로: from_model_alias 도입 전의 구 정의((scope, scope_id))
        -- 가 같은 이름으로 남아 있으면 IF NOT EXISTS 가 조용히 스킵한다.
        IF EXISTS (
            SELECT 1 FROM pg_indexes
            WHERE schemaname = 'budget' AND indexname = 'idx_downgrade_policies_unique_active'
              AND strpos(COALESCE(
                  pg_get_indexdef(to_regclass('budget.idx_downgrade_policies_unique_active')),
                  ''
              ), 'from_model_alias') = 0
        ) THEN
            DROP INDEX budget.idx_downgrade_policies_unique_active;
        END IF;
        CREATE UNIQUE INDEX IF NOT EXISTS idx_downgrade_policies_unique_active
        ON budget.downgrade_policies (scope, scope_id, from_model_alias)
        WHERE is_active;
EXCEPTION WHEN unique_violation THEN
    RAISE WARNING 'idx_downgrade_policies_unique_active: 기존 중복 데이터로 유니크 인덱스 생성 건너뜀 — 운영 remediation 필요';
END $$;

-- 웹 검색 월 검색 수 한도 + 요청당 상한 (migration 0059). 예산·HARD_BLOCK 과 별개 —
-- 한도 초과 시 게이트웨이는 web_search 도구만 빼고 모델 호출은 그대로 보낸다(soft block).
-- ORG(scope_id NULL) 한도 = 사용자 1인 기본, TEAM 한도 = 팀 공용 풀, USER 한도 = 개인 덮어쓰기.
-- per_request_cap: USER → TEAM → ORG → 게이트웨이 env 기본. NULL = 상속. 월 한도 0 = 금지.
CREATE TABLE IF NOT EXISTS budget.web_search_policies (
    id                  UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    scope               VARCHAR(8)  NOT NULL,
    scope_id            UUID,
    monthly_query_limit INTEGER,
    per_request_cap     INTEGER,
    updated_by          UUID REFERENCES auth.users(id),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT ck_wsp_scope CHECK (scope IN ('ORG', 'TEAM', 'USER')),
    CONSTRAINT ck_wsp_scope_id CHECK ((scope = 'ORG') = (scope_id IS NULL)),
    CONSTRAINT ck_wsp_limit CHECK (monthly_query_limit IS NULL OR monthly_query_limit >= 0),
    CONSTRAINT ck_wsp_cap CHECK (per_request_cap IS NULL OR per_request_cap BETWEEN 1 AND 50)
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_web_search_policies_scope
    ON budget.web_search_policies (scope, COALESCE(scope_id, '00000000-0000-0000-0000-000000000000'::uuid));

-- ============================================================
-- usage schema — Enums
-- ============================================================

-- CANCELLED(0062): 클라이언트가 끊은 스트림 — 업스트림이 처리한 토큰은 청구 대상(행은 남는다).
-- 기존 설치본은 alembic 0062 가 ADD VALUE 로 수렴시킨다(트랜잭션 밖 실행).
DO $$ BEGIN CREATE TYPE usage.usage_status AS ENUM ('SUCCESS', 'ERROR', 'TIMEOUT', 'CANCELLED'); EXCEPTION WHEN duplicate_object THEN null; END $$;
DO $$ BEGIN CREATE TYPE usage.roi_scope    AS ENUM ('USER', 'TEAM', 'DEPT', 'GLOBAL'); EXCEPTION WHEN duplicate_object THEN null; END $$;

-- ============================================================
-- usage schema — Tables
-- ============================================================

CREATE TABLE IF NOT EXISTS usage.usage_logs (
    id                     UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    request_id             VARCHAR(128)  NOT NULL UNIQUE,
    user_id                UUID          NOT NULL REFERENCES auth.users(id),
    team_id                UUID          NOT NULL REFERENCES auth.teams(id),
    dept_id                UUID          NOT NULL REFERENCES auth.departments(id),
    model_alias            VARCHAR(128)  NOT NULL,
    provider               VARCHAR(32)   NOT NULL,
    input_tokens           INTEGER       NOT NULL,
    output_tokens          INTEGER       NOT NULL,
    -- Anthropic Prompt Caching 비용 정확 추적 (FR-3.3). cache_creation 1.25x, cache_read 0.1x 단가.
    cache_creation_tokens  INTEGER       NOT NULL DEFAULT 0,
    cache_read_tokens      INTEGER       NOT NULL DEFAULT 0,
    -- reasoning 토큰 가시화 서브메트릭(0019). 청구 입력 아님 — OpenAI/GPT-5.5 는 reasoning 을
    -- output_tokens 안에 이미 포함하므로 cost/total/TPM 에 재가산 금지. Anthropic extended
    -- thinking 토큰도 여기 기록(없으면 0). 3-client(claude-code/cowork/codex) 공통.
    reasoning_tokens       INTEGER       NOT NULL DEFAULT 0,
    -- 서버사이드 web search 호출 횟수(0020). 청구/토큰 아님 — 가시화·귀속 메트릭(reasoning_tokens
    -- 와 동일 취급, cost/total/TPM 에서 제외). web_search_loop 가 성공 검색마다 1 증가. AgentCore
    -- WebSearch($7/1k) 를 client 별로 귀속하는 용도. 검색 없거나 기능 off 면 0.
    web_search_count       INTEGER       NOT NULL DEFAULT 0,
    -- AgentCore Web Search 비용(0058) — 모니터링 전용, cost_usd·예산과 별개. 워커가 기록 시점
    -- 단가(system_settings.web_search_pricing)로 web_search_count×단가/1000 을 고정한다.
    -- NULL = 추적 이전(기능 배포 전 행), 0 = 추적 중·검색 없음. 그래서 DEFAULT 없음.
    web_search_cost_usd    NUMERIC(14,6),
    cost_usd               NUMERIC(10,6) NOT NULL,
    latency_ms             INTEGER       NOT NULL,
    -- TTFT(time to first token) in ms. 스트리밍 첫 콘텐츠 델타까지의 시간.
    -- 비스트리밍/미검출은 latency_ms와 동일. 과거 데이터는 NULL.
    ttft_ms                INTEGER,
    status                 usage.usage_status NOT NULL,
    requested_at           TIMESTAMPTZ   NOT NULL,
    completed_at           TIMESTAMPTZ   NOT NULL,
    -- FR-3.3 리팩터 (2026-04-20): 스트리밍/추정/다운그레이드 플래그.
    -- is_streaming: SSE 스트리밍 여부(관측성). estimated_usage: KI-08 tokenizer 역산 플래그.
    -- downgraded_from: FR-3.6 budget-aware downgrade 시 원래 요청 모델 alias.
    -- availability_fallback_from: 모델 가용성 fallback 시 원래 요청 모델 alias (availability_fallback).
    is_streaming           BOOLEAN       NOT NULL DEFAULT false,
    estimated_usage        BOOLEAN       NOT NULL DEFAULT false,
    downgraded_from        VARCHAR(128),
    availability_fallback_from VARCHAR(128),
    sso_subject            VARCHAR(512),
    bedrock_request_id     VARCHAR(128),
    -- 요청을 인증한 VK 의 prefix (raw[:11]) — 키 단위 사용량 귀속 (migration 0051)
    key_prefix             VARCHAR(16),
    -- 클라이언트 대화 세션 키 — 본문-로그 세션 뷰어의 정확한 그룹핑 (migration 0054)
    session_id             VARCHAR(128),
    -- 단가 행이 없어 cost_usd=0 으로 기록된 행 (migration 0062, B7). 워커 재가격 잡이 단가가
    -- 생기면 비용을 채우고 false 로 내린다. 토큰이 있으면 청구 대상(billable)이다.
    pricing_missing        BOOLEAN       NOT NULL DEFAULT false
);

CREATE INDEX IF NOT EXISTS idx_usage_logs_user_time   ON usage.usage_logs (user_id, requested_at DESC);
CREATE INDEX IF NOT EXISTS idx_usage_logs_team_time   ON usage.usage_logs (team_id, requested_at DESC);
-- 명시적 세션 키 조회 (migration 0054) — 부분 인덱스라 NULL 구 행은 인덱스 밖.
-- ⚠️ 기존 설치본은 usage_logs 가 CREATE IF NOT EXISTS 로 건너뛰어져 session_id 가
--    없다 — 컬럼은 alembic 0054 가 ALTER 로 넣는다. init 이 alembic 보다 먼저
--    도므로(run_migration.sh 순서) 컬럼 존재 가드 없이 인덱스를 만들면
--    기존 설치본에서 ERROR 로 migration Job 전체가 죽는다 (prod 2026-11-11 실측).
--    컬럼이 없으면 건너뛰고, 뒤의 0054 가 같은 이름으로 인덱스를 만든다.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM information_schema.columns
               WHERE table_schema = 'usage' AND table_name = 'usage_logs'
                 AND column_name = 'session_id') THEN
        CREATE INDEX IF NOT EXISTS idx_usage_logs_session
            ON usage.usage_logs (session_id, requested_at)
            WHERE session_id IS NOT NULL;
    END IF;
END $$;
CREATE INDEX IF NOT EXISTS idx_usage_logs_model_time  ON usage.usage_logs (model_alias, requested_at DESC);
-- bedrock_request_id 도 인라인 전용 컬럼 — 어느 alembic 도 추가하지 않아
-- 컬럼 결손 설치본은 **파일 끝의 백필 이전**에 이 인덱스에서 ERROR 로 죽는다
-- (session_id 와 같은 2026-11-11 prod 사고 클래스인데, 그 쪽은 alembic 가
-- 치유해주는 반면 이건 영구 실패다 — 6차 리뷰 m2). 컬럼이 없으면 건너뛰고
-- 파일 끝의 백필+재시도가 수렴시킨다.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM information_schema.columns
               WHERE table_schema = 'usage' AND table_name = 'usage_logs'
                 AND column_name = 'bedrock_request_id') THEN
        CREATE INDEX IF NOT EXISTS idx_usage_logs_bedrock_req
            ON usage.usage_logs (bedrock_request_id);
    END IF;
END $$;

-- 일별 사용량 집계 (FR-4a.2 /v1/usage/me 과거 일자 + Analytics 사용자×모델 표).
-- Granularity(0060 v2): (date, user_id, team_id, dept_id, model_alias, client, status).
-- date 는 REPORTING_TIMEZONE 캘린더 날짜. cost-recorder-worker 가 리포팅 tz 00:10 에
-- 최근 N일 + dirty 날짜를 날짜 단위로 DELETE+INSERT 재집계한다(daily_aggregate_days 참조).
-- client/status 가 NULL 인 행 = 0060 이전 입도(레거시) — 재집계 시 교체된다.
CREATE TABLE IF NOT EXISTS usage.daily_aggregates (
    id                     UUID          PRIMARY KEY DEFAULT gen_random_uuid(),
    date                   DATE          NOT NULL,
    user_id                UUID          NOT NULL REFERENCES auth.users(id),
    team_id                UUID          NOT NULL REFERENCES auth.teams(id),
    dept_id                UUID          NOT NULL REFERENCES auth.departments(id),
    model_alias            VARCHAR(128)  NOT NULL,
    -- 토큰/건수는 SUM(integer) 결과(bigint)를 받는다 — INTEGER 로 두면 하루 합계가
    -- 2.1B 를 넘는 사용자·모델 조합 하나가 그날 집계 전체를 numeric out of range 로
    -- 죽인다(0044 마이그레이션).
    input_tokens           BIGINT        NOT NULL DEFAULT 0,
    output_tokens          BIGINT        NOT NULL DEFAULT 0,
    cache_creation_tokens  BIGINT        NOT NULL DEFAULT 0,
    cache_read_tokens      BIGINT        NOT NULL DEFAULT 0,
    total_tokens           BIGINT        NOT NULL DEFAULT 0,
    total_cost_usd         NUMERIC(12,6) NOT NULL DEFAULT 0,
    request_count          BIGINT        NOT NULL DEFAULT 0,
    created_at             TIMESTAMPTZ   NOT NULL DEFAULT now(),
    -- 0060: COALESCE(usage_logs.client,'other') / usage_logs.status / count(*) / SUM(latency_ms)
    client                 VARCHAR(32),
    status                 usage.usage_status,
    call_count             BIGINT        NOT NULL DEFAULT 0,
    latency_ms_sum         BIGINT        NOT NULL DEFAULT 0,
    -- 0061: 웹 검색(상태 무관) — 수 / 비용(NULL=추적 행 없음) / 비용 NULL 행의 검색 수
    web_search_count       BIGINT        NOT NULL DEFAULT 0,
    web_search_cost_usd    NUMERIC(16,6),
    web_search_untracked   BIGINT        NOT NULL DEFAULT 0
);

-- 0060 컬럼 수렴 — CREATE TABLE IF NOT EXISTS 는 기존 설치본에서 no-op 이라 init SQL 이
-- alembic 보다 먼저 도는 배포에서 아래 인덱스가 없는 컬럼을 참조하지 않게 먼저 놓는다.
-- (옛 유니크 (date,user_id,model_alias) 제거는 alembic 0060 이 한다.)
DO $$
DECLARE
    c record;
BEGIN
    FOR c IN
        SELECT * FROM (VALUES
            ('client',          'VARCHAR(32)'),
            ('status',          'usage.usage_status'),
            ('call_count',      'BIGINT NOT NULL DEFAULT 0'),
            ('latency_ms_sum',  'BIGINT NOT NULL DEFAULT 0')
        ) AS v(name, def)
    LOOP
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                           WHERE table_schema = 'usage' AND table_name = 'daily_aggregates'
                             AND column_name = c.name) THEN
                EXECUTE format('ALTER TABLE usage.daily_aggregates ADD COLUMN %I %s',
                               c.name, c.def);
            END IF;
        EXCEPTION WHEN duplicate_column THEN NULL;
        END;
    END LOOP;
END $$;

CREATE UNIQUE INDEX IF NOT EXISTS uq_daily_aggregates_grain ON usage.daily_aggregates
    (date, user_id, team_id, dept_id, model_alias, client, status);

CREATE INDEX IF NOT EXISTS idx_daily_aggregates_user_date ON usage.daily_aggregates (user_id, date DESC);
CREATE INDEX IF NOT EXISTS idx_daily_aggregates_team_date ON usage.daily_aggregates (team_id, date DESC);
CREATE INDEX IF NOT EXISTS idx_daily_aggregates_date      ON usage.daily_aggregates (date DESC);

-- 0060 일자 레지스트리 — admin-api 는 grain_version=2 · NOT dirty · tz=REPORTING_TIMEZONE 인
-- 날짜만 롤업에서 읽는다(나머지는 raw). dirty 는 과거 날짜에 늦게 도착한 usage_logs 를
-- 워커가 표시하고, 다음 야간 잡이 나이와 무관하게 재집계한다.
CREATE TABLE IF NOT EXISTS usage.daily_aggregate_days (
    date           DATE        PRIMARY KEY,
    tz             VARCHAR(64),
    grain_version  SMALLINT    NOT NULL DEFAULT 0,
    dirty          BOOLEAN     NOT NULL DEFAULT false,
    aggregated_at  TIMESTAMPTZ,
    -- 0061: 마지막 재집계 실패(skip-forward). 성공하면 NULL 로 지운다.
    failed_at      TIMESTAMPTZ,
    last_error     TEXT
);
CREATE INDEX IF NOT EXISTS idx_daily_aggregate_days_dirty
    ON usage.daily_aggregate_days (date) WHERE dirty;

-- 0060 월 누적 계층 — period(월 1일)부터 covered_through 까지의 일별 롤업 합(같은 입도).
-- 긴 custom 구간은 통째 포함되는 달을 여기서 읽는다. 파생 캐시라 FK 를 두지 않는다.
CREATE TABLE IF NOT EXISTS usage.monthly_aggregates (
    period                 DATE          NOT NULL,
    user_id                UUID          NOT NULL,
    team_id                UUID          NOT NULL,
    dept_id                UUID          NOT NULL,
    model_alias            VARCHAR(128)  NOT NULL,
    client                 VARCHAR(32)   NOT NULL,
    status                 usage.usage_status NOT NULL,
    input_tokens           BIGINT        NOT NULL DEFAULT 0,
    output_tokens          BIGINT        NOT NULL DEFAULT 0,
    cache_creation_tokens  BIGINT        NOT NULL DEFAULT 0,
    cache_read_tokens      BIGINT        NOT NULL DEFAULT 0,
    total_tokens           BIGINT        NOT NULL DEFAULT 0,
    total_cost_usd         NUMERIC(16,6) NOT NULL DEFAULT 0,
    call_count             BIGINT        NOT NULL DEFAULT 0,
    request_count          BIGINT        NOT NULL DEFAULT 0,
    latency_ms_sum         BIGINT        NOT NULL DEFAULT 0,
    web_search_count       BIGINT        NOT NULL DEFAULT 0,
    web_search_cost_usd    NUMERIC(16,6),
    web_search_untracked   BIGINT        NOT NULL DEFAULT 0
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_monthly_aggregates_grain ON usage.monthly_aggregates
    (period, user_id, team_id, dept_id, model_alias, client, status);
CREATE INDEX IF NOT EXISTS idx_monthly_aggregates_user_period
    ON usage.monthly_aggregates (user_id, period);
CREATE TABLE IF NOT EXISTS usage.monthly_aggregate_months (
    period           DATE        PRIMARY KEY,
    tz               VARCHAR(64) NOT NULL,
    covered_through  DATE        NOT NULL,
    built_at         TIMESTAMPTZ NOT NULL,
    -- 0061: 3 = 웹 검색 열이 채워진 월. admin-api 는 3 이상만 읽는다.
    grain_version    SMALLINT    NOT NULL DEFAULT 2
);

-- 0061 수렴 — 웹 검색 열(롤업 2종) · 월 레지스트리 grain · 일 레지스트리 실패 기록.
-- CREATE TABLE IF NOT EXISTS 가 기존 설치본에서 no-op 이라 열은 여기서 따로 놓는다(멱등).
DO $$
DECLARE
    c record;
BEGIN
    FOR c IN
        SELECT * FROM (VALUES
            ('daily_aggregates',         'web_search_count',     'BIGINT NOT NULL DEFAULT 0'),
            ('daily_aggregates',         'web_search_cost_usd',  'NUMERIC(16,6)'),
            ('daily_aggregates',         'web_search_untracked', 'BIGINT NOT NULL DEFAULT 0'),
            ('monthly_aggregates',       'web_search_count',     'BIGINT NOT NULL DEFAULT 0'),
            ('monthly_aggregates',       'web_search_cost_usd',  'NUMERIC(16,6)'),
            ('monthly_aggregates',       'web_search_untracked', 'BIGINT NOT NULL DEFAULT 0'),
            ('monthly_aggregate_months', 'grain_version',        'SMALLINT NOT NULL DEFAULT 2'),
            ('daily_aggregate_days',     'failed_at',            'TIMESTAMPTZ'),
            ('daily_aggregate_days',     'last_error',           'TEXT')
        ) AS v(tbl, name, def)
    LOOP
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                           WHERE table_schema = 'usage' AND table_name = c.tbl
                             AND column_name = c.name) THEN
                EXECUTE format('ALTER TABLE usage.%I ADD COLUMN %I %s', c.tbl, c.name, c.def);
            END IF;
        EXCEPTION WHEN duplicate_column THEN NULL;
        END;
    END LOOP;
END $$;

-- 0061 시간별 롤업 — 리포팅 tz 날짜 00:00 부터 1시간 버킷(hour_start, UTC 저장). 오늘(과 아직
-- 일 집계가 없는 날)의 완료된 시간만 담고, 그 날짜의 일 집계가 끝나면 워커가 지운다.
-- 입도는 daily_aggregates 와 같다. 파생 캐시라 FK 를 두지 않는다.
CREATE TABLE IF NOT EXISTS usage.hourly_aggregates (
    hour_start             TIMESTAMPTZ   NOT NULL,
    date                   DATE          NOT NULL,
    user_id                UUID          NOT NULL,
    team_id                UUID          NOT NULL,
    dept_id                UUID          NOT NULL,
    model_alias            VARCHAR(128)  NOT NULL,
    client                 VARCHAR(32)   NOT NULL,
    status                 usage.usage_status NOT NULL,
    input_tokens           BIGINT        NOT NULL DEFAULT 0,
    output_tokens          BIGINT        NOT NULL DEFAULT 0,
    cache_creation_tokens  BIGINT        NOT NULL DEFAULT 0,
    cache_read_tokens      BIGINT        NOT NULL DEFAULT 0,
    total_tokens           BIGINT        NOT NULL DEFAULT 0,
    total_cost_usd         NUMERIC(16,6) NOT NULL DEFAULT 0,
    call_count             BIGINT        NOT NULL DEFAULT 0,
    request_count          BIGINT        NOT NULL DEFAULT 0,
    latency_ms_sum         BIGINT        NOT NULL DEFAULT 0,
    web_search_count       BIGINT        NOT NULL DEFAULT 0,
    web_search_cost_usd    NUMERIC(16,6),
    web_search_untracked   BIGINT        NOT NULL DEFAULT 0
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_hourly_aggregates_grain ON usage.hourly_aggregates
    (hour_start, user_id, team_id, dept_id, model_alias, client, status);
CREATE INDEX IF NOT EXISTS idx_hourly_aggregates_date ON usage.hourly_aggregates (date);
CREATE TABLE IF NOT EXISTS usage.hourly_aggregate_hours (
    hour_start     TIMESTAMPTZ PRIMARY KEY,
    date           DATE        NOT NULL,
    tz             VARCHAR(64) NOT NULL,
    grain_version  SMALLINT    NOT NULL,
    aggregated_at  TIMESTAMPTZ NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_hourly_aggregate_hours_date
    ON usage.hourly_aggregate_hours (date);

-- 0061 늦은 로그 표시 — batch_flusher 가 지난 시간/날짜의 usage_logs 를 넣을 때 같은 트랜잭션에서
-- INSERT 한다. 유니크가 없어 flush 가 어떤 잠금도 기다리지 않는다(레지스트리 UPDATE 대체).
-- hour_start IS NULL = 날짜 표시, NOT NULL = 시간 표시. 집계 트랜잭션이 자기 스냅샷이 본 표시만 지운다.
CREATE TABLE IF NOT EXISTS usage.rollup_dirty_marks (
    id          UUID        PRIMARY KEY DEFAULT gen_random_uuid(),
    date        DATE        NOT NULL,
    hour_start  TIMESTAMPTZ,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_rollup_dirty_marks_date ON usage.rollup_dirty_marks (date);
CREATE INDEX IF NOT EXISTS idx_rollup_dirty_marks_hour ON usage.rollup_dirty_marks (hour_start)
    WHERE hour_start IS NOT NULL;

-- 요청별 추론/도구 추적 (observability). gateway-proxy 가 응답 본문에서 trace_extractor
-- 로 뽑은 PII-safe 요약(thinking 요약/tool_use/redacted 카운트)을 cost:stream 에 실어
-- cost-recorder-worker 가 INSERT. usage_logs 와 1:1(request_id FK), 별도 테이블인 이유:
--   (1) 본문이 커서 hot-path usage_logs row 를 부풀리면 안 됨,
--   (2) reasoning/tool input 은 민감 → 보존정책·접근권한을 usage_logs 와 분리,
--   (3) trace 는 opt-in/샘플링 대상이라 누락이 정상(LEFT JOIN).
-- 보존정책: requested_at 기준 N일 후 파기 권장(cron). raw chain-of-thought 는 저장 안 함
--   (API 가 summary 만 제공). redacted_thinking 은 암호화라 카운트만(내용 없음).
CREATE TABLE IF NOT EXISTS usage.request_traces (
    request_id               VARCHAR(128)  PRIMARY KEY REFERENCES usage.usage_logs(request_id) ON DELETE CASCADE,
    model_alias              VARCHAR(128)  NOT NULL,
    -- trace_extractor.extract_trace() 출력 전체(thinking_summary/tool_uses/
    -- redacted_thinking_count/text_preview/block_types). 스키마 진화에 유연하도록 JSONB.
    trace                    JSONB         NOT NULL,
    -- 빠른 필터/집계용 비정규화 컬럼(JSONB 안 파지 않고 인덱스 가능).
    tool_use_count           INTEGER       NOT NULL DEFAULT 0,
    has_thinking             BOOLEAN       NOT NULL DEFAULT false,
    redacted_thinking_count  INTEGER       NOT NULL DEFAULT 0,
    requested_at             TIMESTAMPTZ   NOT NULL,
    created_at               TIMESTAMPTZ   NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_request_traces_requested_at ON usage.request_traces (requested_at DESC);
-- "도구를 실제로 쓴 요청만" 류 조회 가속(partial index).
CREATE INDEX IF NOT EXISTS idx_request_traces_tool_use     ON usage.request_traces (requested_at DESC)
    WHERE tool_use_count > 0;
-- tool_use name 같은 JSONB 내부 필드 검색용(GIN).
CREATE INDEX IF NOT EXISTS idx_request_traces_trace_gin    ON usage.request_traces USING GIN (trace);

CREATE TABLE IF NOT EXISTS usage.roi_aggregations (
    id                           UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    period                       VARCHAR(7)    NOT NULL,  -- YYYY-MM
    scope                        usage.roi_scope NOT NULL,
    scope_id                     UUID,

    -- Cost metrics
    total_cost_usd               NUMERIC(12,4) NOT NULL DEFAULT 0,
    cost_per_user_usd            NUMERIC(10,4) NOT NULL DEFAULT 0,
    budget_utilization_pct       NUMERIC(5,2)  NOT NULL DEFAULT 0,
    cost_by_model                JSONB         NOT NULL DEFAULT '{}',

    -- Activity metrics
    active_users                 INTEGER       NOT NULL DEFAULT 0,
    active_user_rate_pct         NUMERIC(5,2)  NOT NULL DEFAULT 0,
    requests_per_user_per_day    NUMERIC(8,2)  NOT NULL DEFAULT 0,
    activation_gap_pct           NUMERIC(5,2)  NOT NULL DEFAULT 0,

    -- Productivity metrics (Post-MVP, nullable)
    code_acceptance_rate_pct     NUMERIC(5,2),
    cost_per_accepted_code_usd   NUMERIC(10,4),
    generated_lines_per_session  NUMERIC(8,2),

    -- ROI index (Post-MVP, nullable)
    roi_index                    NUMERIC(8,4),

    aggregated_at                TIMESTAMPTZ   NOT NULL DEFAULT now(),
    aggregated_by                VARCHAR(64)   NOT NULL
);

DO $$
BEGIN
        -- 업그레이드 경로: scope_id 도입 전의 구 정의((period, scope))가 같은
        -- 이름으로 남아 있으면 IF NOT EXISTS 가 조용히 스킵한다.
        IF EXISTS (
            SELECT 1 FROM pg_indexes
            WHERE schemaname = 'usage' AND indexname = 'idx_roi_aggregations_unique'
              AND strpos(COALESCE(
                  pg_get_indexdef(to_regclass('usage.idx_roi_aggregations_unique')),
                  ''
              ), 'scope_id') = 0
        ) THEN
            DROP INDEX usage.idx_roi_aggregations_unique;
        END IF;
        CREATE UNIQUE INDEX IF NOT EXISTS idx_roi_aggregations_unique ON usage.roi_aggregations (period, scope, scope_id);
EXCEPTION WHEN unique_violation THEN
    RAISE WARNING 'idx_roi_aggregations_unique: 기존 중복 데이터로 유니크 인덱스 생성 건너뜀 — 운영 remediation 필요';
END $$;

-- ============================================================
-- usage schema — Productivity & Git Events (ROI 생산성 추적)
-- ============================================================

DO $$ BEGIN CREATE TYPE usage.productivity_event_type AS ENUM ('CODE_GENERATED', 'CODE_ACCEPTED', 'CODE_REJECTED'); EXCEPTION WHEN duplicate_object THEN null; END $$;
DO $$ BEGIN CREATE TYPE usage.git_event_type AS ENUM ('COMMIT', 'PR_OPENED', 'PR_MERGED'); EXCEPTION WHEN duplicate_object THEN null; END $$;

CREATE TABLE IF NOT EXISTS usage.productivity_events (
    id               UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id          UUID          NOT NULL REFERENCES auth.users(id),
    team_id          UUID          REFERENCES auth.teams(id),
    event_type       usage.productivity_event_type NOT NULL,
    session_id       VARCHAR(128),
    model_alias      VARCHAR(128),
    lines_generated  INTEGER       NOT NULL DEFAULT 0,
    lines_accepted   INTEGER       NOT NULL DEFAULT 0,
    language         VARCHAR(64),
    created_at       TIMESTAMPTZ   NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_productivity_events_user_time ON usage.productivity_events (user_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_productivity_events_team_time ON usage.productivity_events (team_id, created_at DESC);

CREATE TABLE IF NOT EXISTS usage.git_events (
    id             UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id        UUID          REFERENCES auth.users(id),
    user_email     VARCHAR(320)  NOT NULL,
    event_type     usage.git_event_type NOT NULL,
    repo           VARCHAR(512)  NOT NULL,
    ref            VARCHAR(256),
    commit_count   INTEGER       NOT NULL DEFAULT 0,
    created_at     TIMESTAMPTZ   NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_git_events_user_time ON usage.git_events (user_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_git_events_email_time ON usage.git_events (user_email, created_at DESC);

-- ============================================================
-- audit schema — Tables
-- ============================================================

CREATE TABLE IF NOT EXISTS audit.audit_logs (
    id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    timestamp       TIMESTAMPTZ  NOT NULL DEFAULT now(),
    actor_user_id   UUID         NOT NULL,
    actor_role      VARCHAR(32)  NOT NULL,
    action          VARCHAR(128) NOT NULL,
    resource_type   VARCHAR(64)  NOT NULL,
    resource_id     VARCHAR(256) NOT NULL,
    changes         JSONB        NOT NULL DEFAULT '{}',
    result          VARCHAR(32)  NOT NULL,  -- SUCCESS / FAILURE
    ip_address      VARCHAR(45)  NOT NULL,
    request_id      VARCHAR(128) NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_audit_logs_actor   ON audit.audit_logs (actor_user_id, timestamp DESC);
CREATE INDEX IF NOT EXISTS idx_audit_logs_action  ON audit.audit_logs (action, timestamp DESC);
CREATE INDEX IF NOT EXISTS idx_audit_logs_resource ON audit.audit_logs (resource_type, resource_id, timestamp DESC);

CREATE TABLE IF NOT EXISTS audit.cache_invalidation_failures (
    id            UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    cache_key     VARCHAR(512) NOT NULL,
    failed_at     TIMESTAMPTZ  NOT NULL DEFAULT now(),
    retry_count   INTEGER      NOT NULL DEFAULT 0,
    last_retry_at TIMESTAMPTZ,
    resolved_at   TIMESTAMPTZ,
    context       JSONB        NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS idx_cache_inv_failures_unresolved ON audit.cache_invalidation_failures (failed_at)
    WHERE resolved_at IS NULL;

-- ============================================================
-- auth schema — Service tokens (외부 시스템 admin-api 인증)
-- ============================================================

-- service_tokens: external-system bearer tokens for admin-api (svc-...).
-- sha256 hash 만 저장하고 plaintext 는 issue/rotate 시 1회만 반환. (alembic 0015)
CREATE TABLE IF NOT EXISTS auth.service_tokens (
    id           UUID         PRIMARY KEY DEFAULT gen_random_uuid(),
    name         VARCHAR(128) NOT NULL,
    token_hash   VARCHAR(64)  NOT NULL UNIQUE,
    token_prefix VARCHAR(16)  NOT NULL,
    created_by   UUID         NOT NULL REFERENCES auth.users(id),
    created_at   TIMESTAMPTZ  NOT NULL DEFAULT now(),
    expires_at   TIMESTAMPTZ  NOT NULL,
    revoked_at   TIMESTAMPTZ,
    rotated_from UUID         REFERENCES auth.service_tokens(id)
);

CREATE INDEX IF NOT EXISTS idx_service_tokens_hash ON auth.service_tokens (token_hash);


-- ⚠️ 아래 블록은 **선택적 문서화가 아니라 필수**다.
--
-- ⚠️ 위치가 중요하다 — 이 블록은 파일 **맨 끝**에 있어야 한다. 참조하는 테이블
--    (usage.usage_logs, usage.productivity_events)이 위에서 만들어진 뒤여야 ALTER 가
--    성립하고, init SQL 은 `ON_ERROR_STOP=1` 로 실행되므로 한 문장이 실패하면 **파일의
--    나머지가 통째로 적용되지 않는다**(실제로 이 블록을 중간에 넣었다가 생성 컬럼이
--    237개→84개로 줄었다).
--
-- 서비스들의 ORM 이 선언한 컬럼은 그 테이블의 **모든 SELECT/INSERT** 에 들어간다. 그래서
-- init SQL 로만 만든 DB(compose, 로컬 개발, alembic 이 아직 닿지 않은 환경)에 컬럼이 없으면
-- 그 기능만 죽는 것이 아니라 그 테이블을 쓰는 경로 전체가 UndefinedColumn 으로 죽는다.
-- 실제로 그런 상태였다: `usage.usage_logs.client` 가 없어 cost-recorder-worker 의 배치
-- INSERT 가 전부 실패했고(사용량 행 0개), `model.routing_profiles` 와
-- `public.system_settings` 는 테이블 자체가 없었다.
--
-- 이 파일과 ORM 의 차집합은 admin-api 의
-- tests/regression/test_high_init_sql_matches_orm.py 가 실 PG 로 자동 대조한다 —
-- 새 마이그레이션을 넣고 여기를 빠뜨리면 그 테스트가 잡는다.

-- migration 0007: 요청을 발생시킨 앱 태그(claude-code | cowork | codex | other | NULL).
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                   WHERE table_schema = 'usage' AND table_name = 'usage_logs'
                     AND column_name = 'client') THEN
        ALTER TABLE usage.usage_logs ADD COLUMN client TEXT;
    END IF;
EXCEPTION WHEN duplicate_column THEN NULL;  -- 동시 init 경합 수렴
END $$;
CREATE INDEX IF NOT EXISTS ix_usage_logs_client ON usage.usage_logs (client);

-- migration 0034: 생산성 이벤트 멱등키. 부분 유니크 인덱스라 NULL 은 중복을 허용한다
-- (멱등키를 보내지 않는 옛 클라이언트를 막지 않기 위해서다).
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                   WHERE table_schema = 'usage' AND table_name = 'productivity_events'
                     AND column_name = 'idempotency_key') THEN
        ALTER TABLE usage.productivity_events ADD COLUMN idempotency_key VARCHAR(256);
    END IF;
EXCEPTION WHEN duplicate_column THEN NULL;  -- 동시 init 경합 수렴
END $$;
DO $$
BEGIN
        -- 업그레이드 경로: 부분 유니크(WHERE idempotency_key IS NOT NULL) 전의
        -- 구 정의(전체 유니크)가 같은 이름으로 남아 있으면 IF NOT EXISTS 가
        -- 조용히 스킵하고 NULL 키 행을 계속 막는다.
        IF EXISTS (
            SELECT 1 FROM pg_indexes
            WHERE schemaname = 'usage' AND indexname = 'idx_productivity_events_idempotency'
              AND strpos(COALESCE(
                  pg_get_indexdef(to_regclass('usage.idx_productivity_events_idempotency')),
                  ''
              ), 'WHERE') = 0
        ) THEN
            DROP INDEX usage.idx_productivity_events_idempotency;
        END IF;
        CREATE UNIQUE INDEX IF NOT EXISTS idx_productivity_events_idempotency
        ON usage.productivity_events (idempotency_key)
        WHERE idempotency_key IS NOT NULL;
EXCEPTION WHEN unique_violation THEN
    RAISE WARNING 'idx_productivity_events_idempotency: 기존 중복 데이터로 유니크 인덱스 생성 건너뜀 — 운영 remediation 필요';
END $$;

-- migration 0009(+0021 web_search_enabled, +0032 backend CHECK 확장): 앱별 라우팅 프로파일.
-- ⚠️ CHECK 값은 **0032 적용 후의 최종 상태**로 만든다. 0009 시점의 ('invoke','mantle') 로
--    만들면 codex 의 bedrock_openai 백엔드 행 삽입이 CHECK 위반으로 거부된다.
CREATE TABLE IF NOT EXISTS model.routing_profiles (
    client              TEXT        PRIMARY KEY,
    backend             TEXT        NOT NULL,
    account_role_arn    TEXT,
    region              TEXT        NOT NULL,
    default_model       TEXT,
    external_id         TEXT,
    enabled             BOOLEAN     NOT NULL DEFAULT true,
    web_search_enabled  BOOLEAN     NOT NULL DEFAULT false,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT routing_profiles_backend_check
        CHECK (backend IN ('invoke','mantle','bedrock_openai'))
);
-- 이미 존재하는 테이블(0009~0021 사이에서 만들어진 DB)에도 컬럼이 있도록.
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                   WHERE table_schema = 'model' AND table_name = 'routing_profiles'
                     AND column_name = 'web_search_enabled') THEN
        ALTER TABLE model.routing_profiles
            ADD COLUMN web_search_enabled BOOLEAN NOT NULL DEFAULT false;
    END IF;
EXCEPTION WHEN duplicate_column THEN NULL;
END $$;

-- migration 0036: 런타임에 바꿀 수 있는 전역 설정. 행이 없으면 "미설정" 이고 소비자가
-- 자기 기본값을 쓴다(body logging 은 OFF).
CREATE TABLE IF NOT EXISTS public.system_settings (
    key         TEXT        PRIMARY KEY,
    value       JSONB       NOT NULL,
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_by  UUID        REFERENCES auth.users(id)
);

-- migration 0037: 모델 스펙(context_window / max_output_tokens).
-- ORM 이 매 SELECT 에 포함하므로 init SQL 로만 세운 DB 에도 있어야 한다.
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                   WHERE table_schema = 'model' AND table_name = 'model_aliases'
                     AND column_name = 'context_window') THEN
        ALTER TABLE model.model_aliases ADD COLUMN context_window INTEGER;
    END IF;
EXCEPTION WHEN duplicate_column THEN NULL;  -- 동시 init 경합 수렴
END $$;
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                   WHERE table_schema = 'model' AND table_name = 'model_aliases'
                     AND column_name = 'max_output_tokens') THEN
        ALTER TABLE model.model_aliases ADD COLUMN max_output_tokens INTEGER;
    END IF;
EXCEPTION WHEN duplicate_column THEN NULL;  -- 동시 init 경합 수렴
END $$;

-- migration 0041: 운영자가 설정한 예산 알림 임계값. UI/API/Lua 는 이미 이 값을 다루는데
-- 저장할 컬럼이 없어서, Redis 설정 키(ex=300)가 만료되면 gateway-proxy 의 재수화가
-- 기본값으로 되돌려 놓았다 — 운영자 설정이 5분만 살아 있었다.
--
-- ⚠️ NOT NULL DEFAULT '{80,90,100}' 은 기존 행에 지금 코드가 쓰는 값과 같은 값을 채운다.
--    NULL 을 허용하면 읽는 쪽마다 "NULL=기본값" 을 구현해야 하고, 한 곳이 빠지면 임계값이
--    빈 목록으로 읽혀 알림이 조용히 사라진다.
-- 1..100 은 UI/API 를 거치지 않는 경로(직접 SQL, 시드)도 막아야 한다. 넣힌 0 은
-- "매 첫 요청마다 알림"(old_pct=0 이고 new_pct>=0), 150 은 "절대 발동 안 함" 이 되고
-- 둘 다 조용하다.
-- 1..100 을 도메인으로 강제한다. CHECK 절에는 서브쿼리를 쓸 수 없어서
-- ``<@ ARRAY(SELECT generate_series(1,100))`` 는 문법 오류이고(실측: ON_ERROR_STOP 로 파일
-- 나머지가 버려진다), PostgreSQL 은 **도메인 제약을 배열 원소마다** 적용한다(실측: '{150}'
-- 과 '{0,80}' 거부, '{}' 와 기본값 허용).
DO $$ BEGIN
    CREATE DOMAIN budget.alert_pct AS INTEGER CHECK (VALUE BETWEEN 1 AND 100);
EXCEPTION WHEN duplicate_object THEN null; END $$;
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                   WHERE table_schema = 'budget' AND table_name = 'budget_configs'
                     AND column_name = 'alert_thresholds') THEN
        ALTER TABLE budget.budget_configs
            ADD COLUMN alert_thresholds budget.alert_pct[]
            NOT NULL DEFAULT '{80,90,100}';
    END IF;
EXCEPTION WHEN duplicate_column THEN NULL;
END $$;


-- migration 0042: context 크기축 요금제(272K long-context). GPT-5.6 은 프롬프트가 임계를
-- 넘으면 요청 전체를 long 요율로 청구한다. threshold NULL = 티어 없음(오늘 동작·Claude).
-- 배수(long=short×2)가 아니라 명시 요율 컬럼을 두는 이유는 AWS Price List 자동연동 때문이다
-- (Price List 는 달러 요율을 준다). 컬럼은 전부 NULLABLE(NULL='이 버킷 long 미설정').
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                   WHERE table_schema = 'model' AND table_name = 'model_pricings'
                     AND column_name = 'long_context_threshold_tokens') THEN
        ALTER TABLE model.model_pricings ADD COLUMN long_context_threshold_tokens INTEGER;
    END IF;
EXCEPTION WHEN duplicate_column THEN NULL;  -- 동시 init 경합 수렴
END $$;
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                   WHERE table_schema = 'model' AND table_name = 'model_pricings'
                     AND column_name = 'long_context_input_price_per_1k_tokens') THEN
        ALTER TABLE model.model_pricings ADD COLUMN long_context_input_price_per_1k_tokens NUMERIC(12,8);
    END IF;
EXCEPTION WHEN duplicate_column THEN NULL;  -- 동시 init 경합 수렴
END $$;
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                   WHERE table_schema = 'model' AND table_name = 'model_pricings'
                     AND column_name = 'long_context_output_price_per_1k_tokens') THEN
        ALTER TABLE model.model_pricings ADD COLUMN long_context_output_price_per_1k_tokens NUMERIC(12,8);
    END IF;
EXCEPTION WHEN duplicate_column THEN NULL;  -- 동시 init 경합 수렴
END $$;
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                   WHERE table_schema = 'model' AND table_name = 'model_pricings'
                     AND column_name = 'long_context_cache_creation_5m_price_per_1k_tokens') THEN
        ALTER TABLE model.model_pricings ADD COLUMN long_context_cache_creation_5m_price_per_1k_tokens NUMERIC(12,8);
    END IF;
EXCEPTION WHEN duplicate_column THEN NULL;  -- 동시 init 경합 수렴
END $$;
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                   WHERE table_schema = 'model' AND table_name = 'model_pricings'
                     AND column_name = 'long_context_cache_creation_1h_price_per_1k_tokens') THEN
        ALTER TABLE model.model_pricings ADD COLUMN long_context_cache_creation_1h_price_per_1k_tokens NUMERIC(12,8);
    END IF;
EXCEPTION WHEN duplicate_column THEN NULL;  -- 동시 init 경합 수렴
END $$;
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                   WHERE table_schema = 'model' AND table_name = 'model_pricings'
                     AND column_name = 'long_context_cache_read_price_per_1k_tokens') THEN
        ALTER TABLE model.model_pricings ADD COLUMN long_context_cache_read_price_per_1k_tokens NUMERIC(12,8);
    END IF;
EXCEPTION WHEN duplicate_column THEN NULL;  -- 동시 init 경합 수렴
END $$;

-- 요금 컬럼 정밀도 NUMERIC(10,6) -> NUMERIC(12,8) (정본 phase-2 마이그레이션 0043 미러).
-- fork(US-19)는 alembic 파일 없이 이 블록만 둔다 — migration Job 이 배포마다 init SQL 을
-- 먼저 실행하므로 기존 DB 도 여기서 넓어지고, 마이그레이션 번호가 upstream 과 엇갈리지 않는다.
--
-- 위 CREATE/ADD 는 새 DB 에만 (12,8) 을 준다. 이미 (10,6) 으로 만들어진 DB 는 이 블록이
-- 넓힌다 — Haiku 5.5 Regional 의 캐시 쓰기 단가가 0.0001375(소수 7자리)라 6자리 컬럼에선
-- Pydantic 이 422 로 거절하고 **등록 자체가 불가능**하기 때문이다.
--
-- ADD COLUMN IF NOT EXISTS 와 달리 ALTER COLUMN TYPE 에는 IF 가 없으므로 현재 scale 을
-- 조회해 필요한 컬럼만 바꾼다(멱등). 이미 (12,8) 이면 한 건도 돌지 않는다. numeric scale
-- 변경은 binary-coercible 이 아니라 테이블 재작성이지만 이 테이블은 행 수가 작다.
--
-- cost_usd(usage.usage_logs)는 여기 포함하지 않는다 — 단가가 아니라 **금액**이고
-- cost_recorder.COST_PRECISION 이 같은 6자리로 양자화한다.
DO $$
DECLARE
    col text;
BEGIN
    FOR col IN
        SELECT column_name
          FROM information_schema.columns
         WHERE table_schema = 'model'
           AND table_name = 'model_pricings'
           AND data_type = 'numeric'
           AND numeric_scale < 8
    LOOP
        EXECUTE format(
            'ALTER TABLE model.model_pricings ALTER COLUMN %I TYPE NUMERIC(12,8)', col
        );
        RAISE NOTICE 'widened model.model_pricings.% to NUMERIC(12,8)', col;
    END LOOP;
END $$;

-- 값-가드 시딩: 열린 gpt-5.6 행의 현재 short 요율에 카드 배수(in×2·out×1.5·cache×2)를 곱해
-- long 을 채운다. alias 이름/plane 무관하게 pub 의 실제 short 요율을 추적한다.
-- ⚠️ 이 시드 데이터를 쓰는 gpt-5.6 행 자체는 마이그레이션 0025/0032 에서만 생기므로, 이
--    UPDATE 는 init-only DB 에서는 매칭 0건(무해)이고 마이그레이션까지 적용된 DB 에서만 실효.
UPDATE model.model_pricings p
SET long_context_threshold_tokens = 272000,
    long_context_input_price_per_1k_tokens = p.input_price_per_1k_tokens * 2,
    long_context_output_price_per_1k_tokens = p.output_price_per_1k_tokens * 1.5,
    long_context_cache_creation_5m_price_per_1k_tokens = p.cache_creation_5m_price_per_1k_tokens * 2,
    long_context_cache_creation_1h_price_per_1k_tokens = p.cache_creation_1h_price_per_1k_tokens * 2,
    long_context_cache_read_price_per_1k_tokens = p.cache_read_price_per_1k_tokens * 2
FROM model.model_aliases a
WHERE a.alias = p.model_alias
  AND p.effective_until IS NULL
  AND p.long_context_threshold_tokens IS NULL
  AND a.provider_model_id LIKE '%openai.gpt-5.6-%';

-- migration 0043: 요청별 청구 티어 감사. 게이트웨이 resolve_context_tier 가 청구와 이 값을
-- 같은 판정으로 채운다(청구=long/기록=short 불일치 방지). 'short'|'long'|NULL(티어없는 모델).
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                   WHERE table_schema = 'usage' AND table_name = 'usage_logs'
                     AND column_name = 'context_tier') THEN
        ALTER TABLE usage.usage_logs ADD COLUMN context_tier VARCHAR(8);
    END IF;
EXCEPTION WHEN duplicate_column THEN NULL;  -- 동시 init 경합 수렴
END $$;

-- migration 0039: TEAM scope + client IS NULL 행의 기본 유저 cap D.
-- 컬럼-존재 가드 — no-op ALTER 도 ACCESS EXCLUSIVE 를 잡는다(위 usage_logs 주석).
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                   WHERE table_schema = 'budget' AND table_name = 'budget_configs'
                     AND column_name = 'default_user_cap_usd') THEN
        ALTER TABLE budget.budget_configs ADD COLUMN default_user_cap_usd NUMERIC(12,4);
        COMMENT ON COLUMN budget.budget_configs.default_user_cap_usd IS
            'TEAM scope 행의 기본 유저 cap D — 개인 예산 미설정 멤버에 적용. NULL=팀 한도만, 0=차단';
    END IF;
    -- 0039 가 max_budget_usd 의 NOT NULL 을 TEAM+client NULL 한정으로 푼다 —
    -- 기존 설치본(인라인 NOT NULL)과 init-only 를 같은 스키마로 수렴시킨다.
    IF EXISTS (SELECT 1 FROM information_schema.columns
               WHERE table_schema = 'budget' AND table_name = 'budget_configs'
                 AND column_name = 'max_budget_usd' AND is_nullable = 'NO') THEN
        ALTER TABLE budget.budget_configs ALTER COLUMN max_budget_usd DROP NOT NULL;
    END IF;
END $$;
DO $$ BEGIN
    ALTER TABLE budget.budget_configs
        ADD CONSTRAINT ck_budget_configs_max_required
        CHECK (max_budget_usd IS NOT NULL OR (scope::text = 'TEAM' AND client IS NULL));
EXCEPTION WHEN duplicate_object THEN null; END $$;

-- migration 0048: 수동 배정('manual')과 sync 유래 팀 소속을 구분하는 표지.
-- migration 0050: 서비스 계정 키 발급 지원 — 컬럼-존재 가드(위와 같은 잠금 이유).
DO $$
DECLARE
    c record;
BEGIN
    FOR c IN
        SELECT * FROM (VALUES
            ('auth', 'users',        'team_source',                 'VARCHAR(16) NOT NULL DEFAULT ''sync'''),
            ('auth', 'users',        'is_service_account',          'BOOLEAN NOT NULL DEFAULT false'),
            ('auth', 'virtual_keys', 'kind',                        'VARCHAR(32) NOT NULL DEFAULT ''exchange'''),
            ('auth', 'virtual_keys', 'issued_by',                   'UUID REFERENCES auth.users(id)'),
            ('auth', 'virtual_keys', 'issued_via_service_token',    'UUID REFERENCES auth.service_tokens(id)'),
            -- migration 0056: sha256(raw) 저장 해시 — 폐기/로테이션이 복호화 없이
            -- Redis 키를 구한다. alembic 미도달 환경에서 ORM SELECT 가 UndefinedColumn
            -- 으로 전 경로 500 이 되는 것을 이 블록이 수렴한다.
            ('auth', 'virtual_keys', 'key_hash',                    'VARCHAR(64)')
        ) AS v(sch, tbl, name, def)
    LOOP
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                           WHERE table_schema = c.sch AND table_name = c.tbl
                             AND column_name = c.name) THEN
                EXECUTE format('ALTER TABLE %I.%I ADD COLUMN %I %s',
                               c.sch, c.tbl, c.name, c.def);
                RAISE NOTICE 'backfilled %.%', c.tbl, c.name;
            END IF;
        EXCEPTION WHEN duplicate_column THEN NULL;  -- 동시 init 경합 수렴
        END;
    END LOOP;
END $$;

-- usage_logs 인라인 컬럼 백필 — CREATE TABLE IF NOT EXISTS 는 기존 설치본에서
-- 통째로 no-op 이라, 인라인에만 선언된 컬럼은 alembic 이 닿기 전/미도달 환경에서
-- 영구 결손이다(ORM 은 매 SELECT 에 전 컬럼을 넣으므로 그 테이블 경로 전체가
-- UndefinedColumn 으로 죽는다 — 위 블록 도입 사유와 동일 사고 클래스).
-- session_id 는 alembic 0054 가, 일부는 0013/0019/0020/0023/0051 이, 나머지는
-- 어느 마이그레이션도 추가하지 않는다 — 모든 경로에서 여기가 수렴점이다.
-- ⚠️ bare ADD COLUMN IF NOT EXISTS 는 **no-op 일 때도 ACCESS EXCLUSIVE** 를
--    잡는다 — usage_logs 는 핫 테이블이라 배포마다 잠금 대기→ON_ERROR_STOP
--    실패가 된다(6차 리뷰 m2, 실PG 재현). information_schema 가드로 진짜
--    결손일 때만 ALTER 한다.
DO $$
DECLARE
    c record;
BEGIN
    FOR c IN
        SELECT * FROM (VALUES
            ('cache_creation_tokens',       'INTEGER NOT NULL DEFAULT 0'),
            ('cache_read_tokens',           'INTEGER NOT NULL DEFAULT 0'),
            ('reasoning_tokens',            'INTEGER NOT NULL DEFAULT 0'),
            ('web_search_count',            'INTEGER NOT NULL DEFAULT 0'),
            ('web_search_cost_usd',         'NUMERIC(14,6)'),
            ('ttft_ms',                     'INTEGER'),
            ('is_streaming',                'BOOLEAN NOT NULL DEFAULT false'),
            ('estimated_usage',             'BOOLEAN NOT NULL DEFAULT false'),
            ('downgraded_from',             'VARCHAR(128)'),
            ('availability_fallback_from',  'VARCHAR(128)'),
            ('sso_subject',                 'VARCHAR(512)'),
            ('bedrock_request_id',          'VARCHAR(128)'),
            ('key_prefix',                  'VARCHAR(16)'),
            ('session_id',                  'VARCHAR(128)'),
            ('pricing_missing',             'BOOLEAN NOT NULL DEFAULT false')
        ) AS v(name, def)
    LOOP
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                           WHERE table_schema = 'usage' AND table_name = 'usage_logs'
                             AND column_name = c.name) THEN
                EXECUTE format('ALTER TABLE usage.usage_logs ADD COLUMN %I %s',
                               c.name, c.def);
                RAISE NOTICE 'backfilled usage.usage_logs.%', c.name;
            END IF;
        EXCEPTION WHEN duplicate_column THEN NULL;
        END;
    END LOOP;
END $$;

-- 위 백필이 컬럼을 놓은 뒤 재시도 — 중간 CREATE INDEX 의 컬럼-존재 가드가 건너뛴
-- 설치본(컬럼 부재로 스킵됨)과 어느 경로로도 같은 스키마로 수렴한다.
CREATE INDEX IF NOT EXISTS idx_usage_logs_session
    ON usage.usage_logs (session_id, requested_at) WHERE session_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_usage_logs_bedrock_req
    ON usage.usage_logs (bedrock_request_id);

-- migration 0062: 단가 누락 행 부분 인덱스(재가격 잡). ⚠️ 행이 있는 설치본에서는 만들지 않는다 —
-- 일반 CREATE INDEX 는 빌드 내내 usage_logs 쓰기를 막는다. 그 경우 alembic 0062 가
-- CREATE INDEX CONCURRENTLY 로 같은 이름을 만든다. 빈 테이블(fresh-init)은 즉시 끝난다.
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM usage.usage_logs LIMIT 1) THEN
        CREATE INDEX IF NOT EXISTS idx_usage_logs_pricing_missing
            ON usage.usage_logs (requested_at) WHERE pricing_missing;
    END IF;
END $$;

-- migration 0062: 워커가 영구 오류(class 22/23)로 기록하지 못한 비용 행의 원본 페이로드.
-- 예전에는 ACK 후 버렸다(B5). replayed_at 은 운영자가 고쳐서 다시 넣은 시각.
CREATE TABLE IF NOT EXISTS usage.cost_dead_letters (
    id           UUID         PRIMARY KEY DEFAULT gen_random_uuid(),
    request_id   VARCHAR(128),
    stream_id    VARCHAR(64),
    reason       VARCHAR(32)  NOT NULL,
    sqlstate     VARCHAR(5),
    error        TEXT,
    payload      TEXT         NOT NULL,
    created_at   TIMESTAMPTZ  NOT NULL DEFAULT now(),
    replayed_at  TIMESTAMPTZ
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_cost_dead_letters_request
    ON usage.cost_dead_letters (request_id) WHERE request_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_cost_dead_letters_open
    ON usage.cost_dead_letters (created_at) WHERE replayed_at IS NULL;
-- migration 0069: dead-letter growth 알림은 replayed 여부와 무관하게 최근 insert 를 본다.
CREATE INDEX IF NOT EXISTS idx_cost_dead_letters_created
    ON usage.cost_dead_letters (created_at DESC);

-- migration 0062: 야간 비용 대조(B8) 결과 — raw vs 롤업 vs 월 누적 vs budget_usages,
-- Redis 예산 카운터 vs DB, $0-with-tokens, 추정 행 비율. checks 는 검사별 {mismatches, …}.
CREATE TABLE IF NOT EXISTS usage.reconciliation_runs (
    id              UUID         PRIMARY KEY DEFAULT gen_random_uuid(),
    started_at      TIMESTAMPTZ  NOT NULL DEFAULT now(),
    finished_at     TIMESTAMPTZ,
    report_date     DATE         NOT NULL,
    period          VARCHAR(7)   NOT NULL,
    tz              VARCHAR(64)  NOT NULL,
    status          VARCHAR(16)  NOT NULL,
    mismatch_count  INTEGER      NOT NULL DEFAULT 0,
    checks          JSONB        NOT NULL DEFAULT '{}'::jsonb,
    error           TEXT
);
CREATE INDEX IF NOT EXISTS idx_reconciliation_runs_started
    ON usage.reconciliation_runs (started_at DESC);

-- migration 0063: 요청 시작 원장(B2). 게이트웨이 admission 의 'start' 이벤트를 워커가 적고, 완료 이벤트가
-- 오면 지운다. 완료 없이 게이트웨이 프로세스 생존 신호가 끊긴 시작은 sweeper 가 추정 행
-- (estimated_usage=true)을 한 번 쓴다(swept_at/swept_charge_usd — 늦은 실제 완료는 그 행을 교체).
-- closed_at = 행 없이 끝난 요청의 표지(순서가 뒤바뀐 start 가 다시 열지 못하게, 보존 후 정리).
CREATE TABLE IF NOT EXISTS usage.request_starts (
    request_id        VARCHAR(128)  PRIMARY KEY,
    instance_id       VARCHAR(200)  NOT NULL DEFAULT '',
    started_at        TIMESTAMPTZ   NOT NULL,
    received_at       TIMESTAMPTZ   NOT NULL DEFAULT now(),
    payload           TEXT          NOT NULL,
    closed_at         TIMESTAMPTZ,
    swept_at          TIMESTAMPTZ,
    swept_charge_usd  NUMERIC(16,6)
);
CREATE INDEX IF NOT EXISTS idx_request_starts_open
    ON usage.request_starts (started_at) WHERE closed_at IS NULL AND swept_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_request_starts_closed
    ON usage.request_starts (closed_at) WHERE closed_at IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_request_starts_swept
    ON usage.request_starts (swept_at) WHERE swept_at IS NOT NULL;

-- migration 0063: cost:stream XADD 실패 시 비용 이벤트 DB 폴백(B3). 워커가 스트림과 같은 경로로 소화하고
-- 지운다(usage_logs request_id UNIQUE + 재처리 필터 — 양쪽에 같은 이벤트가 있어도 한 행).
CREATE TABLE IF NOT EXISTS usage.cost_pending_events (
    id          BIGSERIAL     PRIMARY KEY,
    request_id  VARCHAR(128),
    kind        VARCHAR(8)    NOT NULL,
    payload     TEXT          NOT NULL,
    created_at  TIMESTAMPTZ   NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_cost_pending_events_request
    ON usage.cost_pending_events (request_id);

-- migration 0064: 통합 토큰(itg-, AICM /aicm/v1) 권한 부속 행. 토큰 자체는 auth.service_tokens 를
-- 그대로 쓴다(발급/rotate/계보 폐기 공용). 빈 테이블이면 동작 변화 없음.
CREATE TABLE IF NOT EXISTS auth.integration_tokens (
    token_id            UUID          PRIMARY KEY REFERENCES auth.service_tokens(id) ON DELETE CASCADE,
    integration         VARCHAR(32)   NOT NULL,
    scopes              TEXT[]        NOT NULL,
    allowed_cidrs       CIDR[],
    rate_limit_per_min  INTEGER,
    lineage_id          UUID          NOT NULL,
    created_at          TIMESTAMPTZ   NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_integration_tokens_lineage
    ON auth.integration_tokens (lineage_id);

-- migration 0065: /aicm/v1 mutation 의 Idempotency-Key 저장소(진행 중 = status_code NULL).
CREATE TABLE IF NOT EXISTS auth.integration_idempotency_keys (
    integration     VARCHAR(32)   NOT NULL,
    idem_key        VARCHAR(128)  NOT NULL,
    method          VARCHAR(8)    NOT NULL,
    path            VARCHAR(512)  NOT NULL,
    request_sha256  VARCHAR(64)   NOT NULL,
    status_code     INTEGER,
    response        JSONB,
    created_at      TIMESTAMPTZ   NOT NULL DEFAULT now(),
    completed_at    TIMESTAMPTZ,
    PRIMARY KEY (integration, idem_key)
);
CREATE INDEX IF NOT EXISTS idx_integration_idempotency_created
    ON auth.integration_idempotency_keys (created_at);


-- migration 0071: AICM managed-field ownership records. PK 조회 하나로 사람 관리자 쓰기의
-- 잠금 여부를 판정한다. gateway hot path 는 읽지 않는 제어plane 테이블.
CREATE TABLE IF NOT EXISTS auth.external_management (
    resource_type     VARCHAR(16)   NOT NULL,
    resource_id       UUID          NOT NULL,
    facet             VARCHAR(96)   NOT NULL,
    managed_by        VARCHAR(32)   NOT NULL,
    state             VARCHAR(16)   NOT NULL,
    value_state       VARCHAR(16)   NOT NULL,
    last_written_at   TIMESTAMPTZ   NOT NULL,
    token_id          UUID          REFERENCES auth.service_tokens(id) ON DELETE SET NULL,
    lineage_id        UUID,
    request_id        VARCHAR(128)  NOT NULL DEFAULT '',
    released_at       TIMESTAMPTZ,
    released_by       UUID          REFERENCES auth.users(id) ON DELETE SET NULL,
    release_reason    TEXT,
    created_at        TIMESTAMPTZ   NOT NULL DEFAULT now(),
    updated_at        TIMESTAMPTZ   NOT NULL DEFAULT now(),
    PRIMARY KEY (resource_type, resource_id, facet),
    CONSTRAINT ck_external_management_resource_type
        CHECK (resource_type IN ('user', 'team')),
    CONSTRAINT ck_external_management_state
        CHECK (state IN ('managed', 'released')),
    CONSTRAINT ck_external_management_value_state
        CHECK (value_state IN ('set', 'cleared'))
);
CREATE INDEX IF NOT EXISTS idx_external_management_managed_by_state
    ON auth.external_management (managed_by, state);

-- migration 0045: (dept_id,name)/(org_id,name) 유니크 — check-then-act 경합으로
-- 중복 행이 생기면 get_team_by_dept_and_name LIMIT 1 이 비결정이 된다.
-- ⚠️ 중복이 이미 있는 설치본에서 여기서 unique_violation 으로 죽으면 alembic
--    0045 의 _assert_no_duplicates 안내 메시지(해결 절차)까지 못 간다 —
--    경고로 바꿔 Job 은 살리고, 뒤의 0045 가 동일 검사로 명확한 메시지를 낸다
--    (init-only 환경은 어차피 인덱스 없이 진행 — 메시지가 없는 것보다 낫다).
DO $$
BEGIN
    CREATE UNIQUE INDEX IF NOT EXISTS uq_teams_dept_name ON auth.teams (dept_id, name);
EXCEPTION WHEN unique_violation THEN
    RAISE WARNING 'uq_teams_dept_name skipped — (dept_id,name) 중복이 있습니다. alembic 0045 의 안내를 따르세요';
END $$;
DO $$
BEGIN
    CREATE UNIQUE INDEX IF NOT EXISTS uq_departments_org_name ON auth.departments (org_id, name);
EXCEPTION WHEN unique_violation THEN
    RAISE WARNING 'uq_departments_org_name skipped — (org_id,name) 중복이 있습니다. alembic 0045 의 안내를 따르세요';
END $$;

-- migration 0053: audit_logs 시간순 조회 인덱스.
CREATE INDEX IF NOT EXISTS idx_audit_logs_ts_id ON audit.audit_logs (timestamp DESC, id DESC);

-- 가드로 건너뛴 유니크 인덱스 감지 — 위 DO 블록들은 중복 데이터가 있으면
-- WARNING 만 내고 인덱스 없이 넘어간다. 그 상태는 Job 로그 한 줄에 묻히므로,
-- init 적용 직후 누락 목록을 한 번 더 경고해 매 배포에서 보이게 한다(10차
-- 리뷰). 인덱스가 모두 있으면 아무 출력도 내지 않는다.
DO $$
DECLARE
    missing text[];
    stale   text[];
BEGIN
    -- (스키마, 인덱스) 쌍 — indexname 만 보면 다른 스키마의 동명 인덱스가
    -- 진짜 누락을 가린다(11차 리뷰).
    SELECT array_agg(s || '.' || n) INTO missing
    FROM (VALUES
        ('auth',  'idx_rotation_policies_scope'),
        ('budget','uq_budget_configs_active'),
        ('budget','idx_budget_usages_unique'),
        ('model', 'uq_rate_limit_configs_active'),
        ('budget','idx_downgrade_policies_unique_active'),
        ('usage', 'idx_roi_aggregations_unique'),
        ('usage', 'idx_productivity_events_idempotency'),
        ('auth',  'uq_teams_dept_name'),
        ('auth',  'uq_departments_org_name')
    ) AS pair(s, n)
    WHERE NOT EXISTS (
        SELECT 1 FROM pg_indexes
        WHERE schemaname = pair.s AND indexname = pair.n
    );
    IF missing IS NOT NULL THEN
        RAISE WARNING 'unique indexes missing (중복 데이터로 가드 스킵 가능): % — 중복 정리 후 재배포하면 인덱스가 생성됩니다', missing;
    END IF;
    -- 이름은 있어도 정의가 낡은 경우도 감지한다 — COALESCE 없는 구 정의가
    -- 업그레이드 경로에서 IF NOT EXISTS 에 걸려 잔존할 수 있다(11차 리뷰
    -- MAJOR). drop+recreate 는 중복 데이터로 실패하면 롤백되므로 stale 이
    -- 남을 수 있다 — 이 경우도 "생성 안 됨" 과 동일하게 remediation(중복
    -- 정리 후 재배포)이 필요하다.
    -- (스키마, 인덱스, 새 정의 식별 substring) — COALESCE 인덱스는 'COALESCE',
    -- 부분 유니크는 'WHERE', 컬럼 확장은 신규 컬럼명으로 판별한다(12차 리뷰).
    SELECT array_agg(pair.s || '.' || pair.n) INTO stale
    FROM (VALUES
        ('auth',  'idx_rotation_policies_scope',           'COALESCE'),
        ('budget','uq_budget_configs_active',              'COALESCE'),
        ('budget','idx_budget_usages_unique',              'COALESCE'),
        ('model', 'uq_rate_limit_configs_active',          'COALESCE'),
        ('budget','idx_downgrade_policies_unique_active',  'from_model_alias'),
        ('usage', 'idx_roi_aggregations_unique',           'scope_id'),
        ('usage', 'idx_productivity_events_idempotency',   'WHERE')
    ) AS pair(s, n, marker)
    JOIN pg_indexes pi
      ON pi.schemaname = pair.s AND pi.indexname = pair.n
     AND strpos(pi.indexdef, pair.marker) = 0;
    IF stale IS NOT NULL THEN
        RAISE WARNING 'stale index definitions (구 정의 잔존 — 중복 정리 후 재배포하면 새 정의로 재생성됩니다): %', stale;
    END IF;
END $$;
