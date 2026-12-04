# Copyright 2026 © Amazon.com and Affiliates: This deliverable is considered Developed Content as defined in the AWS Service Terms.
"""GET /admin/budgets/usage-by-user-app — 실 PostgreSQL 에서 SQL 의미를 검증한다.

PROOF_DSN(postgresql+asyncpg://…/<db>)이 있을 때만 돈다. 자기 소유 DB(<dbname>_ubaproof)를 만들고
db/init 01·02 를 적용한 뒤 실제 라우터 → 실제 SQL 로 확인한다:
  · 사용량 없는 활성 사용자도 허용 앱마다 행이 있다("0"), 앱 정책(user > team > org) 반영
  · 비활성/비허용 앱이라도 사용량이 있으면 행이 있다
  · raw usage_logs 에만 있는 사용량은 읽지 않는다(롤업 전용)
  · 기간에 맞는 예산 행, 한도 min(), 페이지/총수, 팀 리더 범위, 빈 조직
"""
from __future__ import annotations

import os
import uuid
from datetime import date, datetime, timezone
from pathlib import Path

import pytest

PROOF_DSN = os.environ.get("PROOF_DSN")
_OWNED_SUFFIX = "_ubaproof"
_INIT_DIR = Path(__file__).resolve().parents[3] / "db" / "init"

pytestmark = pytest.mark.skipif(not PROOF_DSN, reason="PROOF_DSN 미설정 — 실 PostgreSQL 필요")

ORG = uuid.UUID("10000000-0000-4000-a000-000000000001")
DEPT = uuid.UUID("10000000-0000-4000-a000-000000000002")
TEAM_A = uuid.UUID("20000000-0000-4000-a000-00000000000a")
TEAM_B = uuid.UUID("20000000-0000-4000-a000-00000000000b")
ADMIN = uuid.UUID("30000000-0000-4000-a000-000000000000")
U1 = uuid.UUID("30000000-0000-4000-a000-000000000001")  # team A, 정책 없음 → 두 앱, 사용량 없음
U2 = uuid.UUID("30000000-0000-4000-a000-000000000002")  # team A, user 정책 claude-code 만 + cowork 사용량
U3 = uuid.UUID("30000000-0000-4000-a000-000000000003")  # team B, 비활성 + 사용량
U4 = uuid.UUID("30000000-0000-4000-a000-000000000004")  # team B, team 정책 cowork 만
SVC = uuid.UUID("30000000-0000-4000-a000-000000000005")  # 서비스 계정 — 기본 행 없음
PERIOD = "2026-10"


def _dsn_parts():
    prefix, _, name = PROOF_DSN.rpartition("/")
    return prefix, name.split("?")[0] + _OWNED_SUFFIX


async def _admin_exec(sql: str) -> None:
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine

    prefix, _ = _dsn_parts()
    eng = create_async_engine(f"{prefix}/postgres", isolation_level="AUTOCOMMIT")
    try:
        async with eng.connect() as c:
            await c.execute(text(sql))
    finally:
        await eng.dispose()


_SEED = f"""
INSERT INTO auth.organizations (id, name) VALUES ('{ORG}', 'org');
INSERT INTO auth.departments (id, org_id, name) VALUES ('{DEPT}', '{ORG}', 'dept');
INSERT INTO auth.teams (id, dept_id, name) VALUES ('{TEAM_A}', '{DEPT}', 'A'), ('{TEAM_B}', '{DEPT}', 'B');
INSERT INTO auth.users (id, email, display_name, sso_subject, team_id, is_active, is_service_account) VALUES
  ('{ADMIN}', 'admin@example.test', 'admin', 'sub-admin', NULL, true, false),
  ('{U1}', 'u1@example.test', 'u1', 'sub-u1', '{TEAM_A}', true, false),
  ('{U2}', 'u2@example.test', 'u2', 'sub-u2', '{TEAM_A}', true, false),
  ('{U3}', 'u3@example.test', 'u3', 'sub-u3', '{TEAM_B}', false, false),
  ('{U4}', 'u4@example.test', 'u4', 'sub-u4', '{TEAM_B}', true, false),
  ('{SVC}', 'svc@example.test', 'svc', 'sub-svc', '{TEAM_A}', true, true);
-- ADMIN 은 팀이 없다 → 정책 없음 → 두 앱 행(활성 사용자)
INSERT INTO auth.user_allowed_clients (user_id, client, created_by) VALUES ('{U2}', 'claude-code', '{ADMIN}');
INSERT INTO auth.team_allowed_clients (team_id, client, created_by) VALUES ('{TEAM_B}', 'cowork', '{ADMIN}');
-- 롤업: 10/05 는 신뢰 가능한 일 롤업, 10/06 은 레지스트리 없음(raw 에만 있음 — 읽으면 안 된다)
INSERT INTO usage.daily_aggregate_days (date, grain_version, dirty, tz, aggregated_at)
  VALUES ('2026-10-05', 3, false, 'Asia/Seoul', '2026-10-06T00:00:00Z');
INSERT INTO usage.daily_aggregates (date, user_id, team_id, dept_id, model_alias, client, status,
                                    total_cost_usd, request_count, call_count,
                                    web_search_count, web_search_cost_usd)
VALUES ('2026-10-05', '{U2}', '{TEAM_A}', '{DEPT}', 'm', 'cowork', 'SUCCESS', 1.000000, 3, 3, 2, 0.250000),
       ('2026-10-05', '{U2}', '{TEAM_A}', '{DEPT}', 'm', 'claude-code', 'SUCCESS', 2.000000, 1, 1, 0, NULL),
       ('2026-10-05', '{U3}', '{TEAM_B}', '{DEPT}', 'm', 'codex', 'SUCCESS', 0.500000, 1, 1, 0, NULL),
       -- $0 사용량: 비허용 앱(U4 는 cowork 만 허용) — 행이 생기면 안 된다
       ('2026-10-05', '{U4}', '{TEAM_B}', '{DEPT}', 'm', 'codex', 'SUCCESS', 0.000000, 1, 1, 0, NULL),
       -- $0 사용량: 허용 앱 — 기본 행으로 이미 있고 "0" 이어야 한다
       ('2026-10-05', '{U1}', '{TEAM_A}', '{DEPT}', 'm', 'cowork', 'SUCCESS', 0.000000, 1, 1, 0, NULL);
"""


def _budget_sql(rows):
    vals = ",".join(
        f"('{s}', '{sid}', {('NULL' if c is None else repr(c))}, {m}, {d}, '{ADMIN}', '{ef}', {a}, '{ca}')"
        for s, sid, c, m, d, ef, a, ca in rows)
    return ("INSERT INTO budget.budget_configs (scope, scope_id, client, max_budget_usd, "
            "default_user_cap_usd, allocated_by, effective_from, is_active, created_at) VALUES " + vals)


_BUDGETS = _budget_sql([
    # U2 claude-code per-app: 10월 당시 30, 11월에 20 으로 교체(현재 활성)
    ("USER", U2, "claude-code", "30", "NULL", "2026-09-01", "false", "2026-09-01T00:00:00Z"),
    ("USER", U2, "claude-code", "20", "NULL", "2026-11-10", "true", "2026-11-10T00:00:00Z"),
    # U1 개인 총액 — 미래(2026-11)부터라 10월에는 적용되지 않는다 → 팀 기본 cap D
    ("USER", U1, None, "5", "NULL", "2026-11-02", "true", "2026-11-02T00:00:00Z"),
    # 팀 A: T=100, D=7  / 팀 B: unlimited sentinel
    ("TEAM", TEAM_A, None, "100", "7", "2026-01-01", "true", "2026-01-01T00:00:00Z"),
    ("TEAM", TEAM_B, None, "99999999.9999", "NULL", "2026-01-01", "true", "2026-01-01T00:00:00Z"),
]) + f""";
INSERT INTO budget.user_app_group_budgets (user_id, app_group, max_budget_usd, allocated_by, created_at)
VALUES ('{U2}', 'cowork', 3, '{ADMIN}', '2026-09-15T00:00:00Z');
INSERT INTO usage.usage_logs (request_id, user_id, team_id, dept_id, model_alias, provider, client,
                              status, requested_at, completed_at, input_tokens, output_tokens,
                              cost_usd, latency_ms)
VALUES ('raw-1', '{U1}', '{TEAM_A}', '{DEPT}', 'm', 'bedrock', 'claude-code', 'SUCCESS',
        '2026-10-06T03:00:00Z', '2026-10-06T03:00:01Z', 10, 10, 9.000000, 100);
"""


@pytest.fixture
async def proof_engine():
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine

    prefix, owned = _dsn_parts()
    await _admin_exec(f'DROP DATABASE IF EXISTS "{owned}"')
    await _admin_exec(f'CREATE DATABASE "{owned}"')
    eng = create_async_engine(f"{prefix}/{owned}")
    try:
        async with eng.begin() as c:
            raw = await c.get_raw_connection()
            for name in ("01_create_schemas.sql", "02_create_tables.sql"):
                await raw.driver_connection.execute((_INIT_DIR / name).read_text())
        yield eng
    finally:
        await eng.dispose()
        await _admin_exec(f'DROP DATABASE IF EXISTS "{owned}"')
    _ = text


async def _seed(eng, *, budgets=True):
    async with eng.begin() as c:
        raw = await c.get_raw_connection()
        await raw.driver_connection.execute(_SEED)
        if budgets:
            await raw.driver_connection.execute(_BUDGETS)


def _client(eng, actor, monkeypatch, leader_teams=None):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from app.core.auth import require_admin_or_team_leader
    from app.core.db import get_analytics_session
    from app.main import register_exception_handlers
    from app.routers import budgets
    from app.services import usage_rollup as ur

    monkeypatch.setattr(ur, "reporting_today", lambda tz=None: date(2026, 12, 4))
    if leader_teams is not None:
        async def _allowed(actor, session):
            return set(leader_teams)
        monkeypatch.setattr("app.services.analytics_service._leader_allowed_team_ids", _allowed)

    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(budgets.router)
    app.state.redis = None
    maker = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)

    async def _session():
        async with maker() as s:
            yield s
            await s.rollback()

    app.dependency_overrides[get_analytics_session] = _session
    app.dependency_overrides[require_admin_or_team_leader] = lambda: actor
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://t")


def _admin_actor():
    from app.core.auth import CurrentUser
    from app.models.auth import UserRole

    return CurrentUser(user_id=ADMIN, email="a@t", role=UserRole.ADMIN, team_id=None)


def _key(body):
    return {(i["user_id"], i["client"]): i for i in body["items"]}


async def test_rows_limits_and_rollup_only(proof_engine, monkeypatch):
    await _seed(proof_engine)
    async with _client(proof_engine, _admin_actor(), monkeypatch) as c:
        r = await c.get("/admin/budgets/usage-by-user-app", params={"period": PERIOD})
    assert r.status_code == 200, r.text
    body = r.json()
    rows = _key(body)
    expected_keys = {
        (str(ADMIN), "claude-code"), (str(ADMIN), "cowork"),
        (str(U1), "claude-code"), (str(U1), "cowork"),
        (str(U2), "claude-code"), (str(U2), "cowork"),  # cowork: 비허용이지만 사용량 있음
        (str(U3), "codex"),                               # 비활성 + 사용량
        (str(U4), "cowork"),                              # 팀 정책 cowork 만
    }
    assert set(rows) == expected_keys
    assert body["total"] == len(expected_keys)
    # 정렬 (user_id, client)
    assert [(i["user_id"], i["client"]) for i in body["items"]] == sorted(expected_keys)
    # 사용량 없음 → "0"; raw 에만 있는 U1 의 9 USD 는 읽지 않는다
    assert rows[(str(U1), "claude-code")]["used_usd"] == "0"
    # 결정 (2): 비허용 앱은 금액 > 0 일 때만 행 — U4 codex($0)는 없고, U1 cowork($0, 허용)는 "0"
    assert (str(U4), "codex") not in rows
    assert rows[(str(U1), "cowork")]["used_usd"] == "0"
    # 모델 1.00 + 웹 검색 0.25 (게이트웨이 청구 총액과 같은 정의)
    assert rows[(str(U2), "cowork")]["used_usd"] == "1.250000"
    assert rows[(str(U3), "codex")]["is_active"] is False
    # 한도: U1 → 개인 총액은 미래 행이라 D=7, T=100 → 7
    assert rows[(str(U1), "claude-code")]["limit_usd"] == "7.0000"
    # U2 claude-code → 10월 당시 per-app 30, D 7, T 100 → 7
    assert rows[(str(U2), "claude-code")]["limit_usd"] == "7.0000"
    # U2 cowork → app-group 3 → 3
    assert rows[(str(U2), "cowork")]["limit_usd"] == "3.0000"
    # U4 → 팀 B unlimited, 개인 없음 → null
    assert rows[(str(U4), "cowork")]["limit_usd"] is None
    # 팀 없음 → 게이트웨이 no_team_assigned 차단 → 0
    assert rows[(str(ADMIN), "cowork")]["limit_usd"] == "0.0000"
    # 10/06 은 롤업이 없어 지연으로 표시된다
    assert "2026-10-06" in body["delayed_days"]


async def test_past_period_uses_config_valid_then(proof_engine, monkeypatch):
    await _seed(proof_engine)
    # 팀 A 의 D 를 없애 per-app 이 보이게 한다(같은 날짜의 더 늦은 행 — created_at 순)
    async with proof_engine.begin() as c:
        raw = await c.get_raw_connection()
        await raw.driver_connection.execute(
            f"UPDATE budget.budget_configs SET is_active = false WHERE scope_id = '{TEAM_A}'")
        await raw.driver_connection.execute(_budget_sql([
            ("TEAM", TEAM_A, None, "100", "NULL", "2026-01-01", "true", "2026-01-02T00:00:00Z"),
        ]))
    async with _client(proof_engine, _admin_actor(), monkeypatch) as c:
        oct_ = (await c.get("/admin/budgets/usage-by-user-app", params={"period": "2026-10"})).json()
        dec = (await c.get("/admin/budgets/usage-by-user-app", params={"period": "2026-12"})).json()
    assert _key(oct_)[(str(U2), "claude-code")]["limit_usd"] == "30.0000"
    assert _key(dec)[(str(U2), "claude-code")]["limit_usd"] == "20.0000"
    # U1 개인 총액 5 는 11/02 부터 — 12월엔 적용
    assert _key(dec)[(str(U1), "claude-code")]["limit_usd"] == "5.0000"
    assert _key(oct_)[(str(U1), "claude-code")]["limit_usd"] == "100.0000"


async def test_pagination_boundaries(proof_engine, monkeypatch):
    await _seed(proof_engine)
    async with _client(proof_engine, _admin_actor(), monkeypatch) as c:
        full = (await c.get("/admin/budgets/usage-by-user-app", params={"period": PERIOD})).json()
        pages = []
        for off in range(0, full["total"] + 3, 3):
            pages.append((await c.get("/admin/budgets/usage-by-user-app",
                                      params={"period": PERIOD, "limit": 3, "offset": off})).json())
        past = (await c.get("/admin/budgets/usage-by-user-app",
                            params={"period": PERIOD, "limit": 3, "offset": 1000})).json()
        bad = await c.get("/admin/budgets/usage-by-user-app", params={"period": PERIOD, "limit": 0})
        big = await c.get("/admin/budgets/usage-by-user-app", params={"period": PERIOD, "limit": 5001})
    flat = [i for p in pages for i in p["items"]]
    assert flat == full["items"]
    assert all(p["total"] == full["total"] for p in pages)
    assert past["items"] == [] and past["total"] == full["total"]
    assert bad.status_code == 422 and big.status_code == 422


async def test_team_leader_sees_only_own_teams(proof_engine, monkeypatch):
    from app.core.auth import CurrentUser
    from app.models.auth import UserRole

    await _seed(proof_engine)
    leader = CurrentUser(user_id=U1, email="l@t", role=UserRole.TEAM_LEADER, team_id=TEAM_A)
    async with _client(proof_engine, leader, monkeypatch, leader_teams=[TEAM_A]) as c:
        body = (await c.get("/admin/budgets/usage-by-user-app", params={"period": PERIOD})).json()
    assert {i["user_id"] for i in body["items"]} == {str(U1), str(U2)}


async def test_empty_org(proof_engine, monkeypatch):
    async with _client(proof_engine, _admin_actor(), monkeypatch) as c:
        r = await c.get("/admin/budgets/usage-by-user-app", params={"period": PERIOD})
    assert r.status_code == 200, r.text
    assert r.json()["items"] == [] and r.json()["total"] == 0


async def test_generated_sql_never_touches_usage_logs():
    from app.services import usage_by_user_app as uba
    from app.services import usage_rollup as ur

    scope = ur.RollupScope(start=date(2026, 10, 1), end=date(2026, 10, 31),
                           billable_only=True, rollup_only=True)
    assert "usage_logs" not in uba.page_sql(scope)
    _ = datetime, timezone
