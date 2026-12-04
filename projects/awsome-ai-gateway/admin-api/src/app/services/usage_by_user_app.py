# Copyright 2026 © Amazon.com and Affiliates: This deliverable is considered Developed Content as defined in the AWS Service Terms.
"""사용자×앱 사용량/한도 — GET /admin/budgets/usage-by-user-app (AICM 요청, 2026-12).

## 행 집합 (사용량이 아니라 사용자에서 출발)
  1. 활성(비 서비스 계정) 사용자 × AICM 앱 그룹 앱(claude-code, cowork) 중 앱 정책이 허용하는 앱
     — 허용 판정은 effective_policy_service 와 같은 user > team > org > 제한없음 순서.
  2. ∪ 그 기간 사용량 금액이 0 보다 큰 (user, client) — 비활성·현재 비허용·다른 앱(codex 등)이어도.
     비허용 앱의 0 원 행은 만들지 않는다(결정 2026-12-04).
  1 의 행에 사용량이 없으면 used_usd = "0".
  롤업만 읽으므로 아직 집계되지 않은 최근 시간(진행 중인 시간 등)은 빠지고, 롤업이 없는 지난
  날짜는 delayed_days 로 알린다.

## 부하 안전 (게이트웨이 프록시 보호)
사용량은 usage_rollup 의 rollup_only 스코프로만 읽는다 — raw usage.usage_logs 를 읽지 않는다.
호출자는 분석 세션(별도 풀 + statement_timeout)과 read_cache 로 감싼다(routers/budgets.py).
행 집합·페이지·총수는 한 SQL 문(같은 스냅샷)에서 나오고, 한도는 그 페이지의 사용자만 따로 읽는다.

## 한도 (limit_usd) — enforcement 와 같은 계층의 min()
  · per-app cap      budget_configs(USER, user, client)
  · app-group cap    user_app_group_budgets(user, group) — 그룹과 앱이 1:1 (claude-code, cowork)
  · 개인 총액 cap     budget_configs(USER, user, NULL) = A_u, 없으면 팀 기본 cap D
  · 팀 총액 T         budget_configs(TEAM, 사용자의 현재 팀, NULL) — 'unlimited' sentinel 은 제외
  팀이 없거나(no_team_assigned) 팀 총액 T 가 없으면(team_budget_unset) 게이트웨이가 모든 요청을
  거부하므로 "0" 이다. 그 밖에 어느 계층도 없으면 null. 게이트웨이는 각 계층을 독립 평가하므로 그 앱에서 쓸 수 있는 상한은
  이들의 최솟값이다(조직 단위 예산 계층은 없다).

## 기간에 맞는 설정 (budget_configs 이력)
쓰기는 기존 행을 is_active=false 로 내리고 effective_from=오늘 인 새 행을 넣는다(effective_to 열은
없다). 그래서 키(scope, scope_id, client)마다 effective_from <= 기간 말일 인 행 중 가장 늦은 행
(effective_from, created_at 순)을 그 기간의 설정으로 본다. 미래 날짜 행은 무시된다.
삭제(활성 행 없이 비활성 행만 남음)는 시각이 기록되지 않는다 — 진행 중/미래 기간에서는 활성 행이
없는 키를 '설정 없음' 으로 보고(enforcement 와 같다), 지난 기간에서는 마지막 행을 그대로 쓴다
(최선 추정). app-group cap 은 이력이 없어 현재 값을 생성일(created_at) <= 기간 말일 일 때만 적용하고,
팀 계층은 사용자의 *현재* 팀으로 본다 — 지난 기간의 limit_usd 는 근사치다(결정 2026-12-04).
"""
from __future__ import annotations

import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services import usage_rollup as ur

#: AICM 앱 그룹 = 같은 이름의 앱(budget_service.APP_GROUP_TO_CLIENT 와 같다).
AICM_APP_CLIENTS: tuple[str, ...] = ("claude-code", "cowork")

PAGE_LIMIT_DEFAULT = 1000
PAGE_LIMIT_MAX = 5000

_USD4 = Decimal("0.0001")
_USD6 = Decimal("0.000001")
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def _page_select(scope: ur.RollupScope) -> str:
    team_f = " AND us.team_id = ANY(CAST(:r_teams AS uuid[]))" if scope.teams is not None else ""
    return f""",
u AS (
  -- 청구 총액 = 모델 + 웹 검색(DECISION 2) — 게이트웨이 예산 카운터와 같은 값.
  SELECT x.user_id, x.client, COALESCE(sum(x.c), 0) + COALESCE(sum(x.wc), 0) AS used
  FROM x WHERE x.user_id IS NOT NULL
  GROUP BY x.user_id, x.client
),
cand AS (
  SELECT us.id AS user_id, ac.client
  FROM auth.users us
  CROSS JOIN unnest(CAST(:ua_clients AS text[])) AS ac(client)
  LEFT JOIN auth.teams tm ON tm.id = us.team_id
  LEFT JOIN auth.departments dp ON dp.id = tm.dept_id
  WHERE us.is_active AND NOT us.is_service_account{team_f}
    AND CASE
      WHEN EXISTS (SELECT 1 FROM auth.user_allowed_clients p WHERE p.user_id = us.id)
        THEN EXISTS (SELECT 1 FROM auth.user_allowed_clients p
                     WHERE p.user_id = us.id AND p.client = ac.client)
      WHEN EXISTS (SELECT 1 FROM auth.team_allowed_clients p WHERE p.team_id = us.team_id)
        THEN EXISTS (SELECT 1 FROM auth.team_allowed_clients p
                     WHERE p.team_id = us.team_id AND p.client = ac.client)
      WHEN EXISTS (SELECT 1 FROM auth.org_allowed_clients p WHERE p.org_id = dp.org_id)
        THEN EXISTS (SELECT 1 FROM auth.org_allowed_clients p
                     WHERE p.org_id = dp.org_id AND p.client = ac.client)
      ELSE true
    END
),
keys AS (
  SELECT user_id, client FROM cand
  UNION
  -- 사용량 행은 금액 > 0 일 때만 — 비허용 앱·비활성 사용자의 0 원 행은 만들지 않는다.
  SELECT user_id, client FROM u WHERE used > 0
),
tot AS (SELECT count(*) AS n FROM keys),
pg AS (
  SELECT user_id, client FROM keys
  ORDER BY user_id, client
  LIMIT :p_limit OFFSET :p_offset
)
SELECT tot.n AS total, pg.user_id, COALESCE(us.saml_email, us.email) AS email,
       COALESCE(us.is_active, false) AS is_active, us.team_id, pg.client, u.used AS used_usd
FROM tot
LEFT JOIN pg ON true
LEFT JOIN auth.users us ON us.id = pg.user_id
LEFT JOIN u ON u.user_id = pg.user_id AND u.client = pg.client
ORDER BY pg.user_id, pg.client
"""


def page_sql(scope: ur.RollupScope) -> str:
    return ur.sql(scope, _page_select(scope))


async def fetch_page(session: AsyncSession, scope: ur.RollupScope, *, limit: int, offset: int):
    """(total, rows) — rows 는 (user_id, email, is_active, team_id, client, used_usd)."""
    if not scope.rollup_only:
        raise ValueError("usage-by-user-app must read rollups only")
    params = {"ua_clients": list(AICM_APP_CLIENTS), "p_limit": limit, "p_offset": offset}
    rows = (await ur.execute(session, scope, _page_select(scope), params)).all()
    total = int(rows[0].total) if rows else 0
    return total, [r for r in rows if r.user_id is not None]


# ── 한도 ─────────────────────────────────────────────────────────────────────

_CONFIGS_SQL = text("""
SELECT scope::text AS scope, scope_id, client, max_budget_usd, default_user_cap_usd,
       effective_from, created_at, is_active
FROM budget.budget_configs
WHERE scope_id = ANY(CAST(:ids AS uuid[]))
""")

_GROUPS_SQL = text("""
SELECT user_id, app_group, max_budget_usd, created_at
FROM budget.user_app_group_budgets
WHERE user_id = ANY(CAST(:ids AS uuid[])) AND app_group = ANY(CAST(:groups AS text[]))
""")


@dataclass(frozen=True)
class ConfigRow:
    scope: str
    scope_id: uuid.UUID
    client: str | None
    max_budget_usd: Decimal | None
    default_user_cap_usd: Decimal | None
    effective_from: date
    created_at: datetime | None
    is_active: bool


def pick_configs(rows: Iterable[Any], *, period_end: date, current: bool) -> dict[tuple, ConfigRow]:
    """키 (scope, scope_id, client) → 그 기간의 설정 행(모듈 docstring 의 규칙)."""
    by_key: dict[tuple, list] = {}
    for r in rows:
        by_key.setdefault((str(r.scope), r.scope_id, r.client), []).append(r)
    out: dict[tuple, ConfigRow] = {}
    for key, group in by_key.items():
        if current and not any(bool(r.is_active) for r in group):
            continue  # 삭제된 키 — 지금은 enforcement 대상이 아니다
        valid = [r for r in group if r.effective_from <= period_end]
        if not valid:
            continue  # 기간 뒤에 처음 생긴 설정(미래 날짜 포함)
        best = max(valid, key=lambda r: (r.effective_from, r.created_at or _EPOCH))
        out[key] = ConfigRow(str(best.scope), best.scope_id, best.client, best.max_budget_usd,
                             best.default_user_cap_usd, best.effective_from, best.created_at,
                             bool(best.is_active))
    return out


def effective_limit(
    *,
    client: str,
    app_cap: Decimal | None,
    group_cap: Decimal | None,
    user_total: Decimal | None,
    team_default_cap: Decimal | None,
    team_total: Decimal | None,
    unlimited_sentinel: Decimal | None = None,
) -> Decimal | None:
    """enforcement 계층들의 min() — 설정된 계층이 없으면 None."""
    personal = user_total if user_total is not None else team_default_cap
    team = None if (team_total is not None and team_total == unlimited_sentinel) else team_total
    group = group_cap if client in AICM_APP_CLIENTS else None
    caps = [v for v in (app_cap, group, personal, team) if v is not None]
    return min(caps) if caps else None


async def resolve_limits(
    session: AsyncSession,
    pairs: list[tuple[uuid.UUID, uuid.UUID | None, str]],
    *,
    period_end: date,
    current: bool,
) -> dict[tuple[uuid.UUID, str], Decimal | None]:
    """(user_id, team_id, client) 목록 → (user_id, client) → limit. 페이지 사용자만 읽는다."""
    from app.schemas.budgets import UNLIMITED_TEAM_BUDGET_USD

    if not pairs:
        return {}
    user_ids = sorted({u for u, _, _ in pairs}, key=str)
    team_ids = sorted({t for _, t, _ in pairs if t is not None}, key=str)
    ids = [str(i) for i in (*user_ids, *team_ids)]
    cfg_rows = (await session.execute(_CONFIGS_SQL, {"ids": ids})).all()
    cfgs = pick_configs(cfg_rows, period_end=period_end, current=current)
    grp_rows = (await session.execute(
        _GROUPS_SQL, {"ids": [str(u) for u in user_ids], "groups": list(AICM_APP_CLIENTS)})).all()
    groups: dict[tuple[uuid.UUID, str], Decimal] = {}
    for g in grp_rows:
        created = g.created_at.date() if g.created_at is not None else None
        if created is not None and created > period_end:
            continue
        groups[(g.user_id, g.app_group)] = g.max_budget_usd

    def _cap(scope: str, sid, client):
        row = cfgs.get((scope, sid, client))
        return row.max_budget_usd if row is not None else None

    out: dict[tuple[uuid.UUID, str], Decimal | None] = {}
    for uid, tid, client in pairs:
        team_row = cfgs.get(("TEAM", tid, None)) if tid is not None else None
        if team_row is None or team_row.max_budget_usd is None:
            # 게이트웨이 fail-closed: no_team_assigned / team_budget_unset → 한도 0
            out[(uid, client)] = Decimal("0")
            continue
        out[(uid, client)] = effective_limit(
            client=client,
            app_cap=_cap("USER", uid, client),
            group_cap=groups.get((uid, client)),
            user_total=_cap("USER", uid, None),
            team_default_cap=team_row.default_user_cap_usd if team_row is not None else None,
            team_total=team_row.max_budget_usd if team_row is not None else None,
            unlimited_sentinel=UNLIMITED_TEAM_BUDGET_USD,
        )
    return out


# ── 직렬화 ───────────────────────────────────────────────────────────────────


def fmt_used(value: Decimal | None) -> str:
    """사용량 — 0(행 없음 포함)은 "0", 그 밖은 소수 6자리(usage cost 정밀도)."""
    if value is None or Decimal(value) == 0:
        return "0"
    return str(Decimal(value).quantize(_USD6))


def fmt_limit(value: Decimal | None) -> str | None:
    """한도 — 소수 4자리(budget 열 정밀도), 없으면 null."""
    return None if value is None else str(Decimal(value).quantize(_USD4))
