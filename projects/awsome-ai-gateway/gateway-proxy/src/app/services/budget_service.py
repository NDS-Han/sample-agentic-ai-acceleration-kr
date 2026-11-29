# Copyright 2026 © Amazon.com and Affiliates: This deliverable is considered Developed Content as defined in the AWS Service Terms.

from __future__ import annotations

import asyncio
import json
import math
import re
import time
from decimal import Decimal, InvalidOperation, Overflow
from uuid import uuid4

from redis.exceptions import RedisError

import structlog
from sqlalchemy import literal, select, union, union_all
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.budget import BudgetConfig, BudgetScope, BudgetUsage, UserAppGroupBudget
from app.resilience.redis_retry import call_with_transient_retry
from app.schemas.domain import BudgetPolicy, BudgetStatus
from app.services import budget_degraded as _bd
from app.services.hot_path import DB_BREAKER, HotDbUnavailable, is_redis_infra_error
from app.services.lua_loader import LuaScriptLoader

logger = structlog.get_logger(__name__)


class BudgetBackendUnavailableError(PermissionError):
    """예산 체크 백엔드(DB+Redis 양쪽) 불가 — 예산 거절(429)과 구분한다.

    PermissionError 를 상속해 기존 호출부는 유지되지만, 미들웨어는 이 서브클래스를
    먼저 잡아 503 을 낸다 — 인프라 장애를 'no_budget_assigned' 429 로 오보하면
    사용자가 예산을 문의하고 운영자는 장애 원인을 못 찾는다.
    """


class _PolicyUnknown(Exception):
    """Redis 에 설정 키가 없고, DB 는 답하지 않고, 프로세스 캐시도 모른다 (wave 1c).

    Redis 판정을 그대로 돌리면 '키 없음' 이 team_budget_unset(429) 또는 개인 한도 미적용으로
    읽힌다 — 둘 다 틀린 답이다. 마지막 상태 판정(→ 유예 창)으로 넘긴다.
    """


class _DbAccess:
    """예산 핫패스의 DB 읽기 — 전부 ``hot_db_timeout_sec`` 데드라인 + 프로세스 DB 브레이커.

    - ``session``: 호출자가 준 세션(테스트·레거시 호출부). 읽기마다 같은 세션을 쓴다.
    - ``session_factory``: 미들웨어 경로(메인 풀). 읽기마다 짧은 세션을 데드라인 안에서 연다 —
      요청 내내 커넥션을 쥐지 않고, 느린 DB 의 체크아웃·세션 정리도 데드라인에 묶인다
      (A5 강등 미들웨어 ``_bounded_lookup`` 과 같은 패턴). wave 1 의 hot-path 풀(4+2)은
      인증 전용으로 남긴다 — 예산 읽기까지 얹으면 콜드 스타트에 체크아웃 경쟁으로 인증과
      예산이 함께 데드라인을 넘겨 브레이커가 열렸다(로컬 장애 시험에서 실측).
    - ``db_degraded``: 헬스체커가 DB_DEGRADED 로 본 상태 — 시도 없이 바로 불가.

    타임아웃·인프라 오류(SQLAlchemyError/OSError)는 브레이커를 열고 ``HotDbUnavailable`` 로
    바뀐다. 그 밖의 예외(코드 버그)는 그대로 전파한다(500 — 재시도 가능한 장애로 위장하지 않음).
    """

    def __init__(self, session=None, session_factory=None, *, db_degraded: bool = False) -> None:
        self.session = session
        self.factory = session_factory
        self.db_degraded = db_degraded

    @property
    def configured(self) -> bool:
        """DB 경로가 이 호출에 존재하는가(열화 여부와 무관)."""
        return self.session is not None or self.factory is not None

    async def run(self, fn, *, what: str):
        from app.config import get_settings

        if self.db_degraded or not DB_BREAKER.available():
            raise HotDbUnavailable(f"{what}: db unavailable (degraded or breaker open)")
        timeout = get_settings().hot_db_timeout_sec
        try:
            async with asyncio.timeout(timeout):
                if self.session is not None:
                    return await fn(self.session)
                async with self.factory() as s:
                    return await fn(s)
        except TimeoutError as e:
            DB_BREAKER.trip(f"{what}:timeout")
            await self._rollback(timeout)
            raise HotDbUnavailable(f"{what}: timed out after {timeout}s") from e
        except PermissionError:
            # 예산 거절(429)·BudgetBackendUnavailableError — PermissionError 는 OSError 의
            # 서브클래스라 아래 인프라 분기보다 먼저 그대로 내보내야 한다.
            raise
        except (SQLAlchemyError, OSError) as e:
            DB_BREAKER.trip(f"{what}:{type(e).__name__}")
            await self._rollback(timeout)
            raise HotDbUnavailable(f"{what}: {type(e).__name__}") from e

    async def _rollback(self, timeout: float) -> None:
        if self.session is None:
            return
        try:
            async with asyncio.timeout(timeout):
                await _safe_rollback(self.session)
        except TimeoutError:
            pass


async def _safe_rollback(db) -> None:
    """best-effort DB 구문 실패 후 세션을 되돌린다 — 롤백 자체 실패는 무시.

    Postgres 는 한 구문이 실패하면 트랜잭션이 aborted 상태로 남아 이후 모든
    구문이 InFailedSQLTransaction/PendingRollbackError 로 연쇄 실패한다.
    """
    if db is None:
        return
    try:
        await db.rollback()
    except Exception:
        pass


BUDGET_CONFIG_TTL = None  # 무기한 (Admin 변경 시 DEL로 무효화)

# "개인/앱 예산 행 없음" Redis 표지(``budget:config:user:{uid}[:client]:none``)의 수명 —
# 재수화된 설정 키(ex=300)와 같다. 설정 키가 생기면 표지는 무시된다(wave 1c).
_NEGATIVE_MARKER_TTL = 300

# 취소된 호출이 뒤에 남긴 백그라운드 정리 태스크 — GC 방지 참조 보관소
# (asyncio 문서의 documented 패턴; done_callback 으로 스스로 제거한다).
_BACKGROUND_TASKS: set[asyncio.Task] = set()

# per-app(client) 예산 대상 클라이언트. client_identifier 토큰과 동일 집합
# (claude-code / cowork / codex). 새 앱 추가 시 여기 + DB CHECK 제약 + admin-api 동기화.
PER_APP_BUDGET_CLIENTS = ("claude-code", "cowork", "codex")

# 사용자 결정(2026-11-26): app-group 은 두 개뿐이며 앱과 1:1 이다.
# legacy 다른 이름의 행은 남아 있을 수 있지만 enforcement 대상은 이 두 그룹만이다.
APP_GROUP_BY_CLIENT = {"claude-code": "claude-code", "cowork": "cowork"}
APP_GROUP_CLIENTS = tuple(APP_GROUP_BY_CLIENT.values())
APP_CLIENT_BY_GROUP = {g: c for c, g in APP_GROUP_BY_CLIENT.items()}


# Redis INCRBYFLOAT 파서가 받는 형식 — Python float() 는 '1_000'(PEP-515
# 언더스코어)·' 5' 처럼 Lua tonumber/Redis 가 거부하는 값을 받는다.
# 프로브가 건강으로 오진하면 Lua 는 nil/거부로 읽어 reserve 가 영구 deny
# 인데 자치 경로가 없다(17차 리뷰 F4) — 형식 불일치도 오염으로 본다.
_COUNTER_VALUE_RE = re.compile(r"^[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?$")


def _counter_unhealthy(v) -> bool:
    """Redis 사용량 카운터의 비정상 판정 — rebuild 트리거용.

    부재(None)·비수치('abc')·비유한('nan'/'inf')·음수를 전부 오염으로 본다.
    isfinite 필수 — 'nan' 은 nan<0 가 False 라 음수 검사가 트리거를 놓치고
    check 의 비교는 전부 false 라 allowed:true 로 조용히 fail-open 된다
    (13차 리뷰). float() ValueError('abc' 등)도 오염으로 간주해야 그 키가
    probe 를 죽이지 않고 rebuild 의 fin() 으로 치유된다(14차 리뷰).
    """
    if v is None:
        return True
    if isinstance(v, bytes):
        try:
            v = v.decode("ascii")
        except UnicodeDecodeError:
            return True
    if not isinstance(v, str) or not _COUNTER_VALUE_RE.match(v):
        return True
    try:
        f = float(v)
    except (ValueError, TypeError):
        return True
    return not math.isfinite(f) or f < 0


class _PolicyConflict(Exception):
    """Redis owner generation moved while a DB snapshot was being published."""


def budget_generation_key(scope: str, owner_id: str) -> str:
    """Per-owner policy generation fence key (same Redis Cluster hash slot)."""
    return f"budget:configgen:{scope}:{{{owner_id}}}"


def _redis_text(value) -> str | None:
    if value is None:
        return None
    if isinstance(value, bytes):
        return value.decode()
    return str(value)


async def _sample_generation(redis, gen_key: str) -> str:
    return _redis_text(await redis.get(gen_key)) or "0"


async def _generation_has_moved(redis, gen_key: str) -> bool:
    """Whether this owner has any fenced invalidation evidence yet."""
    try:
        return (await _sample_generation(redis, gen_key)) != "0"
    except Exception:
        return False


# Publication is compare-and-set: the fence sample must predate the DB read,
# and the write is accepted only if the owner generation is unchanged when the
# write executes. No command is added to steady-state cache hits — this runs
# only in hydration/degraded refresh paths.
_CONFIG_PUBLISH_LUA = """
local cur = redis.call('GET', KEYS[2]) or '0'
if cur ~= ARGV[1] then
  return 0
end
redis.call('SET', KEYS[1], ARGV[2], 'EX', tonumber(ARGV[3]))
if ARGV[4] == '1' then
  redis.call('DEL', KEYS[3])
end
return 1
"""

_NEGATIVE_PUBLISH_LUA = """
local cur = redis.call('GET', KEYS[2]) or '0'
if cur ~= ARGV[1] then
  return 0
end
redis.call('DEL', KEYS[3])
redis.call('SET', KEYS[1], ARGV[2], 'EX', tonumber(ARGV[3]))
return 1
"""


async def _publish_config_fenced(redis, config_key: str, gen_key: str,
                                 fence: str, data: dict, *,
                                 ttl: int = 300,
                                 negative_key: str | None = None) -> bool:
    payload = dict(data)
    payload["_gen"] = str(fence)
    ok = await redis.eval(
        _CONFIG_PUBLISH_LUA,
        3,
        config_key,
        gen_key,
        negative_key or config_key,
        str(fence),
        json.dumps(payload),
        str(ttl),
        "1" if negative_key else "0",
    )
    return bool(ok)


async def _publish_absence_fenced(redis, marker_key: str, gen_key: str,
                                  fence: str, config_key: str,
                                  *, ttl: int = _NEGATIVE_MARKER_TTL) -> bool:
    payload = json.dumps({"v": 1, "_gen": str(fence)})
    ok = await redis.eval(
        _NEGATIVE_PUBLISH_LUA,
        3,
        marker_key,
        gen_key,
        config_key,
        str(fence),
        payload,
        str(ttl),
    )
    return bool(ok)


def _generation_key_for_policy(pk: tuple) -> str:
    if pk[0] == "team":
        return budget_generation_key("team", str(pk[1]))
    return budget_generation_key("user", str(pk[1]))


def settle_eval_args(resv: dict) -> tuple:
    """budget_settle eval 의 키 목록 — 예약 스펙에 인덱스 키가 있으면 5키.

    롤링 배포 창에 구버전 파드가 만든 스펙에는 idx_key/idx_field 가 없다 —
    그 경우 4키 호출로 settle 은 그대로 동작하고 인덱스 HDEL 만 건너뛴다
    (인덱스에 안 실린 마커는 rebuild 의 SCAN 폴백이 잡는다, R22 r1 S1).
    호출자는 ARGV 로 ``(actual, fallback, idx_field or "", reserved,
    marker_ttl)`` 를 이어 붙인다 —
    4키 경로의 빈 idx_field 는 Lua 가 무시한다. 이 분기를 여기 한 군데에만
    둔다 — cost_recorder 와 settle_budget 이 따로 들고 있으면 계약 변경 시
    한쪽만 갱신돼 인덱스 HDEL 이 조용히 빠진다(R22 r4 S2).
    """
    if resv.get("idx_key") and resv.get("idx_field"):
        return (
            5,
            resv["usage_key"], resv["config_key"], resv["marker_key"],
            resv["resvsum_key"], resv["idx_key"],
        )
    return (
        4,
        resv["usage_key"], resv["config_key"], resv["marker_key"],
        resv["resvsum_key"],
    )

# 정책 파라미터 기본값 — DB 스키마에 없으므로 Python 기본값 사용.
# 향후 budget_configs에 컬럼 추가 시 (requirements.md §6b 장래 추가 항목) DB 값으로 교체.
DEFAULT_SOFT_LIMIT_PCT = 110
DEFAULT_THROTTLE_RPM_PCT = 50
DEFAULT_THRESHOLDS = [80, 90, 100]


def _row_thresholds(config) -> list[int]:
    """``BudgetConfig`` 행의 알림 임계값 — DB 가 진실의 원천이다(migration 0041).

    ⚠️ 빈 배열은 **유효한 설정**이고 "이 예산에는 임계값 알림을 보내지 않는다" 를 뜻한다.
       그래서 ``or DEFAULT_THRESHOLDS`` 로 채우지 않는다 — 그러면 운영자가 의도적으로 비운
       설정을 재수화가 되살린다.

    컬럼이 없는 구 스키마(0037 미적용)에서는 속성 자체가 없으므로 그때만 기본값을 쓴다.
    """
    raw = getattr(config, "alert_thresholds", None)
    if raw is None:
        return list(DEFAULT_THRESHOLDS)
    # Postgres 배열은 NULL 원소를 담을 수 있다 — int(None) TypeError 가
    # _check_budget_db 까지 올라가면 인프라 오류가 아니라 재전파돼 그 스코프의
    # 모든 요청이 500 이 된다(18차 리뷰 F3). NULL 은 무시하고 나머지로 판정.
    return sorted({int(v) for v in raw if v is not None})


def _user_config_data(config, app_clients: list[str]) -> dict:
    """USER 총예산 행 → ``budget:config:user:{uid}`` JSON (ensure_config_cached 와 같은 shape)."""
    return {
        "limit_usd": str(config.max_budget_usd),
        "policy": _policy_to_lua_value(_db_policy_to_domain(config.policy)),
        "soft_limit_pct": DEFAULT_SOFT_LIMIT_PCT,
        "throttle_rpm_pct": DEFAULT_THROTTLE_RPM_PCT,
        # ⚠️ 운영자 임계값은 DB 가 원천이다(migration 0041) — ensure_config_cached 주석 참조.
        "thresholds": _row_thresholds(config),
        "app_clients": app_clients,
    }


def _team_config_data(config) -> dict:
    """TEAM 행 → ``budget:config:team:{tid}`` JSON (_hydrate_team_config_cache 와 같은 shape)."""
    return {
        "limit_usd": str(config.max_budget_usd),
        "policy": _policy_to_lua_value(_db_policy_to_domain(config.policy)),
        "thresholds": _row_thresholds(config),
        # 팀 기본 유저 cap D — admin DEL-only 경로의 재수화가 D 를 잃지
        # 않도록 DB 행에서 함께 싣는다(§6-6). 현행 Lua 는 미지 필드를 무시.
        "default_user_cap_usd": (
            str(config.default_user_cap_usd)
            if config.default_user_cap_usd is not None
            else None
        ),
    }


def _client_config_data(config) -> dict:
    """per-app/app-group 유효 정책 → ``budget:config:user:{uid}:{client}`` JSON."""
    out = {
        "limit_usd": str(config.max_budget_usd),
        "policy": _policy_to_lua_value(_db_policy_to_domain(config.policy)),
        "soft_limit_pct": DEFAULT_SOFT_LIMIT_PCT,
        "throttle_rpm_pct": DEFAULT_THROTTLE_RPM_PCT,
        "thresholds": _row_thresholds(config),
    }
    layers = getattr(config, "layers", None)
    if layers:
        out["layers"] = layers
    return out


class _ClientPolicyRow:
    """정책 합성에 필요한 최소 행 형상 — ORM/UNION 결과를 같은 코드로 다룬다."""

    __slots__ = ("client", "max_budget_usd", "policy", "alert_thresholds", "layers")

    def __init__(
        self, *, client=None, max_budget_usd=None, policy=None, alert_thresholds=None,
        layers=None,
    ) -> None:
        self.client = client
        self.max_budget_usd = max_budget_usd
        self.policy = policy
        self.alert_thresholds = alert_thresholds
        self.layers = layers


def _limit_sort_value(value) -> Decimal:
    """min() 비교용 금액 — 비유한/NULL 한도는 가장 제한적인 값으로 본다.

    per-app 정책의 기존 DB/Redis 판정은 NULL 이나 비유한 한도를 사실상 0(차단)으로
    수렴한다. 합성 단계에서 그 행이 finite 한 다른 행에 밀려 조용히 fail-open 되지
    않게 정렬값을 최하위로 둔다.
    """
    if value is None or not value.is_finite():
        return Decimal("-Infinity")
    return value


def _finite_limit(value) -> Decimal:
    """정책 행의 한도를 판정용 Decimal 로 정규화 — NULL/비유한/음수는 0(차단)."""
    try:
        out = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return Decimal("0")
    if not out.is_finite() or out < 0:
        return Decimal("0")
    return out


def _policy_layer_data(row, source: str) -> dict:
    """Redis 다중 정책 설정에 싣는 한 계층 — 같은 client 카운터를 같이 평가한다."""
    return {
        "source": source,
        "limit_usd": str(row.max_budget_usd),
        "policy": _policy_to_lua_value(_db_policy_to_domain(row.policy)),
        "soft_limit_pct": DEFAULT_SOFT_LIMIT_PCT,
        "throttle_rpm_pct": DEFAULT_THROTTLE_RPM_PCT,
        "thresholds": _row_thresholds(row),
    }


def _compose_client_policy(app_config, group_config):
    """per-app cap 과 app-group cap 의 유효 정책.

    두 행이 있으면 낮은 금액 행 하나를 고르지 않고 두 정책을 모두 보존한다 —
    한쪽의 THROTTLE/SOFT_WARNING 이 다른 쪽 HARD_BLOCK 을 지우지 못하고,
    어느 쪽의 0 cap 도 즉시 차단한다. ``layers`` 는 Redis Lua/DB 폴백이 같은
    client 사용량 카운터에 대해 각 정책을 독립 평가하게 하는 신규 표현이다.

    최상위 limit/policy 필드는 layers 를 모르는 구버전 소비자를 위한 보수적
    폴백이다: hard/soft 의 실제 차단 시점 중 가장 이른 cap 을 hard_block 으로
    둔다(차단은 보존하고 warning/throttle 신호만 신버전이 복원한다). 한쪽만
    있으면 기존처럼 그 행을 그대로 쓴다.
    """
    rows: list[tuple[str, object]] = []
    if app_config is not None:
        rows.append(("app", app_config))
    if group_config is not None:
        rows.append(("group", group_config))
    if not rows:
        return None
    if len(rows) == 1:
        return rows[0][1]

    layers = [_policy_layer_data(row, source) for source, row in rows]
    thresholds = sorted({t for layer in layers for t in layer["thresholds"]})
    block_caps: list[Decimal] = []
    nominal: list[Decimal] = []
    for _source, row in rows:
        limit = _finite_limit(row.max_budget_usd)
        nominal.append(limit)
        policy = _db_policy_to_domain(row.policy)
        if limit <= 0:
            block_caps.append(limit)
        elif policy == BudgetPolicy.HARD_BLOCK:
            block_caps.append(limit)
        elif policy == BudgetPolicy.SOFT_WARNING:
            block_caps.append(limit * Decimal(DEFAULT_SOFT_LIMIT_PCT) / Decimal(100))
    if block_caps:
        top_limit = min(block_caps)
        top_policy = BudgetPolicy.HARD_BLOCK
    else:
        # 전부 THROTTLE — 금액 차단은 없지만 구버전 소비자도 가장 낮은
        # 명목 한도의 throttle 신호는 보게 한다.
        top_limit = min(nominal)
        top_policy = BudgetPolicy.THROTTLE
    return _ClientPolicyRow(
        max_budget_usd=top_limit,
        policy=top_policy,
        alert_thresholds=thresholds,
        layers=layers,
    )


def _effective_client_policy_stmt(user_id: str, client: str):
    """(user, client)의 per-app 행과 1:1 app-group 행을 한 번의 DB 왕복으로 읽는 SELECT."""
    app_stmt = select(
        literal("app").label("source"),
        BudgetConfig.max_budget_usd,
        BudgetConfig.policy,
        BudgetConfig.alert_thresholds,
    ).where(
        BudgetConfig.scope == BudgetScope.USER,
        BudgetConfig.scope_id == user_id,
        BudgetConfig.client == client,
        BudgetConfig.is_active == True,  # noqa: E712
    )
    group = APP_GROUP_BY_CLIENT.get(client)
    if group is None:
        return app_stmt
    group_stmt = select(
        literal("group").label("source"),
        UserAppGroupBudget.max_budget_usd,
        UserAppGroupBudget.policy,
        UserAppGroupBudget.alert_thresholds,
    ).where(
        UserAppGroupBudget.user_id == user_id,
        UserAppGroupBudget.app_group == group,
    )
    return union_all(app_stmt, group_stmt)


async def _load_effective_client_policy(db: AsyncSession, user_id: str, client: str):
    """DB 에서 per-app+app-group 정책을 읽어 min() 으로 합성한다 (한 왕복)."""
    rows = (await db.execute(_effective_client_policy_stmt(user_id, client))).all()
    app_row = None
    group_row = None
    for source, max_budget_usd, policy, alert_thresholds in rows:
        row = _ClientPolicyRow(
            max_budget_usd=max_budget_usd,
            policy=policy,
            alert_thresholds=alert_thresholds,
        )
        if source == "app" and app_row is None:
            app_row = row
        elif source == "group":
            group_row = row
    return _compose_client_policy(app_row, group_row)


def _put_team_policy(team_id: str, config, *, generation: str | None = None) -> None:
    """TEAM 행(또는 None) → 정책 캐시. T=NULL 'D-only' 행은 행 없음과 같다(§3-1)."""
    _bd.DEGRADED.policy.put(
        _bd.PolicyCache.team_key(team_id),
        None if config is None or config.max_budget_usd is None else _team_config_data(config),
        generation=generation,
    )


def _put_user_policy(
    user_id: str, rows: list, group_rows: dict[str, object] | None = None,
    *, generation: str | None = None,
) -> None:
    """USER 활성 행 전체(총예산 + per-app) + app-group 행 → 정책 캐시.

    ``group_rows`` 는 app(=client) 이름을 키로 한다. 캐시에 싣는 client 정책은
    per-app cap 과 1:1 app-group cap 의 min() 으로 미리 합성된 값이다.
    """
    total = next((r for r in rows if r.client is None), None)
    apps = {r.client: r for r in rows if r.client}
    groups = group_rows or {}
    effective: dict[str, object] = {}
    for c in PER_APP_BUDGET_CLIENTS:
        row = _compose_client_policy(apps.get(c), groups.get(c))
        if row is not None:
            effective[c] = row
    pc = _bd.DEGRADED.policy
    pc.put(
        _bd.PolicyCache.user_key(user_id),
        _user_config_data(total, sorted(effective)) if total is not None else None,
        generation=generation,
    )
    for c in PER_APP_BUDGET_CLIENTS:
        row = effective.get(c)
        pc.put(_bd.PolicyCache.client_key(user_id, c),
               _client_config_data(row) if row is not None else None,
               generation=generation)


def _period_bounds(period: str):
    """리포팅 TZ 'YYYY-MM' → [월초, 다음 월초) — ``requested_at`` 범위 조건(인덱스 사용)."""
    from app.services.web_search_quota import period_utc_range

    return period_utc_range(period)


def _policy_to_lua_value(policy: BudgetPolicy | str) -> str:
    """Python BudgetPolicy(lowercase value) → Lua/Redis 내부 표현(lowercase)."""
    return policy.value if isinstance(policy, BudgetPolicy) else str(policy).lower()


def _db_policy_to_domain(db_policy) -> BudgetPolicy:
    """DB enum(UPPERCASE) → domain BudgetPolicy(lowercase value).

    admin-api `BudgetPolicy` ORM과 gateway-proxy `schemas.domain.BudgetPolicy`의
    value 표기가 다름(UPPERCASE vs lowercase). 변환 계층.
    """
    raw = db_policy.value if hasattr(db_policy, "value") else str(db_policy)
    try:
        return BudgetPolicy(raw.lower())
    except ValueError:
        # Lua 가 미지 정책을 hard_block 으로 정규화하는 것과 같은 보수적
        # 수렴(9차 리뷰). PG 네이티브 ENUM 행은 ORM 하이드레이션에서 먼저
        # StatementError 로 죽으므로 실도달은 비-enum 입력(다른 enum 클래스/
        # 장래 str 컬럼) 한정이다(10차 리뷰).
        logger.warning("budget_unknown_policy_normalized", raw=raw)
        return BudgetPolicy.HARD_BLOCK



def _as_client_list(value) -> list[str]:
    """``app_clients`` 필드를 리스트로 정규화한다.

    admin-api 가 이 필드를 Lua 로 병합하는데(core/budget_cache.py — 로그인과 예산
    변경이 서로의 필드를 지우던 클로버를 막기 위해), Redis 의 cjson 은 빈 배열을
    표현할 수 없어 ``[]`` 를 ``{}`` 로 인코딩한다(실측: redis 7.4). 둘 다 "활성
    per-app 예산이 없다" 는 뜻이다.

    ⚠️ 비어 있지 않은 dict 는 **리스트로 바꾸지 않는다** — 그건 예상 밖의 형상이고,
       키를 client 이름으로 착각해 통과시키면 없는 예산을 있다고 판정할 수 있다.
       그런 경우는 빈 리스트로 떨어뜨려(= per-app 평가 없음) 부모 USER 예산만 걸린다.
    """
    if isinstance(value, list):
        return [str(v) for v in value]
    if isinstance(value, dict) and not value:
        return []
    return []

def _evaluate_layer(
    used: Decimal, limit: Decimal, policy: BudgetPolicy,
    thresholds: list[int] | None = None,
) -> tuple[str | None, bool, bool]:
    """한 예산 계층의 판정. ``(block_reason_suffix, soft_warning, throttle_active)``.

    ⚠️ 이 함수가 따로 있는 이유. DB 폴백은 오랫동안 **정책을 보기 전에** 무조건
       ``used >= limit`` 에서 차단했다. Redis 경로(``redis_scripts/budget_check.lua``)는
       같은 상태에서 정책을 먼저 본다:

         hard_block    100% 에서 차단
         soft_warning  soft_limit_pct(기본 110%) 까지 허용, 100% 를 넘으면 경고 플래그만
         throttle      **차단하지 않는다** — RPM 만 줄인다

       그래서 SOFT_WARNING 팀이 $1000.50/$1000 인 상태에서 Redis 가 한 번 타임아웃되면,
       Redis 경로였다면 통과했을 요청이 DB 폴백에서는 429 가 됐다 — Redis 가 degrade 된
       동안 팀 전원이 막힌다. THROTTLE 도 같다: 설계상 절대 차단하지 않는 정책인데 폴백에서만
       100% 에서 막혔다.

       부수적으로 ``team_soft_limit_exceeded`` 와 ``soft_warning=True`` 는 폴백 경로에서
       **도달 불가능한 죽은 코드**였다(무조건 raise 가 먼저였다). 즉 ``X-Budget-Warning``
       헤더가 Redis 다운 중에는 나오지 않았다.

    ⚠️ 판정 **순서**가 Lua 와 같아야 한다(hard_block → soft_warning → throttle). 순서가
       달라지면 같은 상태가 경로에 따라 다르게 판정된다 — 그것이 원래의 결함이다.

    ⚠️ 이 변경으로 폴백은 이전보다 **느슨해진다**: Redis 다운 중 SOFT_WARNING 사용자는
       110% 까지 쓸 수 있고 THROTTLE 사용자는 100% 에서 막히지 않는다. 그것이 저장된 정책이
       말하는 바이고 Redis 경로가 이미 그렇게 동작하지만, 돈이 나가는 동작의 변경이다.
    """
    # D-8/I-1: limit = 0 은 정책과 무관하게 항상 차단 — SOFT_WARNING/THROTTLE 의
    # `limit > 0` 가드 뒤로 명시적 0 cap 이 빠져나가던 구멍을 막는다.
    if limit <= 0:
        return "budget_exceeded", False, False

    if policy == BudgetPolicy.HARD_BLOCK and used >= limit:
        return "budget_exceeded", False, False

    soft_warning = False
    if policy == BudgetPolicy.SOFT_WARNING and limit > 0:
        effective_limit = limit * Decimal(DEFAULT_SOFT_LIMIT_PCT) / Decimal(100)
        if used >= effective_limit:
            return "soft_limit_exceeded", False, False
        if used >= limit:
            soft_warning = True

    throttle_active = False
    if policy == BudgetPolicy.THROTTLE:
        usage_pct = int(used / limit * 100) if limit > 0 else 0
        # 호출자가 넘긴 행의 alert_thresholds — 하드코딩된 기본값으로 판정하면
        # Redis 경로(Lua 는 config.thresholds 를 순회)와 degrade 방향에 따라
        # 발화가 갈린다(9차 ponytail #2). [] 는 유효한 설정(발화 끔)이라
        # or 폴백 없이 None 만 기본값으로 본다.
        _ts = DEFAULT_THRESHOLDS if thresholds is None else thresholds
        for threshold in sorted(_ts, reverse=True):
            if usage_pct >= threshold:
                throttle_active = True
                break

    return None, soft_warning, throttle_active


def _build_status(tiers: list[tuple[str, dict]], team_result: dict) -> BudgetStatus:
    """평가된 계층 결과들을 §6-3/§6-5 규칙으로 하나의 BudgetStatus 로 조합한다.

    각 tier dict 는 ``limit_usd, used_usd, policy(lowercase), soft_warning,
    throttle_active, throttle_rpm_pct, threshold_pct`` 를 가진다
    (Redis 경로 = budget_check.lua 의 JSON, DB 폴백 = 같은 shape 로 정규화).

    - ``remaining_usd`` = 모든 계층의 "차단 시점까지의 잔여" 최솟값.
      SOFT_WARNING 은 ``limit × soft_limit_pct/100 - used`` (실효 한도 기준),
      THROTTLE 계층은 금액 차단이 없으므로 후보에서 제외(§6-5).
    - ``tier`` = 최솟값을 만든 계층명 — 헤더의 Limit/Used 비노출 게이팅에 사용.
    - ``warning_tiers`` = soft_warning 상태인 계층 전부 (헤더용, §6-3).
    - ``throttle_rpm_pct`` = 활성 계층 중 **가장 작은** 값 (§6-3).
    - ``policy``/``threshold_pct``/``thresholds`` = TEAM 결과 그대로 —
      downgrade middleware·soft_limit_pct 등 기존 소비자의 의미를 유지한다.
    """
    best: tuple[Decimal, str, dict] | None = None
    warning_tiers: list[str] = []
    active_throttle_pcts: list[int] = []

    for name, r in tiers:
        if r.get("soft_warning"):
            warning_tiers.append(name)
        if r.get("throttle_active"):
            active_throttle_pcts.append(int(r.get("throttle_rpm_pct") or 50))

        policy = r.get("policy", "hard_block")
        if policy == BudgetPolicy.THROTTLE.value:
            continue
        limit = Decimal(str(r.get("limit_usd", 0)))
        used = Decimal(str(r.get("used_usd", 0)))
        # 계층별 soft_limit_pct 를 반영 — Lua 는 config 의 값을 쓰므로
        # 조합도 같은 값을 써야 잔여 계산이 판정과 일치한다.
        soft_pct = r.get("soft_limit_pct") or DEFAULT_SOFT_LIMIT_PCT
        effective = (
            limit * Decimal(str(soft_pct)) / Decimal(100)
            if policy == BudgetPolicy.SOFT_WARNING.value
            else limit
        )
        remaining = effective - used
        if best is None or remaining < best[0]:
            best = (remaining, name, r)

    if best is None:
        # 전 계층이 THROTTLE — 금액 차단이 없는 팀의 정규 형태다(§6-5 에서
        # throttle 은 잔여 후보가 아니다). 마지막 계층을 표시용으로 쓰고
        # 잔여는 limit-used 그대로 보인다 — throttle 은 초과해도 차단하지
        # 않으므로 음수도 정직한 표시다. assert 로 터뜨리면 Redis 경로의
        # generic catch → DB 폴백 → 같은 assert 재전파로 그 팀 전체가
        # 500 이 된다(9차 ponytail #1).
        _name, _r = tiers[-1]
        best = (
            Decimal(str(_r.get("limit_usd", 0)))
            - Decimal(str(_r.get("used_usd", 0))),
            _name,
            _r,
        )
    remaining, tier, decisive = best
    # 임계값은 팀 계층 dict 에 실린 값을 쓴다 — Redis 경로의 lua 결과는 이 키를
    # 싣지 않으므로(None → 기본값) 예전 동작과 같고, DB degrade 경로는 호출자가
    # ``_row_thresholds(team_config)`` 를 넣어준다. 빈 배열은 유효한 설정
    # (알림 끔)이라 ``or`` 로 기본값을 쓰지 않는다(_row_thresholds 주석 참조).
    thresholds = team_result.get("thresholds")
    return BudgetStatus(
        remaining_usd=remaining,
        limit_usd=Decimal(str(decisive.get("limit_usd", 0))),
        used_usd=Decimal(str(decisive.get("used_usd", 0))),
        policy=BudgetPolicy(team_result.get("policy", "hard_block")),
        throttle_rpm_pct=min(active_throttle_pcts) if active_throttle_pcts else 50,
        threshold_pct=team_result.get("threshold_pct", 0),
        thresholds=thresholds if thresholds is not None else list(DEFAULT_THRESHOLDS),
        throttle_active=bool(active_throttle_pcts),
        soft_warning=bool(warning_tiers),
        tier=tier,
        warning_tiers=warning_tiers,
    )


class BudgetService:
    """예산 정책 확인 서비스."""

    @staticmethod
    async def _index_in_warmup(redis) -> bool:
        """pendingidx 인덱스가 모든 마커를 커버한다고 신뢰할 수 있는 창인가.

        롤링 배포·신규 도입 직후 ``budget_reservation_ttl_seconds``(마커 수명)
        동안은 구버전 파드가 만든 인덱스 없는 마커가 살아 있을 수 있다 —
        그 창에는 rebuild 가 인덱스 대신 키스페이스 SCAN 을 써야 한다
        (R22 r2 S6). 첫 신버전 관측 시각을 ``budget:pendingidx:since`` 에
        NX 로 세우고, 그 시각부터 마커 TTL 이 지나면 웜업 종료 — 그때 살아남은
        마커는 전부 신버전이 쓴 인덱스 포함분이다.
        """
        from app.config import get_settings

        settings = get_settings()
        if not settings.budget_pendingidx_warmup:
            # 롤아웃 완료 선언 — 인덱스 미포함 구버전 파드가 없으므로 웜업 불필요.
            # Redis 플러시 직후의 rebuild 폭풍 창에서도 SCAN 폴백으로 돌아가지
            # 않는다(R22 r4 N5).
            return False
        ttl = settings.budget_reservation_ttl_seconds
        try:
            raw = await redis.get("budget:pendingidx:since")
            if raw is None:
                # 만료 없이 둔다 — ttl*2 로 만료를 걸면 만료 시점부터 웜업이
                # 다시 시작돼 무한 반복된다(시간의 절반 가까이 SCAN 폴백,
                # R22 r3 S3). Redis 전체가 플러시되면 키가 사라져 웜업이
                # 재시작되는데, 그 창은 rebuild 가 가장 몰리는 시점이라 SCAN
                # 폭풍이 된다 — 롤아웃 완료 후에는 BUDGET_PENDINGIDX_WARMUP=false
                # 로 이 경로 자체를 끈다(R22 r4 N5).
                await redis.set(
                    "budget:pendingidx:since",
                    str(int(time.time())),
                    nx=True,
                )
                return True
            first = float(raw.decode() if isinstance(raw, bytes) else raw)
            # 'nan'/음수 시각은 <ttl 비교가 False 라 웜업이 즉시 끝나
            # 인덱스만 믿고 비인덱스 마커를 놓친다(과소 복구, 14차 리뷰).
            if not math.isfinite(first) or first < 0:
                return True
            return (time.time() - first) < ttl
        except Exception:
            return True  # 불확실하면 보수적으로 SCAN

    @staticmethod
    async def _pending_reservation_sum(redis, pattern: str) -> Decimal:
        """살아있는 예약 마커(budget:pending:*) 값의 합 (키스페이스 SCAN).

        카운터 유실 복원 시 DB 실비에 미정산 예약을 다시 얹기 위한 최선 노력
        조회다 — SCAN 은 best-effort 라, 마커/카운터가 동시에 유실된 경우에는
        0 을 돌려주고 settle 은 마커 부재로 안전하게 no-op 이 된다.
        정상 상태에서는 rebuild lua 가 pendingidx 인덱스로 pending 을 계산해
        이 SCAN 이 돌지 않는다(R22 r2 — 인덱스 웜업 창에서만 폴백).
        """
        total = Decimal("0")
        try:
            async for key in redis.scan_iter(match=pattern, count=200):
                # 이행기 잔재 — 구현이 만든 `:done` 툼스톤은 값이 실비라
                # 라이브 마커로 오인해 합산되면 안 된다(R23 r5 N-1).
                kstr = key.decode() if isinstance(key, bytes) else key
                if kstr.endswith(":done"):
                    continue
                val = await redis.get(key)
                if val is None:
                    continue
                try:
                    # ⚠️ bytes 디코딩 필수 — 클라이언트는 decode_responses=False 라
                    #    get() 이 bytes 를 돌려주고, str(b'1.5')="b'1.5'" 는
                    #    InvalidOperation 으로 조용히 0 합산이 됐다(진행 중
                    #    예약이 재수화/교정에서 전부 누락 → 카운터 얇아짐).
                    d = Decimal(
                        val.decode() if isinstance(val, bytes) else str(val)
                    )
                    # Decimal('nan'/'Infinity') 는 InvalidOperation 을 던지지
                    # 않고 합계를 NaN/Inf 로 오염시킨다 → 웜업 스캔값이
                    # 비유한이 되면 rebuild 의 live 가 0 으로 떨어져 라이브
                    # 예약 전부를 놓친다(13차 리뷰). 1e15 를 넘는 유한값은
                    # Decimal 컨텍스트 Emax 를 터뜨려 합계 전체를 0 으로
                    # 날리는 Overflow 경로라 같은 클래스로 스킵(15차 리뷰 —
                    # 합법 예약은 $1e15 를 절대 넘지 않는다).
                    if (
                        not d.is_finite()
                        or d < 0
                        or d.adjusted() > 15
                    ):
                        continue
                    total += d
                except (InvalidOperation, Overflow):
                    continue
        except Exception:
            logger.exception("pending_reservation_scan_failed", pattern=pattern)
            return Decimal("0")
        return total

    async def _rebuild_counter(
        self,
        redis,
        *,
        usage_key: str,
        resvsum_key: str,
        idx_key: str,
        marker_prefix: str,
        field_prefix: str,
        db_base,
    ) -> bool:
        """budget_rebuild.lua 호출. 트리거가 이미 해소됐으면 False.

        정상 상태에서는 pending 을 Lua 가 pendingidx+마커로 원자 계산한다 —
        Python 이 읽고 eval 하기까지의 창에 들어온 예약도 잡힌다. 인덱스
        웜업 창(롤링 배포·도입 직후 marker_ttl)에만 Python 이 SCAN 한 값을
        넘긴다 — 그 창에는 구버전 파드가 만든 인덱스 없는 마커가 살아
        있을 수 있다(R22 r2 S6).
        """
        pending_arg = ""
        if await self._index_in_warmup(redis):
            pending_arg = str(
                await self._pending_reservation_sum(
                    redis, marker_prefix + field_prefix + "*"
                )
            )
        applied = await redis.eval(
            LuaScriptLoader.get("budget_rebuild"),
            3,
            usage_key,
            resvsum_key,
            idx_key,
            str(db_base),
            marker_prefix,
            field_prefix,
            pending_arg,
        )
        return bool(applied)

    async def check_budget(
        self,
        redis,
        db: AsyncSession | None,
        user_id: str,
        team_id: str,
        period: str,
        client: str | None = None,
        *,
        session_factory=None,
        db_degraded: bool = False,
    ) -> BudgetStatus | None:
        """사용자 예산 확인 (Redis 우선, DB fallback, 마지막으로 알던 값).

        예산 거절은 PermissionError(429). 반환 ``None`` = 정책도 상태도 몰라 유예 창 안에서
        허용(wave 1c, ``budget_degraded`` 모듈 docstring) — 유예가 끝나면
        BudgetBackendUnavailableError(503).
        client 가 'claude-code' 또는 'cowork' 이면 앱별 예산도 추가로 확인한다.

        ``db`` (세션) 또는 ``session_factory`` 중 하나로 DB 에 닿는다. 모든 DB 읽기는
        ``hot_db_timeout_sec`` 데드라인 + 프로세스 DB 브레이커를 따른다(_DbAccess).
        """
        # D-14/§6-1 단계 0: 팀 미배정 유저는 fail-closed — team_id='' 로 만들어진
        # `budget:team:{}` 키 부재가 team_budget_unset 과 구분되도록 별도 코드.
        if not team_id:
            raise PermissionError("no_team_assigned")

        dbx = _DbAccess(db, session_factory, db_degraded=db_degraded)
        deg = _bd.DEGRADED
        if session_factory is not None and not db_degraded:
            self._schedule_policy_refresh(session_factory, user_id, team_id, client, redis=redis)

        from app.config import get_settings

        # Redis 예산 설정 확인 — 전체에 데드라인(budget_redis_timeout_sec). Redis 행/다운에서
        # 요청마다 소켓 타임아웃(2 s + 재시도)을 기다리지 않도록, 실패하면 이 프로세스는
        # 쿨다운 동안 Redis 경로를 건너뛰고 DB 폴백으로 바로 간다.
        if redis is not None and deg.redis_breaker.available():
            # 어느 지점의 Redis 실패든 같은 계약 — DB fallback. 재수화
            # exists() 사전 호출까지 try 안이어야 헬스체커 마킹 전 미드요청
            # 단절이 500 이 아니라 fallback 으로 간다.
            try:
                async with asyncio.timeout(get_settings().budget_redis_timeout_sec):
                    status = await self._check_budget_redis(
                        redis, dbx, user_id, team_id, period, client
                    )
                # Redis 가 답했다 — 공용 브레이커의 half-open 프로브였다면 닫는다(p1-hotpath-redis).
                deg.redis_breaker.record_success()
                return status
            except PermissionError:
                deg.redis_breaker.record_success()  # 거절도 Redis 가 답한 것이다
                raise
            except _PolicyUnknown as e:
                # Redis 는 살아 있고 DB 가 답하지 않는다 — DB 폴백은 같은 DB 라 건너뛴다.
                return self._decide_last_known(user_id, team_id, period, client, cause=str(e))
            except Exception as e:
                logger.exception("redis_budget_check_failed", user_id=user_id)
                if is_redis_infra_error(e):  # 풀 고갈·ResponseError 는 Redis 장애가 아니다
                    deg.redis_breaker.trip(f"budget:{type(e).__name__}")
                # Redis 경로 안에서 실패한 DB 구문(hydrate/복원)이 세션을
                # aborted 상태로 남겼을 수 있다 — 같은 세션으로 가는
                # DB fallback 이 즉시 PendingRollbackError 를 맞지 않게 되돌린다.
                await dbx._rollback(get_settings().hot_db_timeout_sec)
                # Redis 실패 시 DB fallback

        # DB fallback (REDIS_DEGRADED / Redis 경로 실패) — 데드라인 안에서만.
        if dbx.configured:
            try:
                status = await dbx.run(
                    lambda s: self._check_budget_db(s, user_id, team_id, period, client=client),
                    what="budget.db_fallback",
                )
                deg.grace.reset()
                return status
            except BudgetBackendUnavailableError:
                raise
            except PermissionError:
                # 예산 거절도 DB 가 답한 것이다 — 유예 시계 리셋.
                deg.grace.reset()
                raise
            except HotDbUnavailable as e:
                # 인프라 장애만 여기로 온다 — 코드 버그(NULL 필드 TypeError 등)는 _DbAccess 가
                # 그대로 전파해 500 으로 남긴다(재시도 가능한 장애처럼 보이지 않게).
                logger.warning("budget_db_fallback_failed", user_id=user_id, error=str(e))
                cause = str(e)
        else:
            cause = "no redis and no db for the budget check"
        return self._decide_last_known(user_id, team_id, period, client, cause=cause)

    async def _check_budget_redis(
        self,
        redis,
        dbx: _DbAccess,
        user_id: str,
        team_id: str,
        period: str,
        client: str | None,
    ) -> BudgetStatus:
        """Redis 경로 (budget_check.lua). DB 는 캐시 미스·카운터 복원에만, 데드라인 안에서."""
        deg = _bd.DEGRADED
        # Redis Cluster hash tag: {<user_id>} co-locates usage/config on same slot.
        user_key = f"budget:user:{{{user_id}}}:{period}"
        user_config_key = f"budget:config:user:{{{user_id}}}"
        team_key = f"budget:team:{{{team_id}}}:{period}"
        team_config_key = f"budget:config:team:{{{team_id}}}"
        user_gen_key = budget_generation_key("user", user_id)
        team_gen_key = budget_generation_key("team", team_id)
        # 두 설정 키 존재 확인은 서로 독립인 읽기다 — 동시에 보내 왕복 1회(p1-hotpath-redis).
        # 팀 설정 재수화(아래)는 팀 키만 쓰므로 사용자 키 확인을 앞당겨도 결과가 같다. 키마다
        # hash tag 가 달라 cluster 에서는 슬롯이 갈린다 — EXISTS 두 개를 gather 한다.
        team_config_exists, user_config_present = await asyncio.gather(
            redis.exists(team_config_key), redis.exists(user_config_key)
        )

        # TEAM config cold-cache fallback: init SQL / alembic backfill 로 DB에
        # 삽입된 TEAM 예산이 Redis에 없으면 DB에서 조회해 캐시 (admin-api startup
        # warmup 의 안전망).
        if not team_config_exists:
            await self._resolve_missing_config(
                redis, dbx,
                pk=_bd.PolicyCache.team_key(team_id),
                config_key=team_config_key,
                load=lambda s: self._hydrate_team_config_cache(redis, s, team_id),
                what="budget.team_config",
            )

        # P0-③: USER config cold-cache fallback. If admin's best-effort SET of
        # the user-config key (which carries app_clients) was lost, the per-app
        # budget gate below would silently skip → budget bypass. Rehydrate from
        # DB on miss (ensure_config_cached rebuilds app_clients from active
        # per-app BudgetConfig rows) so the gate stays enforced.
        if not user_config_present:
            user_config_present = await self._resolve_missing_config(
                redis, dbx,
                pk=_bd.PolicyCache.user_key(user_id),
                config_key=user_config_key,
                load=lambda s: self.ensure_config_cached(redis, s, user_id),
                what="budget.user_config",
                recheck=True,
                negative_marker=True,
            )

        # Redis 키 없으면 DB에서 복구 후 재캐싱 (LRU 삭제 / failover 대비)
        #
        # ⚠️ 이 경로는 **죽은 코드였다 — fail-OPEN 방향으로.** 쿼리에
        #    `client IS NULL` 이 없어서, 그 (user, period) 에 per-app 행이 **하나만**
        #    있어도 `scalar_one_or_none()` 이 MultipleResultsFound 로 터지고, 아래
        #    `except Exception` 이 그것을 삼켰다. 그러면 user_key 가 복원되지 않은
        #    채로 budget_check.lua 가 돌아 `used=0` 을 읽는다 — config 는 별도 키에서
        #    재수화되므로 `config_present` 는 true 다. 즉 **그 사용자의 월 사용액
        #    전체가 0 으로 리셋되고 전부 통과한다.**
        #
        #    per-app 행은 pub 에서 실제로 만들어진다(admin-api seed_spent 가
        #    client 를 받아 INSERT 한다). 그리고 이 파일의 DB 폴백 경로는 이미 같은
        #    교훈을 배워 `client.is_(None)` 을 걸고 있었다 — 복원 경로만 남겨졌다.
        # 카운터가 없거나(**음수**)면 복원 — 축출된 키 위로 in-flight
        # settle 의 INCRBYFLOAT 델타만 담긴 음수 키가 생기면, 그 키가
        # 존재한다는 이유로 복원이 스킵돼 한도가 그 달 내내 해제됐다.
        # 카운터를 생성한 스크립트가 세운 ``:lost`` 센티넬도 트리거 —
        # 양수 첫 쓰기(reserve/deduct)는 키를 존재·양수로 만들어
        # 존재/부호 검사만으로는 유실을 영구히 못 본다(R22 r1 M1).
        # rebuild.lua 는 플로어 방식이라(cur < db+live 일 때만 SET)
        # 정상 월 첫 쓰기의 센티넬 발화도 no-op 으로 수렴한다.
        _rebuild_needed = False
        _team_vals = None
        if dbx.configured:
            # 같은 {uid} 슬롯이라 MGET 1회로 카운터+센티넬을 묶는다 —
            # 키별 GET/EXISTS 왕복을 요청마다 반복하지 않게(R22 r4 N3).
            # 앱 카운터 단독 유실도 같이 본다 — 유저 총합 키가 멀쩡해도
            # 현재 요청의 client 앱 키가 유실(부재·음수·센티넬)이면 같은
            # 복원 블록을 태워야 per-app 하드캡이 해제되지 않는다
            # (R22 r3 S2). 복원 블록은 진입하면 PER_APP 전체를 순회.
            _probe = [user_key, f"{user_key}:lost"]
            _app_key = (
                f"budget:user:{{{user_id}}}:{client}:{period}"
                if client in PER_APP_BUDGET_CLIENTS
                else None
            )
            if _app_key:
                _probe += [_app_key, f"{_app_key}:lost"]
            # 팀 카운터 판독(아래)도 같이 보낸다 — 사용자 복원은 사용자 키만 쓰므로 팀 값은
            # 같다(왕복 1회 절약, p1-hotpath-redis). 두 MGET 은 각자 한 슬롯이다.
            _vals, _team_vals = await asyncio.gather(
                redis.mget(_probe), redis.mget([team_key, f"{team_key}:lost"])
            )
            _uk = _vals[0]
            _rebuild_needed = (
                _counter_unhealthy(_uk)
                or _vals[1] is not None
            )
            if not _rebuild_needed and _app_key:
                _cv = _vals[2]
                _rebuild_needed = (
                    _counter_unhealthy(_cv)
                    or _vals[3] is not None
                )
        if _rebuild_needed:
            # 다른 파드가 rebuild(DB 읽기) 중이면 이번 요청은 쿼리 없이
            # 진행 — 대량 유실 직후 동시 요청 전원의 DB 조회가 회복을
            # 늦추는 것을 막는다. 정합 자체는 rebuild.lua 의 조건부
            # 트리거가 보장하므로 이 플래그는 순수 부하 억제다 —
            # 30s 락처럼 재축출을 막지 않게 짧게(5s) 잡고, 못 얻으면
            # 센티넬이 남아 다음 요청이 재시도한다(R22 r2 S5).
            if await redis.set(
                f"budget:rebuild-lock:{{{user_id}}}", "1",
                nx=True, ex=5,
            ):
                try:
                    async def _q_user_usage(db):
                        from sqlalchemy import func, select, text

                        # 총합 행과 앱별 행을 **한 번에** 읽는다. 총합은 client IS NULL 이고,
                        # 앱별 행은 각자의 카운터 키로 복원해야 한다(아래).
                        result = await db.execute(
                            text(
                                "SELECT client, used_usd FROM budget.budget_usages "
                                "WHERE scope = 'USER' AND scope_id = :uid AND period = :period"
                            ),
                            {"uid": user_id, "period": period},
                        )
                        rows = result.all()
                        by_client = {r[0]: r[1] for r in rows}
                        total_row = by_client.get(None)
                        if total_row is not None:
                            return by_client, total_row

                        # budget_usages 에 총합 행이 없으면 usage_logs 에서 SUM.
                        from app.models.usage import UsageRecord

                        # period 는 리포팅 타임존 월 — [월초, 다음 월초) 범위 조건으로 건다.
                        # to_char(timezone(...)) 비교는 같은 월 경계지만 인덱스를 못 타서
                        # 핫패스 데드라인(hot_db_timeout_sec) 안에 끝나지 않는다(1c).
                        _start, _end = _period_bounds(period)
                        # 청구 총액 = 모델 + 웹 검색(DECISION 2) — budget_usages 와 같은 값.
                        stmt2 = select(func.coalesce(func.sum(
                            UsageRecord.cost_usd
                            + func.coalesce(UsageRecord.web_search_cost_usd, 0)), 0)).where(
                            UsageRecord.user_id == user_id,
                            UsageRecord.requested_at >= _start,
                            UsageRecord.requested_at < _end,
                        )
                        result2 = await db.execute(stmt2)
                        return by_client, result2.scalar_one()

                    by_client, used_from_db = await dbx.run(
                        _q_user_usage, what="budget.user_rebuild"
                    )

                    # ⚠️ db=0 이라도 항상 rebuild 를 호출한다 — 센티넬을
                    #    해제해야 다음 요청이 DB 조회를 반복하지 않는다
                    #    (무가격 모델 유저가 45 일간 매 요청 SUM 을
                    #    도는 결함, R22 r2 S4). rebuild.lua 는 플로어라
                    #    db=0 이면 보통 no-op 이고 센티넬만 정리된다.
                    applied = await self._rebuild_counter(
                        redis,
                        usage_key=user_key,
                        resvsum_key=(
                            f"budget:resvsum:user:{{{user_id}}}:{period}"
                        ),
                        idx_key=f"budget:pendingidx:user:{{{user_id}}}",
                        marker_prefix=(
                            f"budget:pending:user:{{{user_id}}}:"
                        ),
                        field_prefix="",
                        db_base=Decimal(str(used_from_db)),
                    )
                    if applied:
                        logger.info(
                            "budget_counter_restored",
                            user_id=user_id,
                            period=period,
                            used=str(used_from_db),
                        )

                    # ── 앱별 카운터도 복원한다 ──
                    #
                    # ⚠️ 예전에는 총합 키만 복원했다. 그래서 Redis 데이터 유실/failover
                    #    후 **소진된 앱별 예산이 조용히 0 으로 되돌아갔다** — 그 앱의
                    #    한도가 그 달 내내 사실상 없어진다.
                    #    이미 존재하는 키는 건드리지 않는다(진행 중인 카운트를 덮어쓰면
                    #    그 사이의 사용량을 잃는다). DB 행이 없어도 센티넬이 선
                    #    앱 키는 복원해 센티넬을 해제한다 — PER_APP_BUDGET_CLIENTS
                    #    전수와 by_client 의 합집합을 본다(R22 r2 S4).
                    for client_name in sorted(
                        set(PER_APP_BUDGET_CLIENTS)
                        | {c for c in by_client if c}
                    ):
                        used = by_client.get(client_name) or 0
                        app_key = f"budget:user:{{{user_id}}}:{client_name}:{period}"
                        _ak = await redis.get(app_key)
                        if (
                            # 비수치 카운터('abc')도 rebuild 대상 —
                            # float() ValueError 로 루프가 죽으면
                            # 뒤 정렬 앱들이 매 요청 rebuild 에서
                            # 굶는다(14차 리뷰). Lua 가 fin() 으로
                            # 치유한다.
                            not _counter_unhealthy(_ak)
                            # :lost 센티넬 — 양수 첫 쓰기로 위장된
                            # 유실도 복원한다(R22 r1 M1).
                            and not await redis.exists(f"{app_key}:lost")
                        ):
                            continue
                        applied = await self._rebuild_counter(
                            redis,
                            usage_key=app_key,
                            resvsum_key=(
                                f"budget:resvsum:user:{{{user_id}}}:"
                                f"{client_name}:{period}"
                            ),
                            idx_key=(
                                f"budget:pendingidx:client:{{{user_id}}}"
                            ),
                            marker_prefix=(
                                f"budget:pending:client:{{{user_id}}}:"
                            ),
                            field_prefix=f"{client_name}:",
                            db_base=Decimal(str(used)),
                        )
                        if applied:
                            logger.info(
                                "budget_app_counter_restored",
                                user_id=user_id,
                                client=client_name,
                                period=period,
                                used=str(used),
                            )
                except HotDbUnavailable as e:
                    # DB 가 답하지 않는다 — 복원을 건너뛰고 Redis 카운터 값으로 판정한다.
                    # :lost 센티넬은 남아 DB 복구 후 다음 요청이 복원한다.
                    deg.record(_bd.R_REBUILD_SKIPPED, scope="user", error=str(e))
                except Exception:
                    logger.exception("budget_counter_restore_failed", user_id=user_id)
                    # 실패한 구문은 트랜잭션을 aborted 상태로 남긴다 — 같은
                    # 세션의 뒤 쿼리(팀 복원·eval 사전 조회)가 전부
                    # PendingRollbackError 로 터지지 않게 되돌린다.
                    await dbx._rollback(1.0)

        # TEAM 사용 카운터도 복원한다 — 위가 USER/앱만 복원하고 팀은 놔두면,
        # 카운터 유실(축출/failover) 뒤 budget_check.lua 가 used=0 을 읽어
        # 팀 하드캡이 그 달 내내 사실상 해제된다(E2E S2-1). 사용자와 같은
        # 규칙: 이미 있는 키는 건드리지 않고, in-flight 예약 마커 합을 얹는다.
        if _team_vals is None:
            _team_vals = await redis.mget([team_key, f"{team_key}:lost"])
        _tk, _tk_lost = _team_vals
        if dbx.configured and (
            _counter_unhealthy(_tk)
            or _tk_lost is not None
        ):
            # user 경로와 같은 inflight 플래그 — 정합은 rebuild.lua 의
            # 조건부 트리거가 보장, 여기선 DB 조회만 억제(5s).
            if await redis.set(
                f"budget:rebuild-lock:team:{{{team_id}}}", "1",
                nx=True, ex=5,
            ):
                try:
                    async def _q_team_usage(db):
                        from sqlalchemy import text as _t

                        result = await db.execute(
                            _t(
                                "SELECT used_usd FROM budget.budget_usages "
                                "WHERE scope = 'TEAM' AND scope_id = :tid "
                                "AND period = :period AND client IS NULL"
                            ),
                            {"tid": team_id, "period": period},
                        )
                        used = result.scalar_one_or_none()
                        if used is not None:
                            return used
                        from sqlalchemy import func as _f, select as _s

                        from app.models.usage import UsageRecord

                        # user 경로와 같다 — 리포팅 타임존 월, 인덱스를 타는 범위 조건.
                        _start, _end = _period_bounds(period)
                        return (
                            await db.execute(
                                _s(_f.coalesce(_f.sum(
                                    UsageRecord.cost_usd
                                    + _f.coalesce(UsageRecord.web_search_cost_usd, 0)), 0)).where(
                                    UsageRecord.team_id == team_id,
                                    UsageRecord.requested_at >= _start,
                                    UsageRecord.requested_at < _end,
                                )
                            )
                        ).scalar_one()

                    team_used = await dbx.run(_q_team_usage, what="budget.team_rebuild")
                    # db=0 여도 항상 rebuild — 센티넬 해제가 목적의 일부
                    # (S4: db=0 에서 영구 재트리거 방지).
                    applied = await self._rebuild_counter(
                        redis,
                        usage_key=team_key,
                        resvsum_key=(
                            f"budget:resvsum:team:{{{team_id}}}:{period}"
                        ),
                        idx_key=f"budget:pendingidx:team:{{{team_id}}}",
                        marker_prefix=(
                            f"budget:pending:team:{{{team_id}}}:"
                        ),
                        field_prefix="",
                        db_base=Decimal(str(team_used)),
                    )
                    if applied:
                        logger.info(
                            "budget_team_counter_restored",
                            team_id=team_id,
                            period=period,
                            used=str(team_used),
                        )
                except HotDbUnavailable as e:
                    deg.record(_bd.R_REBUILD_SKIPPED, scope="team", error=str(e))
                except Exception:
                    logger.exception("budget_team_counter_restore_failed", team_id=team_id)
                    await dbx._rollback(1.0)

        # Redis Cluster CROSSSLOT 대응: USER/TEAM 키는 hash tag 가 달라 slot 이
        # 서로 다르므로 단일 Lua 호출에 묶을 수 없다. scope 별로 2번 호출하고
        # Python 에서 결과를 합친다. Lua 내부 체크는 여전히 각 scope 원자적.
        script = LuaScriptLoader.get("budget_check")

        # §6-1 단계 1: TEAM 설정 존재 확인이 USER 평가보다 먼저다.
        # user EVAL 을 먼저 돌리면 D-유저 차단 + T-미설정 조합에서
        # user_budget_exceeded 가 team_budget_unset 을 이겨 DB 폴백과
        # 에러 코드가 갈린다. eval 순서만 바꾸고 block 판정은
        # §6-1 순서(1 unset → 2 user → 3 team)대로 적용한다.
        # 개인 config 가 없으면 D-3 합성용 팀 config GET(아래)도 팀 EVAL 과 같이 보낸다 — 서로
        # 독립인 읽기라 왕복 1회 절약(p1-hotpath-redis). 판정 순서와 오류 처리는 예전 그대로:
        # 팀 EVAL 결과(오류·미설정 거절)가 먼저, GET 오류는 그 다음에 드러난다.
        if user_config_present:
            team_raw = await redis.eval(
                script, 3, team_key, team_config_key, team_gen_key, "team", ""
            )
            team_cfg_res = None
        else:
            team_raw, team_cfg_res = await asyncio.gather(
                redis.eval(script, 3, team_key, team_config_key, team_gen_key, "team", ""),
                redis.get(team_config_key),
                return_exceptions=True,
            )
            for _r in (team_raw, team_cfg_res):
                if isinstance(_r, asyncio.CancelledError):
                    raise _r
            if isinstance(team_raw, BaseException):
                raise team_raw
        team_result = json.loads(team_raw)
        team_revalidated = False
        if team_result.get("config_stale"):
            # 캐시는 있지만 generation fence 와 어긋난다 — 부재/구정책으로 판정하지
            # 않고 authoritative DB 에서 한 번만 재수화한 뒤 같은 eval 을 다시 돌린다.
            await self._resolve_missing_config(
                redis, dbx,
                pk=_bd.PolicyCache.team_key(team_id),
                config_key=team_config_key,
                load=lambda s: self._hydrate_team_config_cache(redis, s, team_id),
                what="budget.team_config",
            )
            team_revalidated = True
            team_result = json.loads(await redis.eval(
                script, 3, team_key, team_config_key, team_gen_key, "team", ""
            ))
            if team_result.get("config_stale"):
                raise _PolicyUnknown("team config generation conflict")
        elif (
            not team_result.get("config_present") and team_config_exists
            and await _generation_has_moved(redis, team_gen_key)
        ):
            # eval 직전엔 있던 키가 eval 시점에 없다 — invalidation gap 일 수 있다.
            # genuinely absent 와 구분하기 위해 DB 재검증을 한 번만 거친 뒤 재판정한다.
            await self._resolve_missing_config(
                redis, dbx,
                pk=_bd.PolicyCache.team_key(team_id),
                config_key=team_config_key,
                load=lambda s: self._hydrate_team_config_cache(redis, s, team_id),
                what="budget.team_config",
            )
            team_revalidated = True
            team_result = json.loads(await redis.eval(
                script, 3, team_key, team_config_key, team_gen_key, "team", ""
            ))
        # 마지막 판정 상태 — Redis·DB 가 둘 다 답하지 못할 때 이 값으로 다시 판정한다(1c).
        self._remember("team", (team_id,), period, team_result)

        # TEAM config 미설정 → deny (C-1 정책)
        if not team_result.get("config_present"):
            raise PermissionError("team_budget_unset")

        # D-3: 개인 config 가 없고 팀 기본 cap D 가 있으면, D 를 합성
        # config 로 user EVAL 에 넘긴다 (cap_u = A_u ?? D). 팀 키는 다른
        # slot 이라 Lua 안에서 읽지 못하므로 plain GET 으로 미리 읽어
        # ARGV 로 주입한다 — D 유저의 policy/thresholds 는 팀 것을 따른다.
        user_fallback = ""
        if not user_config_present:
            if team_revalidated:
                # fallback refresh 는 자기 DB 조회로 다시 쓴 팀 설정을 사용한다 —
                # stale 응답을 고치기 전에 미리 읽어 둔 옛 team_cfg_res 를 재사용하지 않는다.
                team_cfg_res = await redis.get(team_config_key)
            if isinstance(team_cfg_res, BaseException):
                raise team_cfg_res
            team_cfg_raw = team_cfg_res
            if team_cfg_raw:
                try:
                    team_cfg = json.loads(
                        team_cfg_raw.decode()
                        if isinstance(team_cfg_raw, bytes)
                        else team_cfg_raw
                    )
                except ValueError:
                    # 형제 사이트(cost_recorder/reserve)와 같은 가드 —
                    # 깨진 JSON 은 D-3 합성 없이 진행하는 게 폴백 전체보다
                    # 낫다(12차 리뷰).
                    team_cfg = None
                if not isinstance(team_cfg, dict):
                    # reserve 경로(:918)와 같은 가드 — 비객체 캐시
                    # ('"5"' 등)는 .get 이 AttributeError 로 죽는다.
                    team_cfg = None
                d_cap = (
                    team_cfg.get("default_user_cap_usd")
                    if team_cfg else None
                )
                if d_cap is not None:
                    # 캐시된 팀 config 에 thresholds 키가 없는 구버전 엔트리
                    # 대비 폴백 — 키가 있으면 [](의도된 알림 끔)도 유효한
                    # 설정이라 or 로 기본값을 쓰면 되살아난다
                    # (_row_thresholds 주석, 8차 리뷰). null 도 기본값으로
                    # — JSON null 은 Lua 에서 cjson.null(truthy)이라
                    # ipairs(thresholds) 가 eval 실패한다(9차 리뷰).
                    d_thresholds = (
                        team_cfg["thresholds"]
                        if team_cfg.get("thresholds") is not None
                        else list(DEFAULT_THRESHOLDS)
                    )
                    user_fallback = json.dumps({
                        "limit_usd": str(d_cap),
                        "policy": team_cfg.get("policy", "hard_block"),
                        "soft_limit_pct": team_cfg.get("soft_limit_pct")
                        or DEFAULT_SOFT_LIMIT_PCT,
                        "throttle_rpm_pct": team_cfg.get("throttle_rpm_pct")
                        or DEFAULT_THROTTLE_RPM_PCT,
                        "thresholds": d_thresholds,
                    })

        # §6-1 단계 2: USER (A_u 또는 D)
        user_raw = await redis.eval(
            script, 3, user_key, user_config_key, user_gen_key, "user", user_fallback
        )
        user_result = json.loads(user_raw)
        if user_result.get("config_stale"):
            await self._resolve_missing_config(
                redis, dbx,
                pk=_bd.PolicyCache.user_key(user_id),
                config_key=user_config_key,
                load=lambda s: self.ensure_config_cached(
                    redis, s, user_id, force=True
                ),
                what="budget.user_config",
                negative_marker=True,
            )
            user_result = json.loads(await redis.eval(
                script, 3, user_key, user_config_key, user_gen_key,
                "user", user_fallback,
            ))
            if user_result.get("config_stale"):
                raise _PolicyUnknown("user config generation conflict")
        elif (
            not user_result.get("config_present") and user_config_present
            and await _generation_has_moved(redis, user_gen_key)
        ):
            # 존재 확인과 eval 사이의 invalidation gap — 부재 표지로 이미 증명된
            # 경우가 아니므로 force 재수화 한 번으로 현재 DB 스냅샷을 확인한다.
            await self._resolve_missing_config(
                redis, dbx,
                pk=_bd.PolicyCache.user_key(user_id),
                config_key=user_config_key,
                load=lambda s: self.ensure_config_cached(
                    redis, s, user_id, force=True
                ),
                what="budget.user_config",
                negative_marker=True,
            )
            user_result = json.loads(await redis.eval(
                script, 3, user_key, user_config_key, user_gen_key,
                "user", user_fallback,
            ))
            if user_result.get("config_stale"):
                raise _PolicyUnknown("user config generation conflict")
        self._remember("user", (user_id,), period, user_result, personal=bool(user_config_present))

        # USER config 미설정(+D 미설정) → pass-through (Q 정책)
        if user_result.get("config_present") and not user_result["allowed"]:
            raise PermissionError(user_result.get("reason", "user_budget_exceeded"))

        # §6-1 단계 3: TEAM 한도 — unset 은 위에서 이미 걸렀다.
        if not team_result["allowed"]:
            raise PermissionError(team_result.get("reason", "team_budget_exceeded"))

        # 앱(client) 예산 확인 — 'claude-code' / 'cowork' 이고, USER config 에
        # 이 client 가 app_clients 로 등록된 경우에만 추가 eval (free gate).
        # USER check 결과가 이미 config.app_clients 를 echo 하므로 추가 RTT 없이
        # 게이팅 — 앱 예산 없는 유저는 3번째 eval 자체를 건너뛴다.
        # 불변식(P0-③ review): per-app 예산은 USER 총예산의 하위 서브-리밋이므로
        # 항상 부모 USER 예산이 존재한다(admin-api 가 부모 없는 per-app 생성 거부).
        # → app_clients 게이트는 부모 config 가 있다는 전제에서 신뢰 가능.
        #
        # ⚠️ `app_clients` 는 리스트 또는 **빈 dict** 로 올 수 있다. admin-api 는 이
        #    필드를 Lua 로 병합해 쓰는데(app_clients 클로버를 막기 위해),
        #    Redis 의 cjson 에는 빈 배열 개념이 없어 `[]` 가 `{}` 로 인코딩된다
        #    (실측: redis 7.4, `cjson.empty_array` 미지원). 둘 다 "활성 per-app
        #    예산이 없다" 는 같은 뜻이므로 같게 다뤄야 한다.
        #
        #    `isinstance(list)` 만 보면 빈 dict 가 "타입이 틀렸다" 로 떨어져,
        #    아래 per-app 분기 전체(콜드 캐시 재수화 안전망 포함)를 건너뛴다.
        #    지금은 결과가 같지만(둘 다 per-app 예산 0건), 그 동등성이 우연이라
        #    미래의 독자가 `{}` 를 "알 수 없음" 으로 오독할 수 있다. 여기서 한 번
        #    정규화해 그 여지를 없앤다.
        user_app_clients = _as_client_list(user_result.get("app_clients"))
        client_result = None
        # 개인 config 가 없는 유저(D 합성 포함)는 app_clients 게이트를
        # 신뢰할 수 없다 — 불변식(P0-③) 이전의 고아 per-app 행이 남아
        # 있으면 DB 폴백은 걸고 Redis 경로는 건너뛰어 판정이 갈린다.
        # 이 경우엔 per-app 키를 직접 eval 해 두 경로를 일치시킨다.
        if client in PER_APP_BUDGET_CLIENTS and (
            client in user_app_clients or not user_config_present
        ):
            client_key = f"budget:user:{{{user_id}}}:{client}:{period}"
            client_config_key = f"budget:config:user:{{{user_id}}}:{client}"
            # P0-③: per-app config cold-cache fallback. If admin's
            # best-effort SET of this key was lost, the Lua would see
            # config_present=false → pass-through (bypass). Rehydrate from
            # DB on miss so the per-app limit stays enforced.
            client_config_exists = bool(await redis.exists(client_config_key))
            if not client_config_exists:
                await self._resolve_missing_config(
                    redis, dbx,
                    pk=_bd.PolicyCache.client_key(user_id, client),
                    config_key=client_config_key,
                    load=lambda s: self._hydrate_client_config_cache(
                        redis, s, user_id, client
                    ),
                    what="budget.client_config",
                    negative_marker=True,
                )
            client_raw = await redis.eval(
                script, 3, client_key, client_config_key, user_gen_key, "client", ""
            )
            client_result = json.loads(client_raw)
            if client_result.get("config_stale"):
                await self._resolve_missing_config(
                    redis, dbx,
                    pk=_bd.PolicyCache.client_key(user_id, client),
                    config_key=client_config_key,
                    load=lambda s: self._hydrate_client_config_cache(
                        redis, s, user_id, client
                    ),
                    what="budget.client_config",
                    negative_marker=True,
                )
                client_result = json.loads(await redis.eval(
                    script, 3, client_key, client_config_key, user_gen_key,
                    "client", "",
                ))
                if client_result.get("config_stale"):
                    raise _PolicyUnknown("client config generation conflict")
            elif (
                not client_result.get("config_present") and client_config_exists
                and await _generation_has_moved(redis, user_gen_key)
            ):
                await self._resolve_missing_config(
                    redis, dbx,
                    pk=_bd.PolicyCache.client_key(user_id, client),
                    config_key=client_config_key,
                    load=lambda s: self._hydrate_client_config_cache(
                        redis, s, user_id, client
                    ),
                    what="budget.client_config",
                    negative_marker=True,
                )
                client_result = json.loads(await redis.eval(
                    script, 3, client_key, client_config_key, user_gen_key,
                    "client", "",
                ))
                if client_result.get("config_stale"):
                    raise _PolicyUnknown("client config generation conflict")
            self._remember("client", (user_id, client), period, client_result)
            if client_result.get("config_present") and not client_result["allowed"]:
                raise PermissionError(
                    client_result.get("reason", "client_budget_exceeded")
                )

        # §6-3/§6-5: 평가된 계층 전부를 조합 — remaining 은 "차단까지의
        # 잔여" 최솟값, 경고·throttle 은 계층별로 모은다.
        tiers: list[tuple[str, dict]] = []
        if user_result.get("config_present"):
            tiers.append(("user", user_result))
        tiers.append(("team", team_result))
        if client_result is not None and client_result.get("config_present"):
            tiers.append(("client", client_result))
        return _build_status(tiers, team_result)

    # ── wave 1c: 열화 모드 (마지막으로 알던 값) ─────────────────────────────────

    async def _resolve_missing_config(
        self,
        redis,
        dbx: _DbAccess,
        *,
        pk: tuple,
        config_key: str,
        load,
        what: str,
        recheck: bool = False,
        negative_marker: bool = False,
    ) -> bool:
        """Redis 설정 키가 없을 때 — 데드라인 걸린 DB 로 채우고, DB 가 답하지 않을 때만
        마지막으로 알던 정책을 쓴다.

        반환: ``recheck`` 면 처리 후 Redis 에 키가 있는지(개인 설정 존재 판정용), 아니면 False.

        - DB 경로 자체가 없는 호출(테스트/레거시): 예전처럼 아무것도 하지 않는다.
        - DB 가 닿으면 **항상** DB 를 읽는다(예전 동작 그대로). admin-api 는 이 키들을 DEL 만
          하고(H3, ``core/budget_cache.py``) 미스 때마다 게이트웨이가 DB 에서 다시 도출한다는
          계약에 기대므로, 프로세스 캐시의 "행 없음" 으로 DB 를 건너뛰면 방금 만든 개인/앱
          예산이 캐시 수명 동안 적용되지 않는다(fail-open).
        - DB 가 답하지 않으면(데드라인·오류·브레이커·DB_DEGRADED) 프로세스 캐시 값을
          ``budget_stale_max_seconds`` 까지 쓴다. 설정이면 Redis 에 짧은 TTL 로 다시 써서
          reserve 경로도 같은 설정을 보게 하고, "행 없음" 이면 설정 없이 진행한다. 캐시가
          모르면 Redis 표지를 보고, 그것도 없으면 ``_PolicyUnknown``(→ 마지막 상태 → 유예 창).
        - ``negative_marker`` (사용자·앱 설정): DB 가 "행 없음" 이라고 답하면 Redis 에
          ``{config_key}:none`` 표지를 ``_NEGATIVE_MARKER_TTL`` 동안 남기고, 행이 있으면 지운다.
          프로세스 캐시는 워커·파드마다 따로라, 이 프로세스가 처음 보는 사용자도 DB 장애 중
          유예 창이 아니라 "개인/앱 예산 없음" 으로 판정하게 한다. 표지는 DB 가 답하지 않을
          때만 읽는다.
        """
        if not dbx.configured:
            return False
        deg = _bd.DEGRADED
        marker_key = f"{config_key}:none"
        # Generation conflict 는 인프라 실패도 진짜 부재도 아니다 — fence 를
        # 새로 샘플해 한 번만 다시 읽는다(bounded retry). 반복 충돌이면 알던 값으로
        # 진행하지 않고 기존 backend-unavailable/유예 경로로 보낸다.
        loaded = False
        db_error = None
        for attempt in range(2):
            try:
                await dbx.run(load, what=what)
                loaded = True
                break
            except _PolicyConflict as conflict:
                if attempt == 1:
                    raise _PolicyUnknown(f"{what}: repeated generation conflict") from conflict
                continue
            except HotDbUnavailable as e:
                db_error = e
                break
        if db_error is not None:
            e = db_error
            snap = deg.policy.stale(pk)
            if snap is not None:
                # 알던 positive/ABSENT 스냅샷은 그것을 읽을 때의 generation 과
                # 현재 fence 가 같을 때만 받는다. invalidation 이 관측됐으면
                # generic grace/missing-scope fallback 보다 먼저 충돌로 처리한다.
                snap_gen = deg.policy.generation(pk)
                if snap_gen is not None:
                    cur = await _sample_generation(redis, _generation_key_for_policy(pk))
                    if cur != snap_gen:
                        raise _PolicyUnknown(
                            f"{what}: known generation changed"
                        ) from e
            if snap is _bd.ABSENT:
                return False
            if snap is None:
                if negative_marker:
                    # DB 장애 중 읽는 부재 표지도 현재 generation 으로 증명된
                    # 것만 받는다 — invalidation 이후의 stale 표지를 '정말 없음'
                    # 으로 오독하지 않는다.
                    cur_raw, marker_raw = await redis.mget(
                        [_generation_key_for_policy(pk), marker_key]
                    )
                    cur = _redis_text(cur_raw) or "0"
                    marker_txt = _redis_text(marker_raw)
                    marker = None
                    if marker_txt:
                        try:
                            marker = json.loads(marker_txt)
                        except (TypeError, ValueError):
                            marker = None
                    if isinstance(marker, dict) and str(marker.get("_gen", "")) == cur:
                        return False
                    if marker is None and marker_txt and cur == "0":
                        return False  # legacy plain marker before the first generation
                raise _PolicyUnknown(f"{what}: {e}") from e
            from app.config import get_settings

            deg.record(_bd.R_STALE_POLICY, what=what, error=str(e),
                       age_sec=round(deg.policy.cache.age(pk) or 0.0, 1))
            snap_gen = deg.policy.generation(pk) or "0"
            published = await _publish_config_fenced(
                redis, config_key, _generation_key_for_policy(pk), snap_gen,
                snap, ttl=get_settings().budget_degraded_config_ttl_sec,
                negative_key=marker_key if negative_marker else None,
            )
            if not published:
                raise _PolicyUnknown(f"{what}: stale republication conflict") from e
            return True
        if not loaded:
            raise _PolicyUnknown(f"{what}: generation conflict")
        deg.grace.reset()
        # positive/negative 표지 쓰기는 hydration 함수가 fence CAS 로 이미 수행했다.
        if recheck:
            return bool(await redis.exists(config_key))
        return False

    def _remember(self, scope: str, ids: tuple, period: str, tier: dict, *,
                  personal: bool | None = None) -> None:
        """계층 판정 결과(Lua 결과 또는 DB 폴백 dict)를 마지막 상태로 남긴다."""
        if not isinstance(tier, dict):
            return
        d = dict(tier)
        if personal is not None:
            d["_personal"] = personal
        _bd.DEGRADED.known.put((scope, *ids, period), d)

    def _decide_last_known(
        self,
        user_id: str,
        team_id: str,
        period: str,
        client: str | None,
        *,
        cause: str,
    ) -> BudgetStatus | None:
        """Redis·DB 가 둘 다 답하지 못했다 — 마지막으로 알던 계층 상태로 판정한다.

        판정 순서는 §6-1 과 같다(팀 미설정 → 사용자 → 팀 → 앱). 알던 차단은 그대로 429.
        필요한 계층 중 하나라도 모르면(그리고 아는 계층이 차단하지 않으면) 유예 창:
        창 안이면 ``None``(허용), 끝났으면 503.
        """
        deg = _bd.DEGRADED
        team = deg.known.get(("team", team_id, period))
        user = deg.known.get(("user", user_id, period))
        need_client = client in PER_APP_BUDGET_CLIENTS and (
            user is None
            or not user.get("_personal")
            or client in _as_client_list(user.get("app_clients"))
        )
        cl = deg.known.get(("client", user_id, client, period)) if need_client else None

        def _block(name: str, d: dict | None) -> str | None:
            if not d or not d.get("config_present"):
                return None
            try:
                limit = Decimal(str(d.get("limit_usd", 0)))
                used = Decimal(str(d.get("used_usd", 0)))
                if not limit.is_finite() or not used.is_finite():
                    return f"{name}_budget_exceeded"
                policy = BudgetPolicy(str(d.get("policy", "hard_block")).lower())
                raw_t = d.get("thresholds")
                thresholds = (
                    [int(v) for v in raw_t if v is not None] if isinstance(raw_t, list) else None
                )
            except (InvalidOperation, ValueError, TypeError):
                # 판정 불가한 기억값은 차단으로 수렴(_check_budget_db 의 비유한 행값과 같은 규칙).
                return f"{name}_budget_exceeded"
            suffix, _sw, _ta = _evaluate_layer(used, limit, policy, thresholds)
            return f"{name}_{suffix}" if suffix else None

        reason = None
        if team is not None and not team.get("config_present"):
            reason = "team_budget_unset"
        reason = reason or _block("user", user) or _block("team", team) or _block("client", cl)
        if reason:
            deg.record(_bd.R_LAST_KNOWN_BLOCK, reason_code=reason, cause=cause)
            raise PermissionError(reason)

        if team is None or user is None or (need_client and cl is None):
            ok, elapsed = deg.grace.admit()
            fields = dict(user_id=user_id, team_id=team_id, client=client, cause=cause,
                          grace_elapsed_sec=round(elapsed, 1),
                          grace_sec=deg.grace.seconds,
                          known={"team": team is not None, "user": user is not None,
                                 "client": (cl is not None) if need_client else None})
            if ok:
                deg.record(_bd.R_GRACE_ALLOW, always_log=True, **fields)
                return None
            deg.record(_bd.R_GRACE_EXPIRED, always_log=True, **fields)
            raise BudgetBackendUnavailableError(
                "budget check unavailable: no known budget state and the grace window expired"
            )

        tiers: list[tuple[str, dict]] = []
        if user.get("config_present"):
            tiers.append(("user", user))
        tiers.append(("team", team))
        if cl is not None and cl.get("config_present"):
            tiers.append(("client", cl))
        deg.record(_bd.R_LAST_KNOWN_ALLOW, cause=cause)
        return _build_status(tiers, team)

    def _schedule_policy_refresh(self, session_factory, user_id: str, team_id: str,
                                 client: str | None = None, *, redis=None) -> None:
        """정책 캐시가 신선하지 않으면 백그라운드로 다시 읽는다 (키당 single-flight).

        사용자 로더는 총예산과 per-app 설정을 한 번에 읽으므로, 이 요청의 앱 설정만 신선하지
        않아도 사용자 로더를 돌린다.
        """
        deg = _bd.DEGRADED
        if not DB_BREAKER.available():
            return
        user_pk = _bd.PolicyCache.user_key(user_id)
        user_stale = deg.policy.needs_refresh(user_pk) or (
            client in PER_APP_BUDGET_CLIENTS
            and deg.policy.needs_refresh(_bd.PolicyCache.client_key(user_id, client))
        )
        for pk, loader, stale in (
            (_bd.PolicyCache.team_key(team_id), self._load_team_policy, None),
            (user_pk, self._load_user_policy, user_stale),
        ):
            if stale is None:
                stale = deg.policy.needs_refresh(pk)
            if not stale or not deg.refresh_allowed(pk):
                continue
            ident = pk[1]

            async def _job(pk=pk, loader=loader, ident=ident):
                from app.config import get_settings

                if not DB_BREAKER.available():
                    _bd.DEGRADED.refresh_failed(pk)
                    return
                try:
                    async with asyncio.timeout(get_settings().budget_policy_refresh_timeout_sec):
                        async with session_factory() as s:
                            await loader(s, ident, redis=redis)
                    _bd.DEGRADED.grace.reset()
                except (TimeoutError, SQLAlchemyError, OSError) as e:
                    _bd.DEGRADED.refresh_failed(pk)
                    logger.info("budget_policy_refresh_failed", key=":".join(pk),
                                error=type(e).__name__)
                    return
                if redis is not None and pk[0] == "user":
                    await self._write_absence_markers(redis, ident)

            _bd.spawn_refresh(pk, _job)

    async def _write_absence_markers(self, redis, user_id: str) -> None:
        """백그라운드 재조회가 "행 없음" 으로 확인한 사용자/앱 설정의 Redis 표지를 갱신한다.

        요청 경로는 Redis 설정 키가 없을 때만 DB 를 읽어 표지를 쓰므로, 한 프로세스가 이미
        아는 앱 설정의 표지는 다른 워커가 처음 볼 때까지 비어 있을 수 있다 — 여기서 채운다.
        best-effort: Redis 오류는 무시한다(다음 재조회가 다시 쓴다).
        """
        pc = _bd.DEGRADED.policy
        keys = [(pc.user_key(user_id), f"budget:config:user:{{{user_id}}}:none")] + [
            (pc.client_key(user_id, c), f"budget:config:user:{{{user_id}}}:{c}:none")
            for c in PER_APP_BUDGET_CLIENTS
        ]
        try:
            for pk, marker in keys:
                if pc.fresh(pk) is _bd.ABSENT:
                    generation = pc.generation(pk)
                    if generation is not None:
                        config_key = marker[: -len(":none")]
                        await _publish_absence_fenced(
                            redis, marker,
                            budget_generation_key("user", user_id),
                            generation, config_key,
                        )
                elif pc.fresh(pk) is not None:
                    await redis.delete(marker)
        except Exception as e:
            logger.info("budget_absence_marker_write_failed", error=type(e).__name__)

    async def _load_team_policy(self, db: AsyncSession, team_id: str, *, redis=None) -> None:
        """백그라운드 재조회 — TEAM 행 → 정책 캐시 (Redis 는 건드리지 않는다)."""
        generation = None
        if redis is not None:
            generation = await _sample_generation(
                redis, budget_generation_key("team", team_id)
            )
        result = await db.execute(
            select(BudgetConfig)
            .where(BudgetConfig.scope == BudgetScope.TEAM)
            .where(BudgetConfig.scope_id == team_id)
            .where(BudgetConfig.is_active == True)  # noqa: E712
            .limit(1)
        )
        # fallback refresh 는 자기 쿼리 결과만 쓰고, 그 결과를 샘플한 generation 과
        # 함께 보관한다 — 이후 fence 이동이 관측되면 stale 로 받지 않는다.
        _put_team_policy(team_id, result.scalar_one_or_none(), generation=generation)

    async def _load_user_policy(self, db: AsyncSession, user_id: str, *, redis=None) -> None:
        """백그라운드 재조회 — USER 총예산 + per-app + app-group 행 → 정책 캐시."""
        generation = None
        if redis is not None:
            generation = await _sample_generation(
                redis, budget_generation_key("user", user_id)
            )
        result = await db.execute(
            select(BudgetConfig)
            .where(BudgetConfig.scope == BudgetScope.USER)
            .where(BudgetConfig.scope_id == user_id)
            .where(BudgetConfig.is_active == True)  # noqa: E712
        )
        group_result = await db.execute(
            select(UserAppGroupBudget)
            .where(UserAppGroupBudget.user_id == user_id)
            .where(UserAppGroupBudget.app_group.in_(APP_GROUP_CLIENTS))
        )
        groups = {
            APP_CLIENT_BY_GROUP[r.app_group]: r
            for r in group_result.scalars().all()
            if getattr(r, "app_group", None) in APP_CLIENT_BY_GROUP
        }
        _put_user_policy(user_id, list(result.scalars().all()), groups, generation=generation)

    @staticmethod
    async def preload_policies(db: AsyncSession, user_ids: list[str], team_ids: list[str],
                               *, chunk: int = 1000) -> int:
        """기동 시 사전 적재(wave 1e) — 사용자·팀 예산 정책을 IN 목록 일괄 조회로 정책 캐시에.

        ``_load_user_policy`` / ``_load_team_policy`` 와 같은 값을 넣는다(Redis 는 건드리지 않는다).
        인덱스 ``idx_budget_configs_scope (scope, scope_id) WHERE is_active`` 를 탄다.
        반환: 넣은 키 수.
        """
        n = 0
        uids = [str(u) for u in dict.fromkeys(user_ids)]
        tids = [str(t) for t in dict.fromkeys(team_ids) if t]
        for scope, ids in ((BudgetScope.USER, uids), (BudgetScope.TEAM, tids)):
            for i in range(0, len(ids), chunk):
                part = ids[i:i + chunk]
                rows = (await db.execute(
                    select(BudgetConfig)
                    .where(BudgetConfig.scope == scope)
                    .where(BudgetConfig.scope_id.in_(part))
                    .where(BudgetConfig.is_active == True)  # noqa: E712
                )).scalars().all()
                grouped: dict[str, list] = {x: [] for x in part}
                for r in rows:
                    grouped.setdefault(str(r.scope_id), []).append(r)
                groups_by_user: dict[str, dict[str, object]] = {x: {} for x in part}
                if scope == BudgetScope.USER and part:
                    group_rows = (await db.execute(
                        select(UserAppGroupBudget)
                        .where(UserAppGroupBudget.user_id.in_(part))
                        .where(UserAppGroupBudget.app_group.in_(APP_GROUP_CLIENTS))
                    )).scalars().all()
                    for gr in group_rows:
                        if getattr(gr, "app_group", None) in APP_CLIENT_BY_GROUP:
                            groups_by_user.setdefault(str(gr.user_id), {})[
                                APP_CLIENT_BY_GROUP[gr.app_group]
                            ] = gr
                for ident, rs in grouped.items():
                    if scope == BudgetScope.USER:
                        _put_user_policy(ident, rs, groups_by_user.get(ident, {}))
                    else:
                        # _load_team_policy 의 LIMIT 1 — 총예산 행(client IS NULL)을 우선한다.
                        rs.sort(key=lambda r: r.client is not None)
                        _put_team_policy(ident, rs[0] if rs else None)
                    n += 1
        return n

    async def reserve_budget(
        self,
        redis,
        user_id: str,
        team_id: str | None,
        period: str,
        estimate: Decimal,
        request_id: str,
        client: str | None = None,
        marker_ttl: int = 14400,
        session_factory=None,
        db_degraded: bool = False,
    ) -> list[dict]:
        """Admission-time 최악비용 예약 (check-then-act 창 제거).

        budget_check 가 읽기 전용이라, 동시 요청들이 같은 used 를 읽고 전부 통과한 뒤
        각자 실비를 차감해 월 하드캡을 넘길 수 있었다. 이 메서드는 사용 카운터에
        추정 최악비용을 **원자적으로 선차감**하고 per-request 마커를 남긴다 —
        이후 요청의 check/reserve 는 in-flight 예약을 포함한 used 를 본다.
        완료 시 ``settle_budget`` 이 (실비 - 예약) 델타로 정산한다.

        반환: 커밋된 scope 디스크립터 목록 [{scope, usage_key, config_key,
        marker_key, fallback}] — settle/refund 에 그대로 넘긴다.
        거절 시 이미 커밋된 앞선 scope 를 되돌리고 PermissionError 를 던진다 —
        reason 은 middleware 의 429 코드와 같은 어휘다.

        ⚠️ config 해석은 ``check_budget`` 의 Redis 경로와 동일 규칙을 따른다
           (team 미설정 → deny, user 미설정+D 없음 → pass, D 합성 config 폴백).
           config 캐시는 직전 check_budget 이 수화해 뒀으므로 여기서는 재수화
           하지 않는다 — 키가 증발한 엣지는 fail-closed 방향으로만 어긋난다.
        """
        if not team_id:
            raise PermissionError("no_team_assigned")

        # 빈 request_id 는 pending 마커를 "…:{tid}:" 하나로 붕괴시켜 서로 다른
        # 요청이 EXISTS 가드에 걸려 dedup_hit 으로 예약을 건너뛴다(과소 예약 =
        # 하드캡 창). dedup 불가능한 호출엔 호출별 고유 마커를 부여한다 —
        # settle 은 디스크립터의 marker_key 를 그대로 쓰므로 정산은 그대로고,
        # 마커는 marker_ttl 로 정리된다. 재전송 dedup 을 포기하는 대신
        # 과예약(환불 가능) 쪽으로만 어긋난다.
        if not request_id:
            request_id = str(uuid4())

        script = LuaScriptLoader.get("budget_reserve")
        est_str = str(estimate)

        user_usage_key = f"budget:user:{{{user_id}}}:{period}"
        user_config_key = f"budget:config:user:{{{user_id}}}"
        team_usage_key = f"budget:team:{{{team_id}}}:{period}"
        team_config_key = f"budget:config:team:{{{team_id}}}"
        user_gen_key = budget_generation_key("user", user_id)
        team_gen_key = budget_generation_key("team", team_id)

        # D-3 와 동일: 개인 config 없음 + 팀 기본 cap D → 합성 config 를 ARGV 로.
        # 읽기는 멱등이라 일시 오류 전부 재시도 — 이 블록은 per-scope try 밖이라
        # 여기서 나는 MaxConnectionsError 가 곧바로 reserve 전체 실패(=예약 없이
        # fail-open, check-then-act 창 회귀)로 번졌다(라이브 버스트 관측 35건).
        # ⚠️ 재시도가 겹치면(exists 3회 × 클라이언트 2회 × socket_timeout 2s ≈
        #    12s, get 까지 ≈ 24s) fail-open 이 너무 늦다 — 두 읽기 합산에 총
        #    deadline 을 두고, 넘으면 빈 fallback 으로 진행해 eval 이 config 키를
        #    직접 읽게 한다(fallback 부재는 eval 의 정상 경로).
        user_fallback = ""
        try:
            async with asyncio.timeout(3.0):
                # 두 읽기를 동시에 — 팀 config 는 개인 config 가 없을 때만 쓰이지만 읽기는 멱등이라
                # 미리 읽어도 결과가 같고 왕복 1회를 줄인다(p1-hotpath-redis).
                cfg_exists, team_cfg_raw = await asyncio.gather(
                    call_with_transient_retry(redis.exists, user_config_key, idempotent=True),
                    call_with_transient_retry(redis.get, team_config_key, idempotent=True),
                )
                if cfg_exists:
                    team_cfg_raw = None
        except (TimeoutError, RedisError) as exc:
            # deadline 이든 Redis 자체 오류(재시도 소진)든 — 빈 fallback 으로
            # 진행해 eval 이 config 키를 직접 읽게 한다. 이 경로만 closed
            # 모드를 우회하면 안 되는데, 이어지는 eval 실패 경로가
            # rl_fail_mode 를 존중하므로 일관된다. 잔여 갭: 팀 cfg 를 못 읽은
            # 채 eval 이 성공하면 개인 config 없는 유저의 D-cap 합성이 생략된다
            # (user 미설정 pass 방향 — 일관된 쪽이다).
            cfg_exists, team_cfg_raw = True, None
            logger.warning(
                "budget_reserve_config_read_deadline", error=type(exc).__name__
            )
        if not cfg_exists and team_cfg_raw:
            try:
                team_cfg = json.loads(
                    team_cfg_raw.decode()
                    if isinstance(team_cfg_raw, bytes)
                    else team_cfg_raw
                )
            except (ValueError, TypeError):
                # 손상된 팀 config — fallback 을 비워 eval 이 직접 읽게 한다.
                # Lua 의 decode 실패는 team scope deny 방향으로 수렴한다.
                logger.warning("budget_reserve_team_cfg_corrupt")
                team_cfg = None
            if team_cfg is not None and not isinstance(team_cfg, dict):
                # 파싱은 됐지만 객체가 아님('"5"' 등) — 같은 이유로 비워둔다.
                logger.warning("budget_reserve_team_cfg_nonobject")
                team_cfg = None
            d_cap = (
                team_cfg.get("default_user_cap_usd") if team_cfg else None
            )
            if d_cap is not None:
                # check_budget 의 D-3 합성과 같은 규칙 — 캐시된 팀 config 에
                # thresholds 키가 없는 구버전 엔트리 대비 폴백(변수 추출은
                # 재수화 기본값 주입 가드 테스트의 AST 패턴과 맞추기 위함).
                # or 가 아닌 키 존재 검사 — [](알림 끔)은 유효한 설정이다.
                d_thresholds = (
                    team_cfg["thresholds"]
                    if team_cfg.get("thresholds") is not None
                    else list(DEFAULT_THRESHOLDS)
                )
                user_fallback = json.dumps({
                    "limit_usd": str(d_cap),
                    "policy": team_cfg.get("policy", "hard_block"),
                    "soft_limit_pct": team_cfg.get("soft_limit_pct")
                    or DEFAULT_SOFT_LIMIT_PCT,
                    "throttle_rpm_pct": team_cfg.get("throttle_rpm_pct")
                    or DEFAULT_THROTTLE_RPM_PCT,
                    "thresholds": d_thresholds,
                })

        # 평가 순서는 §6-1 과 같다: 1) team 2) user 3) client.
        # resvsum 키는 usage 키와 같은 hash tag — 미정산 예약 합계를 따로 유지해
        # 표시 경로(/v1/usage/me)가 "확약액"이 아닌 실지출을 보여주게 한다.
        # pendingidx 인덱스는 마커와 같은 hash tag 를 쓴다 — Cluster 에서
        # 같은 슬롯이라 reserve/settle eval 안에서 원자적으로 갱신된다.
        # rebuild 의 pending 합산은 이 해시(HKEYS+필드별 GET)로 끝내 키스페이스
        # SCAN 을 돌지 않는다(R22 r1 S1).
        scope_specs: list[tuple[str, str, str, str, str, str, str, str]] = [
            ("team", team_usage_key, team_config_key,
             f"budget:pending:team:{{{team_id}}}:{request_id}",
             f"budget:resvsum:team:{{{team_id}}}:{period}",
             f"budget:pendingidx:team:{{{team_id}}}", request_id, team_gen_key),
            ("user", user_usage_key, user_config_key,
             f"budget:pending:user:{{{user_id}}}:{request_id}",
             f"budget:resvsum:user:{{{user_id}}}:{period}",
             f"budget:pendingidx:user:{{{user_id}}}", request_id, user_gen_key),
        ]
        if client in PER_APP_BUDGET_CLIENTS:
            scope_specs.append((
                "client",
                f"budget:user:{{{user_id}}}:{client}:{period}",
                f"budget:config:user:{{{user_id}}}:{client}",
                f"budget:pending:client:{{{user_id}}}:{client}:{request_id}",
                f"budget:resvsum:user:{{{user_id}}}:{client}:{period}",
                f"budget:pendingidx:client:{{{user_id}}}",
                f"{client}:{request_id}",
                user_gen_key,
            ))

        async def _absence_proven(
            config_key: str, gen_key: str, scope: str,
            *, authoritative_absence_generation: str | None = None,
        ) -> bool:
            """현재 generation 에 대해 증명된 부재인가 — invalidation gap 과 구분."""
            if scope == "team":
                try:
                    cur_raw = await redis.get(gen_key)
                except Exception:
                    return False
                cur = _redis_text(cur_raw) or "0"
                # generation 이 한 번도 관측되지 않았다면 정책 변경의 증거가 없다 —
                # 기존 team_budget_unset fail-closed 의미를 그대로 둔다.
                if cur == "0":
                    return True
                # 팀은 부재 표지 키가 없다. 이번 재검증의 authoritative 부재 관측만
                # 그 generation 이 아직 현재일 때 증거로 받는다 — 프로세스 캐시나
                # 단순 Redis 키 부재는 증거가 아니다.
                return (
                    authoritative_absence_generation is not None
                    and authoritative_absence_generation == cur
                )
            try:
                cur_raw, marker_raw = await redis.mget(
                    [gen_key, f"{config_key}:none"]
                )
            except Exception:
                return False
            cur = _redis_text(cur_raw) or "0"
            if cur == "0":
                # invalidation 이 아직 없던 owner — 부재는 정책 변경 증거가 없는
                # 기존 Q/pass 의미로 받아들인다.
                return True
            if not marker_raw:
                return False
            marker_txt = _redis_text(marker_raw)
            try:
                marker = json.loads(marker_txt)
            except (TypeError, ValueError):
                marker = None
            if isinstance(marker, dict):
                return str(marker.get("_gen", "")) == cur
            # 구버전 평문 표지는 generation 이 아직 없을 때만 증거로 받는다.
            return cur == "0"

        async def _revalidate_reserve_scope(scope: str, config_key: str) -> str | None:
            if session_factory is None or db_degraded:
                raise BudgetBackendUnavailableError(
                    "budget reserve revalidation unavailable"
                )
            dbx = _DbAccess(None, session_factory, db_degraded=db_degraded)
            team_absence_generation = None
            if scope == "team":
                pk = _bd.PolicyCache.team_key(team_id)
                async def load(s):
                    nonlocal team_absence_generation
                    team_absence_generation = await self._hydrate_team_config_cache(
                        redis, s, team_id
                    )
                what = "budget.reserve_team_config"
                negative = False
            elif scope == "user":
                pk = _bd.PolicyCache.user_key(user_id)
                async def load(s):
                    await self.ensure_config_cached(redis, s, user_id, force=True)
                what = "budget.reserve_user_config"
                negative = True
            else:
                pk = _bd.PolicyCache.client_key(user_id, client or "")
                async def load(s):
                    await self._hydrate_client_config_cache(
                        redis, s, user_id, client or ""
                    )
                what = "budget.reserve_client_config"
                negative = True
            await self._resolve_missing_config(
                redis, dbx, pk=pk, config_key=config_key, load=load,
                what=what, negative_marker=negative,
            )
            return team_absence_generation

        committed: list[dict] = []
        for (
            scope, usage_key, config_key, marker_key, resvsum_key,
            idx_key, idx_field, gen_key,
        ) in scope_specs:
            fallback = user_fallback if scope == "user" else ""
            try:
                # request_id 마커 멱등 — 재실행은 EXISTS 가드가 dedup_hit 재생으로
                # 바꾸므로 TimeoutError/ConnectionError 재시도도 안전하다.
                # (서버 실행 후 응답만 유실된 경우도 이중 적용 없음)
                # ⚠️ idempotent 재시도가 열린 뒤 스코프당 최악 대기는 ~12s+
                #    백오프 — config 읽기(:866)와 같은 이유로 스코프별 deadline 을
                #    둔다. deadline 으로 끊겨도 서버 실행분은 마커가 흡수하고
                #    아래 except 의 환불 경로(settle(0) no-op 안전)가 정리한다.
                async with asyncio.timeout(4.0):
                    raw = await call_with_transient_retry(
                        redis.eval,
                        script, 6,
                        usage_key, config_key, marker_key, resvsum_key, idx_key, gen_key,
                        scope, est_str, fallback, marker_ttl, idx_field,
                        idempotent=True,
                    )
                result = json.loads(raw)
                if result.get("config_stale") or (
                    result.get("config_present") is False
                    and not await _absence_proven(config_key, gen_key, scope)
                ):
                    # invalidation gap/stale cache 는 부재로 해석하지 않는다 —
                    # authoritative DB 로 한 번 재검증하고 같은 scope eval 을 재시도한다.
                    try:
                        authoritative_absence_generation = await _revalidate_reserve_scope(
                            scope, config_key
                        )
                        raw = await call_with_transient_retry(
                            redis.eval,
                            script, 6,
                            usage_key, config_key, marker_key, resvsum_key, idx_key, gen_key,
                            scope, est_str, fallback, marker_ttl, idx_field,
                            idempotent=True,
                        )
                        result = json.loads(raw)
                    except (HotDbUnavailable, _PolicyUnknown, _PolicyConflict,
                            BudgetBackendUnavailableError) as conflict:
                        await self._refund_guarded(redis, committed)
                        raise BudgetBackendUnavailableError(
                            "budget policy generation conflict"
                        ) from conflict
                    if result.get("config_stale") or (
                        result.get("config_present") is False
                        and not await _absence_proven(
                            config_key, gen_key, scope,
                            authoritative_absence_generation=authoritative_absence_generation,
                        )
                    ):
                        # 재시도 결과에도 같은 증거 규칙 — 재확인 직후 두 번째
                        # 무효화가 config/부재 표지를 다시 지운 경우를 "정책 없음"으로
                        # 오인해 스코프를 예약 없이 통과시키지 않는다. 유한 재검증 후에도
                        # stale 이거나 부재를 증명할 수 없으면 환불 뒤 503 fail-closed.
                        await self._refund_guarded(redis, committed)
                        raise BudgetBackendUnavailableError(
                            "budget policy generation conflict"
                        )
            except asyncio.CancelledError:
                # 하드 취소(클라이언트 단절·외부 deadline)는 아래 Exception
                # 경로를 안 탄다 — 커밋된 스코프가 마커/resvsum/usage 에
                # 최대 marker_ttl 동안 고아로 남아 조기 차단을 만든다.
                # 방금 scope 도 환불 대상에 넣고, 이 태스크가 죽어도 계속
                # 도는 백그라운드 태스크로 환불을 발사한 뒤 재전파한다 —
                # 취소는 삼키지 않는다.
                committed.append({
                    "scope": scope,
                    "usage_key": usage_key,
                    "config_key": config_key,
                    "marker_key": marker_key,
                    "resvsum_key": resvsum_key,
                    "idx_key": idx_key,
                    "idx_field": idx_field,
                    "fallback": fallback,
                    "reserved": est_str,
                    "marker_ttl": marker_ttl,
                })
                try:
                    _t = asyncio.ensure_future(
                        self._refund_reservations(redis, committed))
                    _BACKGROUND_TASKS.add(_t)
                    _t.add_done_callback(_BACKGROUND_TASKS.discard)
                except RuntimeError:
                    # 루프 종료 중이면 ensure_future 가 RuntimeError 를 던진다 —
                    # 취소 전파를 가리지 말고 마커 TTL 복구 경로에 맡긴다.
                    logger.warning("budget_refund_spawn_loop_closed")
                raise
            except Exception as reserve_eval_error:
                if isinstance(reserve_eval_error, PermissionError):
                    # generation conflict/backend-unavailable 은 인프라 fail-open 으로
                    # 삼키지 않고 호출부의 503 계약으로 전파한다.
                    raise
                # Redis 일시 장애 — fail-open 방향으로 둔다. 예약 없이 진행하면
                # 기존(체크만 하는) 동작과 같아지므로 안전하다. 커밋분은 되돌린다.
                logger.exception("budget_reserve_eval_failed", scope=scope)
                # ⚠️ 클라이언트 타임아웃은 서버에서 eval 이 **실행 완료**됐을 수
                #    있고, eval 성공 뒤 json.loads 가 실패했을 수도 있다 — 그때 이
                #    scope 의 마커는 실존하는데 committed 에 없으면 영구 고아가
                #    된다. 방금 시도한 scope 도 환불 대상에 포함시킨다 —
                #    마커가 없으면 settle(0) 은 no-op 이라 안전하다.
                committed.append({
                    "scope": scope,
                    "usage_key": usage_key,
                    "config_key": config_key,
                    "marker_key": marker_key,
                    "resvsum_key": resvsum_key,
                    "idx_key": idx_key,
                    "idx_field": idx_field,
                    "fallback": fallback,
                    "reserved": est_str,
                    "marker_ttl": marker_ttl,
                })
                await self._refund_guarded(redis, committed)
                # rl_fail_mode=closed 정책을 존중한다 — 다른 한도 경로(RPM/TPM/
                # 비용)는 eval 실패를 차단으로 번역하는데 예약만 항상 fail-open
                # 하면 모드 설정이 예산 예약에만 무의미해진다.
                from app.config import get_settings as _gs

                if _gs().rl_fail_mode.strip().lower() == "closed":
                    raise PermissionError("budget_backend_unavailable")
                return []

            if result.get("settled_before"):
                # 같은 request_id 의 이전 시도는 이미 settle/refund 됐다 — 이 호출은
                # 재생이 아니라 새 예약 시도이므로 마커를 분리해 한 번만 재시도한다.
                # 반대로 마커가 살아 있는 재전송은 Lua dedup_hit 경로를 그대로 탄다.
                await self._refund_guarded(redis, committed)
                fresh_id = f"{request_id}#fresh-{uuid4()}"
                return await self.reserve_budget(
                    redis, user_id, team_id, period, estimate, fresh_id,
                    client=client, marker_ttl=marker_ttl,
                    session_factory=session_factory, db_degraded=db_degraded,
                )

            if result.get("config_present") is False:
                if scope == "team":
                    # C-1: 팀 예산 미설정은 deny (check_budget 과 동일).
                    await self._refund_guarded(redis, committed)
                    raise PermissionError("team_budget_unset")
                # user(Q)/client 미설정 → 예약 대상 자체가 없으므로 pass.
                continue
            if "config_present" not in result:
                # 필드 자체가 없는 응답 = 구버전/다른 스크립트의 응답 형태 —
                # 예약 계약을 알 수 없으니 이 scope 는 예약 없이 통과시킨다
                # (기존 체크 전용 동작으로 회귀, 차단 방향으로 어긋나지 않게).
                logger.warning("budget_reserve_malformed_response", scope=scope)
                continue

            if not result.get("allowed"):
                await self._refund_guarded(redis, committed)
                raise PermissionError(
                    result.get("reason") or f"{scope}_budget_exceeded"
                )

            if result.get("reserved"):
                # "reserved" — settle 의 마커 만료 복구 경로(ARGV[4])에 넘기는
                # 예약 당시 추정치. 마커가 살아있으면 마커 값이 우선이라 이 필드는
                # 무시된다. 잔여 클램프로 부분 예약된 경우 스크립트가 실제
                # 예약액(reserved_usd)을 돌려주므로 그걸 쓴다 — 없으면 추정치.
                committed.append({
                    "scope": scope,
                    "usage_key": usage_key,
                    "config_key": config_key,
                    "marker_key": marker_key,
                    "resvsum_key": resvsum_key,
                    "idx_key": idx_key,
                    "idx_field": idx_field,
                    "fallback": fallback,
                    # or 가 아닌 is-not-None — reserved_usd 가 falsy 값(0 등)
                    # 을 가지게 되는 미래 변경에서 조용히 est 로 폴백되는 회귀 방지.
                    "reserved": str(
                        r if (r := result.get("reserved_usd")) is not None
                        else est_str
                    ),
                    # settle 의 done 툼스톤 TTL(ARGV[5]) — 마커 수명과 같게 둬야
                    # 툼스톤 소멸 뒤 늦은 중복 settle 이 실비를 재적용하지 않는다
                    # (R23 r3 N-4).
                    "marker_ttl": marker_ttl,
                })

        return committed

    async def settle_budget(
        self,
        redis,
        scopes: list[dict],
        actual: Decimal,
    ) -> tuple[Decimal | None, str | None]:
        """예약된 월예산을 실비로 정산한다 (actual=0 이면 전액 환불).

        마커 기반 멱등 — 같은 요청에 여러 번 불려도 한 번만 적용된다.
        (threshold_triggered, scope) 를 돌려 호출자가 알림을 재사용하게 한다.
        """
        script = LuaScriptLoader.get("budget_settle")
        triggered = None
        triggered_scope = None
        for s in scopes:
            try:
                # 롤링 배포 중 구버전 파드가 만든 스펙에는 idx 키가 없다 —
                # settle_eval_args 가 4키 호출로 미뤄 settle 은 그대로 동작하고
                # 인덱스만 건너뛴다(인덱스 없는 마커는 rebuild SCAN 폴백이 잡는다).
                # 마커 멱등 — 모호한 TimeoutError 도 재시도 안전(마커가 이중
                # 적용 차단). 고아 마커 잔존을 줄인다.
                # 스코프별 deadline — 재시도 최악 대기가 스코프 수만큼 직렬로
                # 쌓이는 것을 막는다(cost_recorder 의 settle/deduct 와 같은
                # 이유). 끊겨도 마커 멱등이라 서버 실행분은 이중 적용 없다.
                async with asyncio.timeout(4.0):
                    raw = await call_with_transient_retry(
                        redis.eval,
                        script, *settle_eval_args(s),
                        str(actual), s.get("fallback") or "",
                        s.get("idx_field") or "",
                        s.get("reserved") or "",
                        str(s.get("marker_ttl") or ""),
                        idempotent=True,
                    )
                result = json.loads(raw)
            except Exception:
                # 정산 실패 = 카운터에 예약치 잔류(과대 계상, 보수적 방향).
                # 마커도 남아 재시도 수단은 있으나, 현재는 경고만 남긴다.
                logger.exception("budget_settle_failed", scope=s.get("scope"))
                continue
            if result.get("settled") is False:
                # 마커 부재 + done 툼스톤 존재(이미 정산) = 정상 멱등 경로.
                # 툼스톤도 없고 예약치도 미상(구버전 스펙)이면 카운터에 예약치가
                # 남은 채 no-op — 진단 신호로 남긴다(R23 S5).
                logger.info(
                    "budget_settle_noop",
                    scope=s.get("scope"),
                    request_id=(s.get("marker_key") or "").rsplit(":", 1)[-1],
                )
            elif result.get("recovered"):
                logger.warning(
                    "budget_settle_recovered",
                    scope=s.get("scope"),
                    request_id=(s.get("marker_key") or "").rsplit(":", 1)[-1],
                )
            t = result.get("threshold_triggered")
            if triggered is None and t is not None:
                triggered = t
                triggered_scope = s.get("scope")
        return triggered, triggered_scope

    async def _refund_reservations(self, redis, scopes: list[dict]) -> None:
        """거절/에러 경로의 예약 롤백 — settle_budget(0) 과 동일 효과."""
        if not scopes:
            return
        try:
            await self.settle_budget(redis, scopes, Decimal("0"))
        except Exception:
            logger.warning("budget_reservation_refund_failed")

    async def _refund_guarded(self, redis, scopes: list[dict]) -> None:
        """환불을 추적 태스크로 기다린다 — 대기 중 취소돼도 환불 자체는 계속된다.

        거절 경로의 ``await _refund_reservations`` 를 직접 기다리면, 요청
        태스크가 취소될 때 CancelledError 가 환불 루프를 중간에 끊어 나머지
        스코프가 마커 만료까지 고아로 남는다. shield 로 감싸면 우리 쪽엔
        취소가 그대로 전파되지만 환불 태스크는 _BACKGROUND_TASKS 에 살아
        계속 돈다 — 취소는 삼키지 않으면서 롤백은 완료된다.
        """
        try:
            t = asyncio.ensure_future(
                self._refund_reservations(redis, scopes))
            _BACKGROUND_TASKS.add(t)
            t.add_done_callback(_BACKGROUND_TASKS.discard)
        except RuntimeError:
            # 루프 종료 중에는 태스크를 심을 수 없다 — 예외가 거절 경로의
            # PermissionError 를 대체해 fail-open 되는 것을 막고, 환불은
            # 마커 TTL 복구 경로에 맡긴다(:1006 과 같은 판단).
            logger.warning("budget_refund_spawn_loop_closed")
            return
        await asyncio.shield(t)

    @classmethod
    async def drain_background_tasks(cls, timeout: float = 5.0) -> None:
        """종료 시점에 진행 중인 환불 태스크를 기다린다.

        SIGTERM 창에 날아간 _BACKGROUND_TASKS 환불이 완료 안 되면 예약이
        마커 TTL(최대 4h) 동안 고아로 남는다. 짧게 기다려 주고 남은 것은
        TTL 복구 경로에 맡긴다.
        """
        # 스냅샷 한 번만 보면 drain 중에 _refund_guarded 가 새로 spawn 한
        # 환불을 놓친다 — redis.aclose() 뒤에 eval 하면 환불이 날아간다
        # (6차 리뷰 m3). 공집합이 되거나 총 deadline 이 끝날 때까지 반복.
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            pending = [t for t in _BACKGROUND_TASKS if not t.done()]
            if not pending:
                return
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                logger.warning(
                    "budget_background_drain_incomplete", remaining=len(pending)
                )
                return
            # wait_for 는 타임아웃 시 내부 gather 를 취소해 환불 태스크까지 죽인다 —
            # drain 의 목적 자체를 허무니 타임아웃에 취소가 없는 asyncio.wait 를 쓴다.
            done, _still = await asyncio.wait(pending, timeout=remaining)
            for t in done:
                # t.exception() 은 취소된 태스크에 CancelledError(BaseException)를
                # 던진다 — 그대로 두면 lifespan 의 except Exception 을 뚫고
                # 나머지 종료 절차(stream drain·redis close)를 건너뛴다.
                if not t.cancelled() and t.exception():
                    logger.warning(
                        "budget_refund_task_failed", error=repr(t.exception())
                    )

    async def _check_budget_db(
        self,
        db: AsyncSession,
        user_id: str,
        team_id: str,
        period: str,
        client: str | None = None,
    ) -> BudgetStatus:
        """DB SELECT 기반 예산 확인 (Redis fallback 경로).

        DB 컬럼: scope / scope_id / max_budget_usd (KI-09 수정 반영).
        soft_limit_pct, throttle_rpm_pct 는 현재 DB 스키마에 없으므로 Python 기본값 사용.
        thresholds 는 migration 0041 이후 DB 컬럼(``alert_thresholds``)이 원천이다.
        client 가 설정된 경우 앱별 BudgetConfig/BudgetUsage 도 확인한다.
        앱 예산 미설정(config=None) → pass-through.
        """
        if db is None:
            # DB_DEGRADED — Redis 경로가 실패해 이 fallback 까지 왔는데 DB 도 없다.
            # 'no_budget_assigned' 는 예산 미설정이라는 뜻이라 인프라 장애를 오보한다.
            raise BudgetBackendUnavailableError("budget check unavailable: DB degraded")

        # Q 정책: USER 예산 미설정 → pass-through (차단 안 함)
        # client IS NULL 로 한정 — per-app(client) row 가 생기면 (scope,scope_id) 당
        # 행이 2개 이상이 되어 scalar_one_or_none() 가 MultipleResultsFound 로 터진다.
        # (REDIS_DEGRADED 시 app 예산 유저가 전부 차단되는 잠복 장애 방지.)
        user_cfg_result = await db.execute(
            select(BudgetConfig)
            .where(BudgetConfig.scope == BudgetScope.USER)
            .where(BudgetConfig.scope_id == user_id)
            .where(BudgetConfig.client.is_(None))
            .where(BudgetConfig.is_active == True)  # noqa: E712
        )
        user_config = user_cfg_result.scalar_one_or_none()

        def _layer(
            used: Decimal,
            limit: Decimal,
            policy: BudgetPolicy,
            thresholds: list[int],
        ) -> tuple[str | None, dict]:
            """한 계층을 평가해 (block_reason, normalized dict) 를 돌려준다.

            dict 는 budget_check.lua 반환 JSON 과 같은 shape — _build_status 가
            Redis 경로와 이 경로를 같은 코드로 조합할 수 있게 한다. ``thresholds``
            는 호출자가 해당 BudgetConfig 행의 ``_row_thresholds`` 값을 넘긴다 —
            기본값을 여기서 구우면 degrade 동안만 알림 기준이 달라진다(0037).
            판정(_evaluate_layer)과 표시 dict 양쪽에 같은 값이 간다.
            """
            # 비유한 행값(Postgres NUMERIC 은 'NaN'/'Infinity' 저장 가능)은
            # 아래 비교·나눗셈이 InvalidOperation/ValueError 로 죽어 폴백
            # 경로가 500 을 낸다(16차 리뷰 F-7). 판정 불가는 차단으로 수렴 —
            # limit 은 0(명시적 차단), used 는 포화 취급해 정책 무관하게
            # 차단/스로틀 방향이다.
            # 음수도 같은 오염 클래스다 — used<0 이면 잔여가 limit+|x| 로
            # 부풀어 fail-open 방향이고(Lua 측은 전 경로 음수→0 클램프),
            # limit<0 은 0 이하 한도=차단이다(17차 리뷰).
            # NULL-cap 행(오염된 user/client config)은 None.is_finite() 에서
            # AttributeError→500 — Redis 경로는 캐시의 'None' 문자열이 Lua
            # tonumber→nil→0→deny 라 같은 차단으로 맞춘다(18차 리뷰 F4).
            if limit is None or not limit.is_finite() or limit < 0:
                limit = Decimal("0")
            if not used.is_finite() or used < 0:
                used = limit
            block, sw, ta = _evaluate_layer(used, limit, policy, thresholds)
            return block, {
                "limit_usd": limit,
                "used_usd": used,
                "policy": policy.value,
                "soft_limit_pct": DEFAULT_SOFT_LIMIT_PCT,
                "throttle_rpm_pct": DEFAULT_THROTTLE_RPM_PCT,
                "threshold_pct": int(used / limit * 100) if limit > 0 else 0,
                "thresholds": thresholds,
                "soft_warning": sw,
                "throttle_active": ta,
                "config_present": True,
            }

        def _client_layers_result(used: Decimal, config) -> tuple[str | None, dict]:
            """mixed per-app/app-group 정책을 Redis Lua 와 같은 규칙으로 합성한다."""
            layers = getattr(config, "layers", None)
            if not layers:
                return _layer(
                    used,
                    config.max_budget_usd,
                    _db_policy_to_domain(config.policy),
                    _row_thresholds(config),
                )

            results: list[tuple[str | None, dict]] = []
            for layer in layers:
                try:
                    policy = BudgetPolicy(str(layer.get("policy", "hard_block")).lower())
                except ValueError:
                    policy = BudgetPolicy.HARD_BLOCK
                raw_thresholds = layer.get("thresholds")
                thresholds = (
                    sorted({int(v) for v in raw_thresholds if v is not None})
                    if isinstance(raw_thresholds, list) else list(DEFAULT_THRESHOLDS)
                )
                results.append(_layer(
                    used, _finite_limit(layer.get("limit_usd")), policy, thresholds
                ))

            def _block_cap(d: dict) -> Decimal:
                limit = d["limit_usd"]
                if limit <= 0 or d["policy"] == BudgetPolicy.HARD_BLOCK.value:
                    return limit
                if d["policy"] == BudgetPolicy.SOFT_WARNING.value:
                    return limit * Decimal(DEFAULT_SOFT_LIMIT_PCT) / Decimal(100)
                return Decimal("Infinity")

            blocked = [item for item in results if item[0]]
            if blocked:
                block, d = min(
                    blocked,
                    key=lambda item: (
                        _block_cap(item[1]),
                        0 if item[1]["policy"] == BudgetPolicy.HARD_BLOCK.value else 1,
                    ),
                )
                return block, d

            def _effective_remaining(d: dict) -> Decimal:
                if d["policy"] == BudgetPolicy.THROTTLE.value:
                    return Decimal("Infinity")
                return _block_cap(d) - d["used_usd"]

            decisive = min(
                (d for _block, d in results),
                key=lambda d: (
                    _effective_remaining(d),
                    d["limit_usd"] - d["used_usd"],
                ),
            )
            combined = dict(decisive)
            combined["soft_warning"] = any(d["soft_warning"] for _b, d in results)
            active_rpms = [
                d["throttle_rpm_pct"] for _b, d in results if d["throttle_active"]
            ]
            combined["throttle_active"] = bool(active_rpms)
            if active_rpms:
                combined["throttle_rpm_pct"] = min(active_rpms)
            return None, combined

        async def _user_used() -> Decimal:
            r = await db.execute(
                select(BudgetUsage)
                .where(BudgetUsage.scope == BudgetScope.USER)
                .where(BudgetUsage.scope_id == user_id)
                .where(BudgetUsage.client.is_(None))
                .where(BudgetUsage.period == period)
            )
            u = r.scalar_one_or_none()
            return u.used_usd if u else Decimal("0")

        tiers: list[tuple[str, dict]] = []

        # C-1 정책 + §6-1 단계 1: TEAM 설정 존재 확인이 USER 평가보다 먼저다.
        # 개인 cap 평가를 먼저 하면 T-미설정 팀의 차단된 유저가 user_* 코드를
        # 받아 Redis 경로와 에러 코드가 갈린다.
        team_cfg_result = await db.execute(
            select(BudgetConfig)
            .where(BudgetConfig.scope == BudgetScope.TEAM)
            .where(BudgetConfig.scope_id == team_id)
            .where(BudgetConfig.client.is_(None))
            .where(BudgetConfig.is_active == True)  # noqa: E712
        )
        team_config = team_cfg_result.scalar_one_or_none()
        # T=NULL 'D-only' 행은 행 없음과 동일 — fail-closed(§3-1).
        if team_config is None or team_config.max_budget_usd is None:
            self._remember("team", (team_id,), period, {"config_present": False})
            raise PermissionError("team_budget_unset")

        policy = _db_policy_to_domain(team_config.policy)

        # §6-1 단계 2: USER — 명시적 A_u, 없으면 팀 기본 cap D (cap_u = A_u ?? D)
        if user_config is not None:
            # 정책을 적용한다 — 무조건 차단은 Redis 경로와 어긋난다(_evaluate_layer 주석).
            user_block, d = _layer(
                await _user_used(),
                user_config.max_budget_usd,
                _db_policy_to_domain(user_config.policy),
                _row_thresholds(user_config),
            )
            self._remember("user", (user_id,), period, d, personal=True)
            if user_block:
                raise PermissionError(f"user_{user_block}")
            tiers.append(("user", d))
        else:
            cap_d = team_config.default_user_cap_usd
            if cap_d is not None:
                # D 유저의 thresholds 는 팀 것을 따른다(Redis 경로의 D 합성과 동일).
                user_block, d = _layer(
                    await _user_used(), cap_d, policy, _row_thresholds(team_config)
                )
                self._remember("user", (user_id,), period, d, personal=False)
                if user_block:
                    raise PermissionError(f"user_{user_block}")
                tiers.append(("user", d))
            else:
                self._remember("user", (user_id,), period, {"config_present": False},
                               personal=False)

        team_usage_result = await db.execute(
            select(BudgetUsage)
            .where(BudgetUsage.scope == BudgetScope.TEAM)
            .where(BudgetUsage.scope_id == team_id)
            .where(BudgetUsage.period == period)
            .where(BudgetUsage.client.is_(None))
        )
        team_usage = team_usage_result.scalar_one_or_none()
        team_used = team_usage.used_usd if team_usage else Decimal("0")

        max_budget = team_config.max_budget_usd
        # Redis degrade 중에도 임계값은 DB 행의 값이어야 한다 — 기본값을 구우면
        # degrade 동안만 알림 기준이 달라진다(migration 0041: alert_thresholds).
        team_block, team_dict = _layer(
            team_used, max_budget, policy, _row_thresholds(team_config)
        )
        self._remember("team", (team_id,), period, team_dict)
        if team_block:
            raise PermissionError(f"team_{team_block}")
        tiers.append(("team", team_dict))

        # 앱(client) 예산 확인 (REDIS_DEGRADED 경로) — 미설정 시 pass-through.
        if client in PER_APP_BUDGET_CLIENTS:
            # app-group(1:1) 과 per-app cap 을 같은 한 왕복으로 읽어 min() 으로 합성한다 —
            # Redis degraded 폴백도 정상 재수화 경로와 같은 유효 한도를 본다.
            client_config = await _load_effective_client_policy(db, user_id, client)
            if client_config is None:
                self._remember("client", (user_id, client), period, {"config_present": False})
            if client_config is not None:
                client_usage_result = await db.execute(
                    select(BudgetUsage)
                    .where(BudgetUsage.scope == BudgetScope.USER)
                    .where(BudgetUsage.scope_id == user_id)
                    .where(BudgetUsage.client == client)
                    .where(BudgetUsage.period == period)
                )
                client_usage = client_usage_result.scalar_one_or_none()
                client_used = client_usage.used_usd if client_usage else Decimal("0")
                client_block, client_dict = _client_layers_result(
                    client_used, client_config
                )
                self._remember("client", (user_id, client), period, client_dict)
                if client_block:
                    raise PermissionError(f"client_{client_block}")
                tiers.append(("client", client_dict))

        return _build_status(tiers, team_dict)

    async def ensure_config_cached(
        self,
        redis,
        db: AsyncSession,
        user_id: str,
        *,
        force: bool = False,
    ) -> None:
        """예산 설정이 Redis에 없으면 DB에서 조회하여 캐시.

        Lua 스크립트는 lowercase policy 값('hard_block' 등)을 기대하므로
        DB UPPERCASE enum을 변환해서 저장. soft/throttle 파라미터는 DB 스키마에 없어
        Python 기본값을 쓰지만, thresholds 는 migration 0041 이후 DB 컬럼
        (``alert_thresholds``)이 원천이다 — 예전에 여기서 기본값을 쓴 것이 운영자 설정을
        캐시 TTL(300초)마다 되돌린 원인이었다.

        Generation fence: Redis fence 를 **DB 읽기 전에** 샘플하고, 쓰기는 같은
        generation 일 때만 원자적으로 수용한다. 불일치는 _PolicyConflict — 부재/구값을
        확정하지 않고 호출자가 재검증한다.
        """
        config_key = f"budget:config:user:{{{user_id}}}"
        marker_key = f"{config_key}:none"
        gen_key = budget_generation_key("user", user_id)
        if redis is None:
            return
        cached = await redis.get(config_key)
        if cached and not force:
            return

        fence = await _sample_generation(redis, gen_key)
        try:
            expired = db.expire_all()
            if asyncio.iscoroutine(expired):
                await expired
        except Exception:
            pass

        # client IS NULL = USER total config (per-app rows는 별도 키로 캐시됨).
        # 필터 없으면 app 예산 유저에서 MultipleResultsFound.
        result = await db.execute(
            select(BudgetConfig)
            .where(BudgetConfig.scope == BudgetScope.USER)
            .where(BudgetConfig.scope_id == user_id)
            .where(BudgetConfig.client.is_(None))
            .where(BudgetConfig.is_active == True)  # noqa: E712
        )
        config = result.scalar_one_or_none()
        pk = _bd.PolicyCache.user_key(user_id)
        if not config:
            # 개인 예산 없음도 '알던 값' 이다 — 단 부재 표지 쓰기도 generation
            # fence 를 통과해야 확정한다.
            if not await _publish_absence_fenced(
                redis, marker_key, gen_key, fence, config_key
            ):
                raise _PolicyConflict("user absence generation conflict")
            _bd.DEGRADED.policy.put(pk, None, generation=fence)
            return

        # app_clients 는 DB의 활성 per-app budget row에서 재구성 — 이 캐시 재생성이
        # admin-api가 user-config JSON에 써둔 app_clients 를 덮어쓰지 않도록(free gate 보존).
        app_cfg_rows = select(BudgetConfig.client).where(
            BudgetConfig.scope == BudgetScope.USER,
            BudgetConfig.scope_id == user_id,
            BudgetConfig.client.isnot(None),
            BudgetConfig.is_active == True,  # noqa: E712
        )
        app_group_rows = select(UserAppGroupBudget.app_group).where(
            UserAppGroupBudget.user_id == user_id,
            UserAppGroupBudget.app_group.in_(APP_GROUP_CLIENTS),
        )
        app_rows = await db.execute(union(app_cfg_rows, app_group_rows))
        app_clients = [c for c in app_rows.scalars().all() if c]
        config_data = _user_config_data(config, app_clients)
        if not await _publish_config_fenced(
            redis, config_key, gen_key, fence, config_data,
            ttl=300, negative_key=marker_key,
        ):
            raise _PolicyConflict("user config generation conflict")
        _bd.DEGRADED.policy.put(pk, config_data, generation=fence)

    async def _hydrate_team_config_cache(
        self,
        redis,
        db: AsyncSession,
        team_id: str,
    ) -> str | None:
        """TEAM budget config cache miss 시 DB에서 조회해 Redis에 SET (best-effort).

        ⚠️ 예외는 삼키지 않고 전파한다 — '조회 실패' 와 '행 없음' 을 구분해야 한다.
           generation fence 샘플은 DB 읽기보다 앞서고, SET 은 fence 가 바뀌지
           않았을 때만 원자적으로 수용된다.

        반환: 이번 authoritative 조회가 팀 총한도 부재(행 없음 또는 T=NULL)를
        확인했으면 그 owner generation, 아니면 None. 이 값은 Redis 부재 표지가
        아니라 호출자가 현재 generation 과 다시 대조해야 하는 이번 조회의 관측이다.
        """
        gen_key = budget_generation_key("team", team_id)
        fence = await _sample_generation(redis, gen_key)
        try:
            expired = db.expire_all()
            if asyncio.iscoroutine(expired):
                await expired
        except Exception:
            pass
        result = await db.execute(
            select(BudgetConfig)
            .where(BudgetConfig.scope == BudgetScope.TEAM)
            .where(BudgetConfig.scope_id == team_id)
            .where(BudgetConfig.is_active == True)  # noqa: E712
            .limit(1)
        )
        config = result.scalar_one_or_none()
        if config is None or config.max_budget_usd is None:
            # T=NULL 'D-only' 행 — 키 부재로 두어 Lua 가 team_budget_unset
            # 으로 fail-closed 판정하게 한다(§3-1: 행 없음과 동일 취급).
            _bd.DEGRADED.policy.put(
                _bd.PolicyCache.team_key(team_id), None, generation=fence
            )
            return fence

        config_data = _team_config_data(config)
        config_key = f"budget:config:team:{{{team_id}}}"
        if not await _publish_config_fenced(
            redis, config_key, gen_key, fence, config_data, ttl=300
        ):
            raise _PolicyConflict("team config generation conflict")
        _bd.DEGRADED.policy.put(
            _bd.PolicyCache.team_key(team_id), config_data, generation=fence
        )
        logger.info(
            "team_budget_config_hydrated",
            team_id=team_id,
            limit_usd=str(config.max_budget_usd),
        )
        return None

    async def _hydrate_client_config_cache(
        self,
        redis,
        db: AsyncSession,
        user_id: str,
        client: str,
    ) -> None:
        """Per-app (user, client) budget config cache miss 시 DB에서 조회해 SET.

        부재 표지와 positive 캐시 모두 user-owner generation fence 로 원자
        게시한다 — invalidation gap 을 '정말 없음' 으로 오독하지 않는다.
        """
        config_key = f"budget:config:user:{{{user_id}}}:{client}"
        marker_key = f"{config_key}:none"
        gen_key = budget_generation_key("user", user_id)
        fence = await _sample_generation(redis, gen_key)
        try:
            expired = db.expire_all()
            if asyncio.iscoroutine(expired):
                await expired
        except Exception:
            pass
        config = await _load_effective_client_policy(db, user_id, client)
        pk = _bd.PolicyCache.client_key(user_id, client)
        if config is None:
            if not await _publish_absence_fenced(
                redis, marker_key, gen_key, fence, config_key
            ):
                raise _PolicyConflict("client absence generation conflict")
            _bd.DEGRADED.policy.put(pk, None, generation=fence)
            return

        config_data = _client_config_data(config)
        if not await _publish_config_fenced(
            redis, config_key, gen_key, fence, config_data,
            ttl=300, negative_key=marker_key,
        ):
            raise _PolicyConflict("client config generation conflict")
        _bd.DEGRADED.policy.put(pk, config_data, generation=fence)
        logger.info(
            "client_budget_config_hydrated",
            user_id=user_id,
            client=client,
            limit_usd=str(config.max_budget_usd),
        )
