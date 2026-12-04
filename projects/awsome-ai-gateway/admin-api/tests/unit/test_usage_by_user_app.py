# Copyright 2026 © Amazon.com and Affiliates: This deliverable is considered Developed Content as defined in the AWS Service Terms.
"""GET /admin/budgets/usage-by-user-app — DB 없는 단위 검증.

SQL 의미(행 집합·정렬·페이지)는 tests/regression/test_usage_by_user_app_realpg.py 가 실 PG 로 본다.
여기서는 순수 규칙(기간별 설정 선택·한도 min·직렬화)과 라우터 배선(분석 세션·롤업 전용·캐시 키·
리더 범위·페이지 파라미터)을 본다.
"""
from __future__ import annotations

import uuid
from datetime import date, datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.core.auth import CurrentUser, require_admin_or_team_leader
from app.core.db import get_analytics_session, get_db_session
from app.models.auth import UserRole
from app.routers import budgets
from app.services import usage_by_user_app as uba
from app.services import usage_rollup as ur
from tests.rollup_double import recording_session

U1 = uuid.UUID("00000000-0000-4000-a000-000000000001")
U2 = uuid.UUID("00000000-0000-4000-a000-000000000002")
TEAM = uuid.UUID("00000000-0000-4000-b000-000000000001")
TODAY = date(2026, 12, 4)


def _cfg(scope, sid, client, amount, ef, *, active=True, created=None, d=None):
    return SimpleNamespace(scope=scope, scope_id=sid, client=client,
                           max_budget_usd=None if amount is None else Decimal(amount),
                           default_user_cap_usd=None if d is None else Decimal(d),
                           effective_from=ef, is_active=active,
                           created_at=created or datetime.combine(ef, datetime.min.time(), timezone.utc))


# ── 기간별 설정 선택 ─────────────────────────────────────────────────────────


def test_future_dated_budget_is_ignored_for_earlier_period():
    rows = [_cfg("USER", U1, None, "5", date(2027, 1, 1))]
    assert uba.pick_configs(rows, period_end=date(2026, 12, 31), current=True) == {}


def test_past_period_uses_row_valid_then_not_newest():
    rows = [
        _cfg("USER", U1, "claude-code", "30", date(2026, 9, 1), active=False),
        _cfg("USER", U1, "claude-code", "20", date(2026, 11, 10)),
    ]
    oct_ = uba.pick_configs(rows, period_end=date(2026, 10, 31), current=False)
    dec = uba.pick_configs(rows, period_end=date(2026, 12, 31), current=True)
    assert oct_[("USER", U1, "claude-code")].max_budget_usd == Decimal("30")
    assert dec[("USER", U1, "claude-code")].max_budget_usd == Decimal("20")


def test_same_day_rows_tie_break_on_created_at():
    d = date(2026, 10, 1)
    rows = [
        _cfg("USER", U1, None, "10", d, active=False, created=datetime(2026, 10, 1, 1, tzinfo=timezone.utc)),
        _cfg("USER", U1, None, "12", d, created=datetime(2026, 10, 1, 2, tzinfo=timezone.utc)),
    ]
    assert uba.pick_configs(rows, period_end=date(2026, 10, 31), current=False)[
        ("USER", U1, None)].max_budget_usd == Decimal("12")


def test_deleted_key_has_no_limit_in_current_period_but_kept_for_past():
    rows = [_cfg("USER", U1, None, "10", date(2026, 9, 1), active=False)]
    assert uba.pick_configs(rows, period_end=date(2026, 12, 31), current=True) == {}
    assert ("USER", U1, None) in uba.pick_configs(rows, period_end=date(2026, 9, 30), current=False)


# ── 한도 min() ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize("kw,expected", [
    ({}, None),
    ({"app_cap": Decimal("30"), "team_total": Decimal("100")}, Decimal("30")),
    ({"group_cap": Decimal("3"), "app_cap": Decimal("30")}, Decimal("3")),
    ({"team_default_cap": Decimal("7"), "team_total": Decimal("100")}, Decimal("7")),
    # 개인 총액 A_u 가 있으면 D 는 쓰지 않는다
    ({"user_total": Decimal("50"), "team_default_cap": Decimal("7")}, Decimal("50")),
    # D=0 은 차단 — 0 으로 보인다
    ({"team_default_cap": Decimal("0")}, Decimal("0")),
    # 'unlimited' 팀 sentinel 은 한도가 아니다
    ({"team_total": Decimal("99999999.9999")}, None),
])
def test_effective_limit_min(kw, expected):
    assert uba.effective_limit(client="claude-code", unlimited_sentinel=Decimal("99999999.9999"),
                               **{"app_cap": None, "group_cap": None, "user_total": None,
                                  "team_default_cap": None, "team_total": None, **kw}) == expected


def test_group_cap_only_applies_to_aicm_apps():
    assert uba.effective_limit(client="codex", app_cap=None, group_cap=Decimal("1"), user_total=None,
                               team_default_cap=None, team_total=None) is None


def test_decimal_formatting():
    assert uba.fmt_used(None) == "0"
    assert uba.fmt_used(Decimal("0.000000")) == "0"
    assert uba.fmt_used(Decimal("1.25")) == "1.250000"
    assert uba.fmt_limit(None) is None
    assert uba.fmt_limit(Decimal("7")) == "7.0000"


async def test_resolve_limits_empty_page_does_no_queries():
    """v1 의 grp_cap 미초기화(UnboundLocalError) 회귀 — 빈 페이지는 질의 없이 {}."""
    session, seen = recording_session()
    assert await uba.resolve_limits(session, [], period_end=date(2026, 10, 31), current=False) == {}
    assert seen == []


async def test_resolve_limits_group_cap_created_after_period_is_ignored():
    def responder(sql, params):
        r = MagicMock()
        if "budget.budget_configs" in sql:
            r.all.return_value = []
        elif "user_app_group_budgets" in sql:
            r.all.return_value = [SimpleNamespace(user_id=U1, app_group="cowork", max_budget_usd=Decimal("3"),
                                                  created_at=datetime(2026, 11, 5, tzinfo=timezone.utc))]
        if "budget.budget_configs" in sql:
            r.all.return_value = [_cfg("TEAM", TEAM, None, "99999999.9999", date(2026, 1, 1))]
        return r

    session, _ = recording_session(responder)
    out = await uba.resolve_limits(session, [(U1, TEAM, "cowork")], period_end=date(2026, 10, 31), current=False)
    assert out == {(U1, "cowork"): None}
    out = await uba.resolve_limits(session, [(U1, TEAM, "cowork")], period_end=date(2026, 11, 30), current=True)
    assert out == {(U1, "cowork"): Decimal("3")}


@pytest.mark.parametrize("team_id,configs", [
    (None, []),                                                        # no_team_assigned
    (TEAM, []),                                                        # 팀 예산 행 없음
    (TEAM, [_cfg("TEAM", TEAM, None, None, date(2026, 1, 1), d="7")]),  # D 만 있고 T 없음
])
async def test_gateway_blocked_users_get_zero_limit(team_id, configs):
    """게이트웨이 fail-closed(no_team_assigned / team_budget_unset)와 같게 한도 0."""
    def responder(sql, params):
        r = MagicMock()
        r.all.return_value = list(configs) if "budget.budget_configs" in sql else []
        return r

    session, _ = recording_session(responder)
    out = await uba.resolve_limits(session, [(U1, team_id, "claude-code")],
                                   period_end=date(2026, 12, 31), current=True)
    assert out == {(U1, "claude-code"): Decimal("0")}


# ── 부하 안전: 롤업 전용 SQL ─────────────────────────────────────────────────


def test_usage_only_rows_require_positive_amount():
    """결정 (2): 사용량에서 오는 행(비허용 앱·비활성 사용자)은 금액 > 0 일 때만."""
    scope = ur.RollupScope(start=date(2026, 12, 1), end=date(2026, 12, 31), billable_only=True,
                           rollup_only=True)
    sql = uba.page_sql(scope)
    assert "SELECT user_id, client FROM u WHERE used > 0" in sql
    assert "SELECT user_id, client FROM cand\n" in sql  # 허용 앱 행은 사용량과 무관


def test_used_includes_web_search_cost():
    scope = ur.RollupScope(start=date(2026, 12, 1), end=date(2026, 12, 31), billable_only=True,
                           rollup_only=True)
    assert "COALESCE(sum(x.c), 0) + COALESCE(sum(x.wc), 0) AS used" in uba.page_sql(scope)


def test_rollup_only_sql_never_reads_usage_logs():
    scope = ur.RollupScope(start=date(2026, 12, 1), end=date(2026, 12, 31), billable_only=True,
                           rollup_only=True, teams=(TEAM,))
    sql = uba.page_sql(scope)
    assert "usage_logs" not in sql
    meta_sql = ur._META_SQL_TMPL.format(ctes=ur._class_ctes(False, True).lstrip())
    assert "usage_logs" not in meta_sql
    # 리더 범위: 사용량 분기와 사용자 후보 양쪽에 팀 조건
    assert "a.team_id = ANY(CAST(:r_teams AS uuid[]))" in sql
    assert "us.team_id = ANY(CAST(:r_teams AS uuid[]))" in sql
    assert "ORDER BY user_id, client" in sql


def test_default_scope_still_hybrid_and_cache_part_unchanged():
    scope = ur.RollupScope(start=date(2026, 12, 1), end=date(2026, 12, 31))
    assert "usage.usage_logs" in ur.sql(scope, "SELECT 1 FROM x")
    assert "|ro=" not in scope.cache_part()


async def test_fetch_page_refuses_hybrid_scope():
    session, _ = recording_session()
    with pytest.raises(ValueError):
        await uba.fetch_page(session, ur.RollupScope(start=date(2026, 12, 1), end=date(2026, 12, 31)),
                             limit=10, offset=0)


# ── 라우터 ──────────────────────────────────────────────────────────────────


def _page_rows(total, rows):
    out = [SimpleNamespace(total=total, **r) for r in rows]
    if not out:
        out = [SimpleNamespace(total=total, user_id=None, email=None, is_active=None, team_id=None,
                               client=None, used_usd=None)]
    return out


def _responder(page, configs=(), groups=()):
    def responder(sql, params):
        r = MagicMock()
        if "tot AS" in sql:
            r.all.return_value = page
        elif "budget.budget_configs" in sql:
            r.all.return_value = list(configs)
        elif "user_app_group_budgets" in sql:
            r.all.return_value = list(groups)
        elif "AS delayed" in sql:
            r.one.return_value = SimpleNamespace(as_of=datetime(2026, 12, 4, 1, tzinfo=timezone.utc),
                                                 delayed=[], live_buckets=0)
        else:
            return None
        return r
    return responder


def _app(session, actor, monkeypatch):
    monkeypatch.setattr(ur, "reporting_today", lambda tz=None: TODAY)
    app = FastAPI()
    from app.main import register_exception_handlers

    register_exception_handlers(app)
    app.include_router(budgets.router)
    app.state.redis = None

    async def _s():
        yield session

    async def _no_primary():
        raise AssertionError("usage-by-user-app must not use the primary DB session")
        yield  # pragma: no cover

    app.dependency_overrides[get_analytics_session] = _s
    app.dependency_overrides[get_db_session] = _no_primary
    app.dependency_overrides[require_admin_or_team_leader] = lambda: actor
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://t")


ADMIN = CurrentUser(user_id=uuid.uuid4(), email="a@t", role=UserRole.ADMIN, team_id=None)


async def test_zero_usage_user_row_and_inactive_user_with_usage(monkeypatch):
    page = _page_rows(3, [
        dict(user_id=U1, email="u1@example.test", is_active=True, team_id=TEAM, client="claude-code", used_usd=None),
        dict(user_id=U1, email="u1@example.test", is_active=True, team_id=TEAM, client="cowork", used_usd=None),
        dict(user_id=U2, email=None, is_active=False, team_id=None, client="codex", used_usd=Decimal("0.5")),
    ])
    configs = [_cfg("TEAM", TEAM, None, "100", date(2026, 1, 1), d="7")]
    session, seen = recording_session(_responder(page, configs))
    async with _app(session, ADMIN, monkeypatch) as c:
        r = await c.get("/admin/budgets/usage-by-user-app", params={"period": "2026-12"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["total"] == 3 and body["limit"] == 1000 and body["offset"] == 0
    assert body["items"][0] == {"user_id": str(U1), "email": "u1@example.test", "is_active": True,
                                "client": "claude-code", "used_usd": "0", "limit_usd": "7.0000"}
    # 팀 없는 사용자 — 게이트웨이가 no_team_assigned 로 막으므로 한도 0
    assert body["items"][2] == {"user_id": str(U2), "email": None, "is_active": False,
                                "client": "codex", "used_usd": "0.500000", "limit_usd": "0.0000"}
    assert body["period"] == "2026-12" and body["generated_at"]
    page_sql, page_params = next((s, p) for s, p in seen if "tot AS" in s)
    assert "usage_logs" not in page_sql
    assert page_params["p_limit"] == 1000 and page_params["p_offset"] == 0
    assert page_params["ua_clients"] == ["claude-code", "cowork"]


async def test_empty_org_returns_empty_items(monkeypatch):
    session, _ = recording_session(_responder(_page_rows(0, [])))
    async with _app(session, ADMIN, monkeypatch) as c:
        r = await c.get("/admin/budgets/usage-by-user-app", params={"period": "2026-12"})
    assert r.status_code == 200, r.text
    assert r.json()["items"] == [] and r.json()["total"] == 0


async def test_offset_past_end_keeps_total(monkeypatch):
    session, seen = recording_session(_responder(_page_rows(5, [])))
    async with _app(session, ADMIN, monkeypatch) as c:
        r = await c.get("/admin/budgets/usage-by-user-app",
                        params={"period": "2026-12", "limit": 2, "offset": 10})
    body = r.json()
    assert body["items"] == [] and body["total"] == 5 and body["limit"] == 2 and body["offset"] == 10
    params = next(p for s, p in seen if "tot AS" in s)
    assert params["p_limit"] == 2 and params["p_offset"] == 10


@pytest.mark.parametrize("params", [
    {"period": "2026-12", "limit": 0},
    {"period": "2026-12", "limit": 5001},
    {"period": "2026-12", "offset": -1},
])
async def test_pagination_bounds_validated(monkeypatch, params):
    session, _ = recording_session(_responder(_page_rows(0, [])))
    async with _app(session, ADMIN, monkeypatch) as c:
        r = await c.get("/admin/budgets/usage-by-user-app", params=params)
    assert r.status_code == 422


async def test_bad_period_is_400(monkeypatch):
    session, _ = recording_session()
    async with _app(session, ADMIN, monkeypatch) as c:
        r = await c.get("/admin/budgets/usage-by-user-app", params={"period": "2026-13"})
    assert r.status_code == 400


async def test_team_leader_scoped_to_led_teams(monkeypatch):
    other = uuid.uuid4()

    async def _allowed(actor, session):
        return {TEAM, other}

    monkeypatch.setattr("app.services.analytics_service._leader_allowed_team_ids", _allowed)
    leader = CurrentUser(user_id=uuid.uuid4(), email="l@t", role=UserRole.TEAM_LEADER, team_id=TEAM)
    session, seen = recording_session(_responder(_page_rows(0, [])))
    async with _app(session, leader, monkeypatch) as c:
        r = await c.get("/admin/budgets/usage-by-user-app", params={"period": "2026-12"})
    assert r.status_code == 200, r.text
    sql, params = next((s, p) for s, p in seen if "tot AS" in s)
    assert sorted(params["r_teams"]) == sorted([str(TEAM), str(other)])
    assert "us.team_id = ANY(CAST(:r_teams AS uuid[]))" in sql


async def test_team_leader_without_team_is_403(monkeypatch):
    async def _allowed(actor, session):
        return set()

    monkeypatch.setattr("app.services.analytics_service._leader_allowed_team_ids", _allowed)
    leader = CurrentUser(user_id=uuid.uuid4(), email="l@t", role=UserRole.TEAM_LEADER, team_id=None)
    session, seen = recording_session()
    async with _app(session, leader, monkeypatch) as c:
        r = await c.get("/admin/budgets/usage-by-user-app", params={"period": "2026-12"})
    assert r.status_code == 403
    assert not any("tot AS" in s for s, _ in seen)


async def test_read_cache_key_covers_period_page_and_scope(monkeypatch):
    from app.core import read_cache

    keys: list[tuple[str, int]] = []

    async def fake_cached(redis, key, compute, *, ttl, **kw):
        keys.append((key, ttl))
        return await compute()

    monkeypatch.setattr(read_cache, "cached", fake_cached)

    async def _allowed(actor, session):
        return {TEAM}

    monkeypatch.setattr("app.services.analytics_service._leader_allowed_team_ids", _allowed)
    leader = CurrentUser(user_id=uuid.uuid4(), email="l@t", role=UserRole.TEAM_LEADER, team_id=TEAM)
    session, _ = recording_session(_responder(_page_rows(0, [])))
    async with _app(session, ADMIN, monkeypatch) as c:
        await c.get("/admin/budgets/usage-by-user-app", params={"period": "2026-12", "limit": 5, "offset": 10})
        await c.get("/admin/budgets/usage-by-user-app", params={"period": "2026-10"})
    async with _app(session, leader, monkeypatch) as c:
        await c.get("/admin/budgets/usage-by-user-app", params={"period": "2026-12", "limit": 5, "offset": 10})
    (k1, ttl1), (k2, ttl2), (k3, _) = keys
    assert "2026-12" in k1 and ":5:10:" in k1 and "t=*" in k1 and "ro=1" in k1
    assert "2026-10" in k2
    assert str(TEAM) in k3 and k3 != k1
    assert ttl1 < ttl2  # 진행 중인 달은 짧은 TTL, 지난 달은 긴 TTL


async def test_usage_by_app_response_shape_unchanged(monkeypatch):
    """기존 GET /usage-by-app 은 그대로(admin UI 사용) — 응답 키 고정."""
    from app.schemas.budgets import UsageByAppItem, UsageByAppResponse

    assert set(UsageByAppResponse.model_fields) == {"period", "apps"}
    assert set(UsageByAppItem.model_fields) == {"client", "used_usd", "call_count", "ws_queries",
                                                "ws_cost_usd", "ws_untracked"}
