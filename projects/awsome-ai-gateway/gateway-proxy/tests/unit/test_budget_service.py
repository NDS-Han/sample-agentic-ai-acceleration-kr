# Copyright 2026 © Amazon.com and Affiliates: This deliverable is considered Developed Content as defined in the AWS Service Terms.

from __future__ import annotations

import json
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services.budget_service import BudgetService


def _resp(*, allowed: bool, reason=None, scope: str,
          used_usd=0.0, remaining_usd=0.0, limit_usd=0.0,
          policy="hard_block", throttle_active=False, throttle_rpm_pct=50,
          threshold_pct=0, soft_warning=False, config_present=True):
    """Build a Lua response JSON for single-scope budget_check."""
    return json.dumps({
        "allowed": allowed,
        "reason": reason,
        "used_usd": used_usd,
        "remaining_usd": remaining_usd,
        "limit_usd": limit_usd,
        "policy": policy,
        "throttle_active": throttle_active,
        "throttle_rpm_pct": throttle_rpm_pct,
        "threshold_pct": threshold_pct,
        "soft_warning": soft_warning,
        "scope": scope,
        "config_present": config_present,
    }).encode()


def _eval_side_effect_user_team(user_resp: bytes, team_resp: bytes):
    """Return eval side_effect that dispatches by scope label (ARGV[1]).

    §6-1 단계 순서로 TEAM EVAL 이 USER 보다 먼저 호출되므로 호출 순서가
    아니라 scope label 로 응답을 고른다 — 순서 변경에 테스트가 끄떡없게.
    """

    async def _side(*args, **_kwargs):
        scope = args[args[1] + 2]
        return user_resp if scope == "user" else team_resp

    return _side


@pytest.mark.asyncio
async def test_budget_allowed(mock_redis):
    from app.services.lua_loader import LuaScriptLoader

    LuaScriptLoader._scripts["budget_check"] = "-- mock"

    mock_redis.eval = AsyncMock(side_effect=_eval_side_effect_user_team(
        _resp(allowed=True, scope="user", used_usd=2.0, remaining_usd=8.0, limit_usd=10.0),
        _resp(allowed=True, scope="team", used_usd=5.0, remaining_usd=95.0, limit_usd=100.0),
    ))

    svc = BudgetService()
    status = await svc.check_budget(mock_redis, None, "user-1", "team-1", "2026-04")
    assert status.remaining_usd > Decimal("0")


@pytest.mark.asyncio
async def test_budget_hard_block(mock_redis):
    """TEAM hard_block on exceeded usage."""
    from app.services.lua_loader import LuaScriptLoader

    LuaScriptLoader._scripts["budget_check"] = "-- mock"

    mock_redis.eval = AsyncMock(side_effect=_eval_side_effect_user_team(
        _resp(allowed=True, scope="user", used_usd=2.0, remaining_usd=8.0, limit_usd=10.0),
        _resp(allowed=False, reason="team_budget_exceeded", scope="team",
              used_usd=100.0, remaining_usd=0.0, limit_usd=100.0, threshold_pct=100),
    ))

    svc = BudgetService()
    with pytest.raises(PermissionError, match="team_budget_exceeded"):
        await svc.check_budget(mock_redis, None, "user-1", "team-1", "2026-04")


@pytest.mark.asyncio
async def test_budget_team_unset_denies(mock_redis):
    """TEAM config 미설정(config_present=False) -> team_budget_unset."""
    from app.services.lua_loader import LuaScriptLoader

    LuaScriptLoader._scripts["budget_check"] = "-- mock"

    mock_redis.eval = AsyncMock(side_effect=_eval_side_effect_user_team(
        _resp(allowed=True, scope="user", config_present=False),
        _resp(allowed=True, scope="team", config_present=False),
    ))

    svc = BudgetService()
    with pytest.raises(PermissionError, match="team_budget_unset"):
        await svc.check_budget(mock_redis, None, "user-1", "team-1", "2026-04")


@pytest.mark.asyncio
async def test_check_budget_uses_single_scope_per_eval(mock_redis):
    """Regression: 각 EVAL 은 2 KEYS 만 받고, 같은 hash tag 로 묶여 있어야 한다.

    Redis Cluster CROSSSLOT 재발 방지. user EVAL 의 KEYS 는 모두 {user_id} slot,
    team EVAL 의 KEYS 는 모두 {team_id} slot.
    """
    from app.services.lua_loader import LuaScriptLoader

    LuaScriptLoader._scripts["budget_check"] = "-- mock"

    lua_call = AsyncMock(side_effect=_eval_side_effect_user_team(
        _resp(allowed=True, scope="user", used_usd=0, remaining_usd=100, limit_usd=100),
        _resp(allowed=True, scope="team", used_usd=0, remaining_usd=100, limit_usd=100),
    ))
    mock_redis.eval = lua_call

    svc = BudgetService()
    await svc.check_budget(mock_redis, None, "u1", "t1", "2026-04")

    assert lua_call.call_count == 2, "EVAL 은 scope 당 1회씩 총 2회 호출되어야 함"

    # §6-1: Call 1 = TEAM scope (설정 존재 확인이 user 평가보다 먼저)
    # Signature (script, num_keys, key1, key2, argv1)
    team_args = lua_call.call_args_list[0].args
    assert team_args[1] == 3, f"TEAM EVAL num_keys=3 기대, got {team_args[1]}"
    assert team_args[2] == "budget:team:{t1}:2026-04"
    assert team_args[3] == "budget:config:team:{t1}"
    assert team_args[5] == "team"

    # Call 2: USER scope
    user_args = lua_call.call_args_list[1].args
    assert user_args[1] == 3, f"USER EVAL num_keys=3 기대, got {user_args[1]}"
    assert user_args[2] == "budget:user:{u1}:2026-04"
    assert user_args[3] == "budget:config:user:{u1}"
    assert user_args[5] == "user"


@pytest.mark.asyncio
async def test_lowercase_contract_user_budget_exceeded(mock_redis):
    """USER hard_block → PermissionError args[0] == 'user_budget_exceeded'."""
    from app.services.lua_loader import LuaScriptLoader

    LuaScriptLoader._scripts["budget_check"] = "-- mock"

    mock_redis.eval = AsyncMock(side_effect=_eval_side_effect_user_team(
        _resp(allowed=False, reason="user_budget_exceeded", scope="user",
              used_usd=100.0, remaining_usd=0.0, limit_usd=100.0, threshold_pct=100),
        _resp(allowed=True, scope="team"),   # 호출되지 않아야 함
    ))

    svc = BudgetService()
    with pytest.raises(PermissionError) as exc_info:
        await svc.check_budget(mock_redis, None, "u1", "t1", "2026-04")
    assert str(exc_info.value) == "user_budget_exceeded"


@pytest.mark.asyncio
async def test_lowercase_contract_team_budget_exceeded(mock_redis):
    """TEAM hard_block → PermissionError args[0] == 'team_budget_exceeded'."""
    from app.services.lua_loader import LuaScriptLoader

    LuaScriptLoader._scripts["budget_check"] = "-- mock"

    mock_redis.eval = AsyncMock(side_effect=_eval_side_effect_user_team(
        _resp(allowed=True, scope="user", used_usd=0, remaining_usd=100, limit_usd=100),
        _resp(allowed=False, reason="team_budget_exceeded", scope="team",
              used_usd=200.0, remaining_usd=0.0, limit_usd=200.0, threshold_pct=100),
    ))

    svc = BudgetService()
    with pytest.raises(PermissionError) as exc_info:
        await svc.check_budget(mock_redis, None, "u1", "t1", "2026-04")
    assert str(exc_info.value) == "team_budget_exceeded"


@pytest.mark.asyncio
async def test_user_unset_team_exceeded_still_denies(mock_redis):
    """USER 미설정은 pass, TEAM 은 검사. TEAM 초과 시 deny."""
    from app.services.lua_loader import LuaScriptLoader

    LuaScriptLoader._scripts["budget_check"] = "-- mock"

    mock_redis.eval = AsyncMock(side_effect=_eval_side_effect_user_team(
        _resp(allowed=True, scope="user", config_present=False),  # Q: USER 미설정
        _resp(allowed=False, reason="team_budget_exceeded", scope="team",
              used_usd=100.0, remaining_usd=0.0, limit_usd=100.0),
    ))

    svc = BudgetService()
    with pytest.raises(PermissionError, match="team_budget_exceeded"):
        await svc.check_budget(mock_redis, None, "u1", "t1", "2026-04")


# ── Task B: TEAM config cold-cache DB fallback ──

@pytest.mark.asyncio
async def test_check_budget_hydrates_team_config_when_redis_miss():
    """team_config_key 가 Redis에 없을 때 DB에서 조회해 캐시를 채운다."""
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.models.budget import BudgetConfig, BudgetScope
    from app.models.budget import BudgetPolicy as OrmBudgetPolicy
    from app.services.lua_loader import LuaScriptLoader

    LuaScriptLoader._scripts["budget_check"] = "-- mock"

    team_id = "t1"

    fake_redis = MagicMock()
    # exists: team_config_key=False (cold-cache miss), user_config_key=False →
    # ensure_config_cached 후 재확인=True(재수화됨), user_key counter=False,
    # team_key counter=True(이미 존재 → 팀 복원 경로 skip)
    fake_redis.exists = AsyncMock(side_effect=[False, False, True, False, True])
    fake_redis.set = AsyncMock()
    fake_redis.eval = AsyncMock(side_effect=_eval_side_effect_user_team(
        _resp(allowed=True, scope="user", used_usd=0, remaining_usd=100, limit_usd=100),
        _resp(allowed=True, scope="team", used_usd=0, remaining_usd=100, limit_usd=100),
    ))
    fake_redis.get = AsyncMock(return_value=None)
    fake_redis.mget = AsyncMock(side_effect=lambda keys: ["0" if not k.endswith(":lost") else None for k in keys])

    # DB mock: TEAM BudgetConfig 존재
    team_cfg = MagicMock(spec=BudgetConfig)
    team_cfg.scope = BudgetScope.TEAM
    team_cfg.scope_id = team_id
    team_cfg.max_budget_usd = Decimal("5000")
    team_cfg.policy = OrmBudgetPolicy.HARD_BLOCK
    team_cfg.is_active = True

    def _dispatch_execute(stmt, params=None):
        sql = str(stmt)
        res = MagicMock()
        if "budget_usages" in sql:
            # 카운터 복원 조회 — 행 없음 → 복원 skip 경로로 유도
            res.all = MagicMock(return_value=[])
            res.scalar_one_or_none = MagicMock(return_value=None)
        elif "usage_logs" in sql:
            res.scalar_one = MagicMock(return_value=Decimal("0"))
        else:
            # BudgetConfig 조회
            res.scalar_one_or_none = MagicMock(return_value=team_cfg)
        return res

    fake_db = MagicMock(spec=AsyncSession)
    fake_db.execute = AsyncMock(side_effect=lambda stmt, params=None: _dispatch_execute(stmt, params))

    svc = BudgetService()
    await svc.check_budget(fake_redis, fake_db, "u1", team_id, "2026-04")

    # positive publication 은 generation fence CAS eval 로 간다 — plain SET 금지.
    publish_calls = [
        c for c in fake_redis.eval.call_args_list
        if len(c.args) > 3 and c.args[2] == f"budget:config:team:{{{team_id}}}"
    ]
    assert len(publish_calls) >= 1, "TEAM config cache 를 fence CAS eval 로 게시해야 함"
    payload = json.loads(publish_calls[0].args[6])
    assert payload["limit_usd"] == "5000"
    assert "_gen" in payload
    assert publish_calls[0].args[7] == "300"


@pytest.mark.asyncio
async def test_check_budget_no_set_when_db_has_no_team_config():
    """DB에 TEAM budget 없으면 Redis SET 없이 Lua 가 team_budget_unset 반환."""
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.services.lua_loader import LuaScriptLoader

    LuaScriptLoader._scripts["budget_check"] = "-- mock"

    fake_redis = MagicMock()
    # exists: team_config miss, user_config miss, ensure 후 재확인, user_key,
    # team_key (카운터 복원 경로 진입 — DB 행 없음 → skip)
    fake_redis.exists = AsyncMock(side_effect=[False, False, False, False, False])
    fake_redis.set = AsyncMock()
    # user pass (config 없음 → pass-through), team config 없음 → team_budget_unset
    fake_redis.eval = AsyncMock(side_effect=_eval_side_effect_user_team(
        _resp(allowed=True, scope="user", config_present=False),
        _resp(allowed=True, scope="team", config_present=False),
    ))
    fake_redis.get = AsyncMock(return_value=None)

    # DB mock: TEAM BudgetConfig 없음 + 카운터 복원 조회는 빈 결과
    db_execute_result = MagicMock()
    db_execute_result.scalar_one_or_none = MagicMock(return_value=None)
    db_execute_result.scalar_one = MagicMock(return_value=Decimal("0"))
    db_execute_result.all = MagicMock(return_value=[])
    fake_db = MagicMock(spec=AsyncSession)
    fake_db.execute = AsyncMock(return_value=db_execute_result)

    svc = BudgetService()
    with pytest.raises(PermissionError, match="team_budget_unset"):
        await svc.check_budget(fake_redis, fake_db, "u1", "t1", "2026-04")

    # DB에 없으므로 budget:config:team 키 SET 없어야 함
    set_calls = [c for c in fake_redis.set.call_args_list if "budget:config:team" in str(c.args[0])]
    assert len(set_calls) == 0, "DB에 TEAM budget 없으면 Redis SET 하지 않아야 함"


# ── Slice 5: CAP 모델 enforcement (cap_u = A_u ?? D, D-8, §6-3/§6-5) ──

def _db_result(value):
    r = MagicMock()
    r.scalar_one_or_none = MagicMock(return_value=value)
    return r


@pytest.mark.asyncio
async def test_no_team_assigned_blocks(mock_redis):
    """D-14/§6-5 단계 0: team_id='' 인 유저는 fail-closed — no_team_assigned."""
    from app.services.lua_loader import LuaScriptLoader

    LuaScriptLoader._scripts["budget_check"] = "-- mock"
    svc = BudgetService()
    with pytest.raises(PermissionError, match="no_team_assigned"):
        await svc.check_budget(mock_redis, None, "u1", "", "2026-04")
    mock_redis.eval.assert_not_called()


@pytest.mark.asyncio
async def test_d_fallback_synthesizes_user_eval_config(mock_redis):
    """D-3: 개인 config 없음 + 팀 D → user EVAL 에 합성 config(ARGV[2])로 D 주입."""
    from app.services.lua_loader import LuaScriptLoader

    LuaScriptLoader._scripts["budget_check"] = "-- mock"

    team_cfg_json = json.dumps({
        "limit_usd": "100", "policy": "soft_warning",
        "thresholds": [70, 90], "default_user_cap_usd": "2.50",
    })
    mock_redis.exists = AsyncMock(return_value=False)  # user config 없음
    mock_redis.get = AsyncMock(return_value=team_cfg_json)

    calls = []

    async def _eval(*args):
        calls.append(args)
        if args[args[1] + 2] == "user":
            return _resp(allowed=True, scope="user", used_usd=1.0,
                         remaining_usd=1.5, limit_usd=2.5, policy="soft_warning")
        return _resp(allowed=True, scope="team", used_usd=10.0,
                     remaining_usd=90.0, limit_usd=100.0)

    mock_redis.eval = AsyncMock(side_effect=_eval)

    svc = BudgetService()
    status = await svc.check_budget(mock_redis, None, "u1", "t1", "2026-04")

    user_args = next(c for c in calls if c[c[1] + 2] == "user")
    fallback = json.loads(user_args[user_args[1] + 3])
    assert fallback["limit_usd"] == "2.50"
    assert fallback["policy"] == "soft_warning"     # D 유저는 팀 정책을 따른다
    assert fallback["soft_limit_pct"] == 110        # 팀 값 없으면 기본 110
    assert fallback["thresholds"] == [70, 90]
    assert status.tier == "user"                    # 잔여 1.5 < 팀 90 → user 결정
    assert status.remaining_usd > Decimal("0")


@pytest.mark.asyncio
async def test_d_cap_blocks_unset_user(mock_redis):
    """D=2, 사용 3 → 개인 예산 없이도 user_budget_exceeded 차단."""
    from app.services.lua_loader import LuaScriptLoader

    LuaScriptLoader._scripts["budget_check"] = "-- mock"
    mock_redis.exists = AsyncMock(return_value=False)
    mock_redis.get = AsyncMock(return_value=json.dumps({
        "limit_usd": "100", "policy": "hard_block", "default_user_cap_usd": "2",
    }))
    mock_redis.eval = AsyncMock(side_effect=_eval_side_effect_user_team(
        _resp(allowed=False, reason="user_budget_exceeded", scope="user",
              used_usd=3.0, remaining_usd=-1.0, limit_usd=2.0),
        _resp(allowed=True, scope="team"),
    ))

    svc = BudgetService()
    with pytest.raises(PermissionError) as exc:
        await svc.check_budget(mock_redis, None, "u1", "t1", "2026-04")
    assert str(exc.value) == "user_budget_exceeded"


@pytest.mark.asyncio
async def test_no_fallback_when_individual_budget_exists(mock_redis):
    """개인 config 가 있으면 팀 D 와 무관하게 ARGV[2] 는 빈 문자열."""
    from app.services.lua_loader import LuaScriptLoader

    LuaScriptLoader._scripts["budget_check"] = "-- mock"
    mock_redis.exists = AsyncMock(return_value=True)  # user config 있음
    mock_redis.get = AsyncMock(return_value=json.dumps({
        "limit_usd": "100", "policy": "hard_block", "default_user_cap_usd": "2",
    }))

    calls = []

    async def _eval(*args):
        calls.append(args)
        return _resp(allowed=True, scope=args[args[1] + 2], used_usd=1.0,
                     remaining_usd=9.0, limit_usd=10.0)

    mock_redis.eval = AsyncMock(side_effect=_eval)

    svc = BudgetService()
    await svc.check_budget(mock_redis, None, "u1", "t1", "2026-04")
    user_args = next(c for c in calls if c[c[1] + 2] == "user")
    assert user_args[user_args[1] + 3] == "", "개인 cap 이 있으면 fallback 을 넘기면 안 된다"


def test_build_status_min_remaining_across_tiers():
    """§6-5: remaining = 모든 계층 '차단까지 잔여'의 최솟값, 결정 tier 기록."""
    from app.services.budget_service import _build_status

    team = {"limit_usd": 100, "used_usd": 50, "policy": "hard_block",
            "threshold_pct": 50, "soft_warning": False, "throttle_active": False}
    tiers = [
        ("user", {"limit_usd": 10, "used_usd": 9, "policy": "hard_block",
                  "soft_warning": False, "throttle_active": False}),
        ("team", team),
        ("client", {"limit_usd": 5, "used_usd": 4.6, "policy": "hard_block",
                    "soft_warning": False, "throttle_active": False}),
    ]
    s = _build_status(tiers, team)
    assert s.tier == "client"
    assert s.remaining_usd == Decimal("0.4")
    assert s.limit_usd == Decimal("5")


def test_build_status_soft_warning_uses_effective_limit():
    """SOFT_WARNING 계층은 1.10×limit 기준 잔여로 후보에 들어간다."""
    from app.services.budget_service import _build_status

    team = {"limit_usd": 100, "used_usd": 105, "policy": "soft_warning",
            "threshold_pct": 105, "soft_warning": True, "throttle_active": False}
    tiers = [
        ("user", {"limit_usd": 10, "used_usd": 0, "policy": "hard_block",
                  "soft_warning": False, "throttle_active": False}),
        ("team", team),
    ]
    s = _build_status(tiers, team)
    # team: 110-105=5 vs user: 10-0=10 → team 결정, 경고 계층 기록
    assert s.tier == "team"
    assert s.remaining_usd == Decimal("5")
    assert s.warning_tiers == ["team"]
    assert s.soft_warning is True


def test_build_status_throttle_excluded_and_min_rpm():
    """THROTTLE 계층은 잔여 후보 제외 + 활성 계층 중 가장 작은 rpm_pct (§6-3)."""
    from app.services.budget_service import _build_status

    team = {"limit_usd": 100, "used_usd": 95, "policy": "throttle",
            "threshold_pct": 95, "soft_warning": False,
            "throttle_active": True, "throttle_rpm_pct": 30}
    tiers = [
        ("user", {"limit_usd": 10, "used_usd": 0, "policy": "hard_block",
                  "soft_warning": False, "throttle_active": True,
                  "throttle_rpm_pct": 50}),
        ("team", team),
    ]
    s = _build_status(tiers, team)
    assert s.tier == "user"                        # team(throttle)은 후보 제외
    assert s.throttle_active is True
    assert s.throttle_rpm_pct == 30                # 최솟값 적용


def test_evaluate_layer_zero_limit_blocks_all_policies():
    """D-8: limit=0 은 정책 무관 차단 — 예전엔 SOFT/THROTTLE 에서 통과했다."""
    from app.schemas.domain import BudgetPolicy
    from app.services.budget_service import _evaluate_layer

    for policy in BudgetPolicy:
        block, _, _ = _evaluate_layer(Decimal("0"), Decimal("0"), policy)
        assert block == "budget_exceeded", f"{policy} 에서 limit=0 이 통과했다"


@pytest.mark.asyncio
async def test_db_fallback_d_blocks_unset_user():
    """DB 폴백: 개인 cap 없음 + D=2 + 사용 3 → user_budget_exceeded."""
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.models.budget import BudgetConfig, BudgetUsage
    from app.models.budget import BudgetPolicy as OrmBudgetPolicy

    team_cfg = MagicMock(spec=BudgetConfig)
    team_cfg.max_budget_usd = Decimal("100")
    team_cfg.policy = OrmBudgetPolicy.HARD_BLOCK
    team_cfg.default_user_cap_usd = Decimal("2")

    usage = MagicMock(spec=BudgetUsage)
    usage.used_usd = Decimal("3")

    fake_db = MagicMock(spec=AsyncSession)
    fake_db.execute = AsyncMock(side_effect=[
        _db_result(None),        # user config — 없음
        _db_result(team_cfg),    # team config
        _db_result(usage),       # user usage (D 평가용)
    ])

    svc = BudgetService()
    with pytest.raises(PermissionError) as exc:
        await svc.check_budget(None, fake_db, "u1", "t1", "2026-04")
    assert str(exc.value) == "user_budget_exceeded"


@pytest.mark.asyncio
async def test_db_fallback_d_user_status_tier():
    """DB 폴백: D 유저 허용 — 결정 계층이 user(D 잔여 < 팀 잔여)."""
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.models.budget import BudgetConfig, BudgetUsage
    from app.models.budget import BudgetPolicy as OrmBudgetPolicy

    team_cfg = MagicMock(spec=BudgetConfig)
    team_cfg.max_budget_usd = Decimal("100")
    team_cfg.policy = OrmBudgetPolicy.HARD_BLOCK
    team_cfg.default_user_cap_usd = Decimal("10")

    user_usage = MagicMock(spec=BudgetUsage)
    user_usage.used_usd = Decimal("8")
    team_usage = MagicMock(spec=BudgetUsage)
    team_usage.used_usd = Decimal("8")

    fake_db = MagicMock(spec=AsyncSession)
    fake_db.execute = AsyncMock(side_effect=[
        _db_result(None),          # user config
        _db_result(team_cfg),      # team config
        _db_result(user_usage),    # user usage (D 평가)
        _db_result(team_usage),    # team usage
    ])

    svc = BudgetService()
    status = await svc.check_budget(None, fake_db, "u1", "t1", "2026-04")
    # user D 잔여 = 2 vs team 잔여 = 92 → user 결정
    assert status.tier == "user"
    assert status.remaining_usd == Decimal("2")


@pytest.mark.asyncio
async def test_team_unset_precedes_d_user_block(mock_redis):
    """§6-1 단계 순서 회귀(F1): T-미설정 + D-유저 차단 조합은 team_budget_unset.

    Redis 경로가 user EVAL 을 먼저 돌리던 시절에는 이 조합에서
    user_budget_exceeded 가 반환돼 DB 폴백(team_budget_unset)과 코드가 갈렸다.
    """
    from app.services.lua_loader import LuaScriptLoader

    LuaScriptLoader._scripts["budget_check"] = "-- mock"
    mock_redis.exists = AsyncMock(return_value=False)  # 개인 config 없음 → D 경로
    mock_redis.eval = AsyncMock(side_effect=_eval_side_effect_user_team(
        _resp(allowed=False, reason="user_budget_exceeded", scope="user",
              used_usd=3.0, remaining_usd=-1.0, limit_usd=2.0),  # 도달하면 안 됨
        _resp(allowed=True, scope="team", config_present=False),  # T 미설정
    ))

    svc = BudgetService()
    with pytest.raises(PermissionError) as exc:
        await svc.check_budget(mock_redis, None, "u1", "t1", "2026-04")
    assert str(exc.value) == "team_budget_unset"
    assert mock_redis.eval.await_count == 1, "team EVAL 후 바로 unset 으로 차단돼야 함"


@pytest.mark.asyncio
async def test_db_fallback_team_unset_precedes_user_block():
    """§6-1 단계 순서 회귀(F1): DB 폴백도 T-미설정이 개인 차단보다 먼저 보고된다.

    개인 A_u 로 차단될 유저라도 팀 미설정이면 team_budget_unset — Redis 경로와
    동일해야 §6-4 '동일 규칙·동일 경계값' 을 만족한다.
    """
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.models.budget import BudgetConfig
    from app.models.budget import BudgetPolicy as OrmBudgetPolicy

    user_cfg = MagicMock(spec=BudgetConfig)
    user_cfg.max_budget_usd = Decimal("0")      # limit=0 → 차단될 유저
    user_cfg.policy = OrmBudgetPolicy.HARD_BLOCK

    fake_db = MagicMock(spec=AsyncSession)
    fake_db.execute = AsyncMock(side_effect=[
        _db_result(user_cfg),   # user config — 있음(차단 대상)
        _db_result(None),       # team config — 없음
    ])

    svc = BudgetService()
    with pytest.raises(PermissionError) as exc:
        await svc.check_budget(None, fake_db, "u1", "t1", "2026-04")
    assert str(exc.value) == "team_budget_unset"
    # user 사용량 SELECT 가 실행되지 않아야 함 — config 2건만 조회하고 종료
    assert fake_db.execute.await_count == 2


@pytest.mark.asyncio
async def test_app_budget_enforced_for_d_user_without_individual_config(mock_redis):
    """L-1 회귀: 개인 config 없는 유저의 고아 per-app 예산도 Redis 경로가 건다.

    불변식(P0-③: per-app 은 부모 USER 총예산의 하위) 이전의 고아 per-app 행은
    app_clients 게이트를 우회한다 — DB 폴백은 client 키를 직접 조회해 걸지만
    Redis 경로는 게이트가 비어 건너뛰던 불일치. 개인 config 부재 유저는 키를
    직접 eval 해 두 경로를 일치시킨다.
    """
    from app.services.lua_loader import LuaScriptLoader

    LuaScriptLoader._scripts["budget_check"] = "-- mock"

    team_cfg_json = json.dumps({
        "limit_usd": "100", "policy": "hard_block",
        "thresholds": [80, 90, 100], "default_user_cap_usd": "5",
    })
    mock_redis.exists = AsyncMock(return_value=False)  # 개인 config 없음 → D 경로
    mock_redis.get = AsyncMock(return_value=team_cfg_json)

    calls: list[str] = []

    async def _eval(*args):
        scope = args[args[1] + 2]
        calls.append(scope)
        if scope == "client":
            return _resp(allowed=False, reason="client_budget_exceeded",
                         scope="client", used_usd=9.0,
                         remaining_usd=-1.0, limit_usd=8.0)
        return _resp(allowed=True, scope=scope, used_usd=1.0,
                     remaining_usd=9.0, limit_usd=10.0)

    mock_redis.eval = AsyncMock(side_effect=_eval)

    svc = BudgetService()
    with pytest.raises(PermissionError) as exc:
        await svc.check_budget(
            mock_redis, None, "u1", "t1", "2026-04", client="claude-code"
        )
    assert str(exc.value) == "client_budget_exceeded"
    assert calls == ["team", "user", "client"]


@pytest.fixture
def grace_expired():
    """wave 1c: 정책·상태를 모르는 판정은 유예 창(기본 300 s) 동안 허용된다. 아래 503 계약
    테스트들은 유예가 끝난 쪽(fail-closed)을 검증한다 — 창 안쪽은 test_budget_degraded.py."""
    from app.services import budget_degraded

    budget_degraded.DEGRADED.grace.seconds = -1.0
    yield
    budget_degraded.DEGRADED.grace.seconds = 300.0


@pytest.mark.asyncio
async def test_check_budget_both_backends_down_raises_unavailable(grace_expired):
    """DB+Redis 모두 없으면 예산 미설정(429)이 아니라 백엔드 불가(503) 계약."""
    from app.services.budget_service import BudgetBackendUnavailableError

    svc = BudgetService()
    with pytest.raises(BudgetBackendUnavailableError):
        await svc.check_budget(None, None, "u1", "t1", "2026-04")


@pytest.mark.asyncio
async def test_check_budget_redis_fail_db_none_raises_unavailable(mock_redis, grace_expired):
    """Redis 경로 실패 + DB_DEGRADED(db=None) → BudgetBackendUnavailableError.

    'no_budget_assigned' PermissionError 로 오보하면 인프라 장애가 예산
    미설정 429 로 새어나간다 — 서브클래스 타입까지 검증.
    """
    from app.services.budget_service import BudgetBackendUnavailableError
    from app.services.lua_loader import LuaScriptLoader

    LuaScriptLoader._scripts["budget_check"] = "-- mock"
    mock_redis.eval = AsyncMock(side_effect=ConnectionError("redis down"))

    svc = BudgetService()
    with pytest.raises(BudgetBackendUnavailableError):
        await svc.check_budget(mock_redis, None, "u1", "t1", "2026-04")


@pytest.mark.asyncio
async def test_check_budget_db_fallback_error_raises_unavailable(mock_redis, grace_expired):
    """Redis 경로 실패 후 DB fallback 자체가 터져도 백엔드 불가로 보존."""
    from app.services.budget_service import BudgetBackendUnavailableError
    from app.services.lua_loader import LuaScriptLoader

    LuaScriptLoader._scripts["budget_check"] = "-- mock"
    mock_redis.eval = AsyncMock(side_effect=ConnectionError("redis down"))

    db = AsyncMock()
    # 인프라 계열(OSError 패밀리)만 BudgetBackendUnavailableError 로 싼다 —
    # TypeError/RuntimeError 같은 코드 버그는 그대로 전파해 500 이다.
    db.execute = AsyncMock(side_effect=ConnectionError("db gone"))

    svc = BudgetService()
    with pytest.raises(BudgetBackendUnavailableError):
        await svc.check_budget(mock_redis, db, "u1", "t1", "2026-04")


def test_backend_unavailable_is_permission_error():
    """기존 except PermissionError 호출부와의 호환 계약 — 서브클래스여야 한다."""
    from app.services.budget_service import BudgetBackendUnavailableError

    assert issubclass(BudgetBackendUnavailableError, PermissionError)


@pytest.mark.asyncio
async def test_team_config_hydrate_db_error_is_not_reported_as_unset(mock_redis, grace_expired):
    """team config 콜드캐시 + DB 조회 실패 → team_budget_unset(429) 이 아니라
    백엔드 불가(503) 여야 한다 — '조회 실패' 와 '행 없음' 의 구분."""
    from app.services.budget_service import BudgetBackendUnavailableError
    from app.services.lua_loader import LuaScriptLoader

    LuaScriptLoader._scripts["budget_check"] = "-- mock"
    # 팀 config 키 미스 → hydrate 시도
    mock_redis.exists = AsyncMock(return_value=False)
    mock_redis.eval = AsyncMock(return_value=_resp(allowed=True, scope="team"))

    db = AsyncMock()
    db.execute = AsyncMock(side_effect=ConnectionError("db gone"))

    svc = BudgetService()
    with pytest.raises(BudgetBackendUnavailableError):
        await svc.check_budget(mock_redis, db, "u1", "t1", "2026-04")


@pytest.mark.asyncio
async def test_db_fallback_code_bug_propagates_unwrapped():
    """TypeError 같은 코드 버그는 503 으로 싸지 않는다 — 인프라 예외만 래핑."""
    svc = BudgetService()
    db = AsyncMock()
    db.execute = AsyncMock(side_effect=TypeError("NoneType limit"))

    with pytest.raises(TypeError):
        await svc.check_budget(None, db, "u1", "t1", "2026-04")


@pytest.mark.asyncio
async def test_pending_reservation_sum_decodes_bytes_values():
    """예약 마커 합산은 Redis 의 bytes 응답을 디코딩해야 한다.

    클라이언트는 decode_responses=False 라 get() 이 b'1.50' 을 돌려준다.
    Decimal(str(b'1.5')) 는 InvalidOperation → 전부 조용히 스킵돼 진행 중
    예약이 재수화/교정에서 누락, 카운터가 얇아져 예산이 헐거워진다.
    """
    mock_redis = AsyncMock()

    async def _scan(match=None, count=None):
        yield b"budget:pending:user:{u1}:r1"
        yield b"budget:pending:user:{u1}:r2"
        yield b"budget:pending:user:{u1}:r3"

    mock_redis.scan_iter = _scan
    vals = {
        b"budget:pending:user:{u1}:r1": b"1.50",
        b"budget:pending:user:{u1}:r2": "2.25",   # str 클라이언트도 허용
        b"budget:pending:user:{u1}:r3": b"junk",   # 깨진 값은 스킵
    }
    mock_redis.get = AsyncMock(side_effect=lambda k: vals.get(k))

    svc = BudgetService()
    total = await svc._pending_reservation_sum(
        mock_redis, "budget:pending:user:{u1}:*"
    )
    assert total == Decimal("3.75")


@pytest.mark.asyncio
async def test_rebuild_counter_uses_lua_pending_after_warmup():
    """R22 r2 — 웜업이 끝나면 pending 을 Lua 가 인덱스로 계산한다.

    Python 은 '' 를 넘겨 Lua 내부 계산을 쓰게 하고 SCAN 을 돌지 않는다.
    """
    import time as _time

    from app.services.lua_loader import LuaScriptLoader

    LuaScriptLoader._scripts["budget_rebuild"] = "-- rebuild"

    mock_redis = AsyncMock()
    mock_redis.eval = AsyncMock(return_value=1)
    # since 플래그가 충분히 오래됨 → 웜업 종료 → 인덱스 신뢰
    mock_redis.get = AsyncMock(
        return_value=str(int(_time.time()) - 99999).encode()
    )

    async def _scan_fail(**_kw):
        raise AssertionError("scan_iter must not run outside warmup")
        yield

    mock_redis.scan_iter = _scan_fail

    svc = BudgetService()
    applied = await svc._rebuild_counter(
        mock_redis,
        usage_key="budget:user:{u1}:2026-10",
        resvsum_key="budget:resvsum:user:{u1}:2026-10",
        idx_key="budget:pendingidx:user:{u1}",
        marker_prefix="budget:pending:user:{u1}:",
        field_prefix="",
        db_base=Decimal("10"),
    )
    assert applied is True
    args = mock_redis.eval.await_args.args
    assert args[1] == 3  # 3 keys: usage, resvsum, pendingidx
    assert args[8] == ""  # pending_arg — Lua 내부 계산


@pytest.mark.asyncio
async def test_rebuild_counter_scans_during_index_warmup():
    """웜업 창(인덱스 도입 직후 marker_ttl 이내)에는 SCAN 값을 ARGV 로 넘긴다 —
    구버전 파드가 만든 인덱스 없는 마커를 놓치지 않기 위해서다."""
    import time as _time

    from app.services.lua_loader import LuaScriptLoader

    LuaScriptLoader._scripts["budget_rebuild"] = "-- rebuild"

    mock_redis = AsyncMock()
    mock_redis.eval = AsyncMock(return_value=1)
    # since 플래그가 방금 세워짐 → 웜업 중
    mock_redis.get = AsyncMock(
        return_value=str(int(_time.time())).encode()
    )

    async def _scan(match=None, count=None):
        yield b"budget:pending:user:{u1}:r1"
        yield b"budget:pending:user:{u1}:r2"

    mock_redis.scan_iter = _scan
    vals = {
        b"budget:pending:user:{u1}:r1": b"1.50",
        b"budget:pending:user:{u1}:r2": b"2.25",
    }

    async def _get(k):
        if k == "budget:pendingidx:since":
            return str(int(_time.time())).encode()
        return vals.get(k)

    mock_redis.get = AsyncMock(side_effect=_get)

    svc = BudgetService()
    applied = await svc._rebuild_counter(
        mock_redis,
        usage_key="budget:user:{u1}:2026-10",
        resvsum_key="budget:resvsum:user:{u1}:2026-10",
        idx_key="budget:pendingidx:user:{u1}",
        marker_prefix="budget:pending:user:{u1}:",
        field_prefix="",
        db_base=Decimal("10"),
    )
    assert applied is True
    args = mock_redis.eval.await_args.args
    assert args[8] == "3.75"  # 스캔 합이 ARGV 로 전달됨


def test_build_status_all_throttle_tiers_no_assert():
    """전 계층이 THROTTLE 이면 assert 없이 표시용 상태를 돌려준다.

    9차 ponytail #1 회귀 — throttle-only 팀은 best=None → AssertionError
    → Redis 경로 except → DB 폴백 → 같은 assert 재전파로 그 팀의 모든
    요청이 500 이었다.
    """
    from app.services.budget_service import _build_status

    team = {"limit_usd": 100, "used_usd": 95, "policy": "throttle",
            "threshold_pct": 95, "soft_warning": False,
            "throttle_active": True, "throttle_rpm_pct": 30}
    s = _build_status([("team", team)], team)
    assert s.tier == "team"
    assert s.remaining_usd == Decimal("5")        # 표시용 limit-used
    assert s.throttle_active is True
    assert s.throttle_rpm_pct == 30

    # used>limit 의 초과 상태도 음수 그대로 — throttle 은 차단하지 않는다.
    team2 = dict(team, used_usd=110)
    s2 = _build_status([("team", team2)], team2)
    assert s2.remaining_usd == Decimal("-10")


def test_evaluate_layer_uses_row_thresholds():
    """DB 폴백의 throttle 발화는 행의 alert_thresholds 를 따른다.

    9차 ponytail #2 회귀 — 하드코딩된 기본값으로 판정하면 Redis 경로
    (config.thresholds 순회)와 degrade 방향에 따라 발화가 갈렸다.
    """
    from app.schemas.domain import BudgetPolicy
    from app.services.budget_service import _evaluate_layer

    # 60% 사용 — 기본 [80,90,100] 은 미발화, 행의 [50] 은 발화.
    _, _, ta = _evaluate_layer(
        Decimal("60"), Decimal("100"), BudgetPolicy.THROTTLE, [50]
    )
    assert ta is True
    # 의도된 [](알림/발화 끔)은 어떤 사용률에서도 발화하지 않는다.
    _, _, ta = _evaluate_layer(
        Decimal("99"), Decimal("100"), BudgetPolicy.THROTTLE, []
    )
    assert ta is False
    # thresholds=None 은 기본값 — 85% 면 [80] 경계 넘어 발화.
    _, _, ta = _evaluate_layer(
        Decimal("85"), Decimal("100"), BudgetPolicy.THROTTLE, None
    )
    assert ta is True
