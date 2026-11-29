# Copyright 2026 © Amazon.com and Affiliates: This deliverable is considered Developed Content as defined in the AWS Service Terms.

"""Generation/fence coherence regression tests for budget config cache-aside races."""

from __future__ import annotations

import json
import os
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services.budget_service import (
    _CONFIG_PUBLISH_LUA,
    _NEGATIVE_PUBLISH_LUA,
    BudgetService,
    _PolicyConflict,
    budget_generation_key,
)


@pytest.fixture
async def fake_redis():
    pytest.importorskip("fakeredis")
    from fakeredis import aioredis as fr
    client = fr.FakeRedis(decode_responses=True)
    yield client
    await client.aclose()


def _check_script():
    from pathlib import Path
    path = Path(__file__).parents[2] / "src" / "app" / "redis_scripts" / "budget_check.lua"
    return path.read_text(encoding="utf-8")


def _db_result(config):
    return SimpleNamespace(scalar_one_or_none=lambda: config)


def _config(limit="100"):
    return SimpleNamespace(
        max_budget_usd=limit,
        policy=None,
        alert_thresholds=[80],
        default_user_cap_usd=None,
    )


def _load_reserve_scripts() -> str:
    from pathlib import Path

    from app.services.lua_loader import LuaScriptLoader

    scripts = Path(__file__).parents[2] / "src" / "app" / "redis_scripts"
    LuaScriptLoader._scripts["budget_reserve"] = (scripts / "budget_reserve.lua").read_text()
    LuaScriptLoader._scripts["budget_settle"] = (scripts / "budget_settle.lua").read_text()
    return LuaScriptLoader._scripts["budget_reserve"]


class _SessionFactory:
    def __init__(self, db) -> None:
        self._db = db

    def __call__(self):
        return self

    async def __aenter__(self):
        return self._db

    async def __aexit__(self, *exc):
        return False


async def _bump_and_delete(redis, config_key):
    pipe = redis.pipeline(transaction=True)
    pipe.incr(budget_generation_key("user", "u1"))
    pipe.delete(config_key)
    pipe.delete(f"{config_key}:none")
    await pipe.execute()


@pytest.mark.asyncio
async def test_positive_publication_after_invalidation_is_rejected(fake_redis):
    """Deterministic barrier: DB snapshot was read, publication waits, admin bump+DEL wins."""
    redis = fake_redis
    key = "budget:config:user:{u1}"
    publish_started = __import__("asyncio").Event()
    resume = __import__("asyncio").Event()
    orig_eval = redis.eval

    async def delayed_eval(script, *args):
        if script == _CONFIG_PUBLISH_LUA and not publish_started.is_set():
            publish_started.set()
            await resume.wait()
        return await orig_eval(script, *args)

    redis.eval = delayed_eval
    db = AsyncMock()
    db.execute = AsyncMock(side_effect=[
        _db_result(_config("100")),
        SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: [])),
    ])

    async def hydrate():
        await BudgetService().ensure_config_cached(redis, db, "u1")

    task = __import__("asyncio").create_task(hydrate())
    await publish_started.wait()
    await _bump_and_delete(redis, key)
    resume.set()
    with pytest.raises(_PolicyConflict):
        await task
    assert await redis.get(key) is None


@pytest.mark.asyncio
async def test_absence_marker_after_invalidation_is_rejected(fake_redis):
    """The negative-marker write is fenced too; an invalidation gap is not proof of absence."""
    redis = fake_redis
    key = "budget:config:user:{u1}"
    publish_started = __import__("asyncio").Event()
    resume = __import__("asyncio").Event()
    orig_eval = redis.eval

    async def delayed_eval(script, *args):
        if script == _NEGATIVE_PUBLISH_LUA and not publish_started.is_set():
            publish_started.set()
            await resume.wait()
        return await orig_eval(script, *args)

    redis.eval = delayed_eval
    db = AsyncMock()
    db.execute = AsyncMock(return_value=_db_result(None))

    task = __import__("asyncio").create_task(
        BudgetService().ensure_config_cached(redis, db, "u1")
    )
    await publish_started.wait()
    await _bump_and_delete(redis, key)
    resume.set()
    with pytest.raises(_PolicyConflict):
        await task
    assert await redis.get(f"{key}:none") is None


@pytest.mark.asyncio
async def test_lua_accepts_legacy_at_gen_zero_and_flags_it_after_invalidation(fake_redis):
    script = _check_script()
    usage = "budget:user:{u1}:2026-05"
    key = "budget:config:user:{u1}"
    gen = budget_generation_key("user", "u1")
    legacy = json.dumps({"limit_usd": "100", "policy": "hard_block", "thresholds": [80]})
    await fake_redis.set(key, legacy)

    raw = await fake_redis.eval(script, 3, usage, key, gen, "user", "")
    result = json.loads(raw)
    assert result["config_present"] is True
    assert result["allowed"] is True

    await fake_redis.incr(gen)
    raw = await fake_redis.eval(script, 3, usage, key, gen, "user", "")
    result = json.loads(raw)
    assert result["config_stale"] is True


@pytest.mark.asyncio
async def test_zero_cap_and_unrelated_owner_isolation_with_generation(fake_redis):
    script = _check_script()
    usage = "budget:user:{u1}:2026-05"
    key = "budget:config:user:{u1}"
    gen = budget_generation_key("user", "u1")
    await fake_redis.set(key, json.dumps({
        "limit_usd": "0", "policy": "throttle", "thresholds": [80], "_gen": "0",
    }))
    result = json.loads(await fake_redis.eval(script, 3, usage, key, gen, "user", ""))
    assert result["allowed"] is False
    assert result["reason"] == "user_budget_exceeded"

    # Another owner's invalidation does not touch this owner's fence.
    await fake_redis.incr(budget_generation_key("user", "someone-else"))
    result = json.loads(await fake_redis.eval(script, 3, usage, key, gen, "user", ""))
    assert result.get("config_stale") is not True


@pytest.mark.asyncio
async def test_real_redis_fenced_publication_and_lua_stale_detection():
    """Actual Redis proof (set REDIS_PROOF_URL). Cluster mode was not available here."""
    url = os.environ.get("REDIS_PROOF_URL")
    if not url:
        pytest.skip("REDIS_PROOF_URL not set")
    import redis.asyncio as ar

    redis = ar.Redis.from_url(url, decode_responses=True)
    suffix = uuid.uuid4().hex[:12]
    uid = f"proof-{suffix}"
    key = f"budget:config:user:{{{uid}}}"
    gen = budget_generation_key("user", uid)
    usage = f"budget:user:{{{uid}}}:2026-05"
    try:
        fence = "0"
        # Invalidation wins before the delayed publication.
        await redis.incr(gen)
        published = await redis.eval(
            _CONFIG_PUBLISH_LUA, 3, key, gen, key, fence,
            json.dumps({"limit_usd": "100", "policy": "hard_block", "_gen": fence}),
            "300", "0",
        )
        assert not published
        assert await redis.get(key) is None

        # A writer on the current generation succeeds, and moving the fence makes it stale.
        fence = "1"
        published = await redis.eval(
            _CONFIG_PUBLISH_LUA, 3, key, gen, key, fence,
            json.dumps({"limit_usd": "100", "policy": "hard_block", "_gen": fence}),
            "300", "0",
        )
        assert published
        script = _check_script()
        ok = json.loads(await redis.eval(script, 3, usage, key, gen, "user", ""))
        assert ok["config_present"] is True
        await redis.incr(gen)
        stale = json.loads(await redis.eval(script, 3, usage, key, gen, "user", ""))
        assert stale["config_stale"] is True
    finally:
        await redis.delete(key, gen, usage)
        await redis.aclose()


@pytest.mark.asyncio
async def test_real_redis_reserve_team_absence_current_generation_returns_unset():
    """실제 Redis Lua 에서도 정본 확인된 팀 부재는 429 unset 으로 분류된다."""
    url = os.environ.get("REDIS_PROOF_URL")
    if not url:
        pytest.skip("REDIS_PROOF_URL not set")
    from decimal import Decimal

    import redis.asyncio as ar

    from app.services.budget_service import BudgetBackendUnavailableError

    _load_reserve_scripts()
    redis = ar.Redis.from_url(url, decode_responses=True)
    suffix = uuid.uuid4().hex[:12]
    uid = f"proof-u-{suffix}"
    tid = f"proof-t-{suffix}"
    period = "2026-05"
    team_gen = budget_generation_key("team", tid)
    team_config_key = f"budget:config:team:{{{tid}}}"
    request_ids = [f"proof-team-absent-{kind}-{suffix}" for kind in ("no-row", "d-only")]
    cleanup_keys = [
        team_gen,
        team_config_key,
        f"budget:team:{{{tid}}}:{period}",
        f"budget:resvsum:team:{{{tid}}}:{period}",
        f"budget:pendingidx:team:{{{tid}}}",
        f"budget:user:{{{uid}}}:{period}",
        f"budget:resvsum:user:{{{uid}}}:{period}",
        f"budget:pendingidx:user:{{{uid}}}",
    ] + [
        f"budget:pending:{scope}:{{{owner}}}:{request_id}"
        for scope, owner in (("team", tid), ("user", uid))
        for request_id in request_ids
    ]
    try:
        for row_kind, request_id in zip(("no-row", "d-only"), request_ids, strict=True):
            await redis.set(team_gen, "1")
            row = None if row_kind == "no-row" else _config(None)
            db = AsyncMock()
            db.execute = AsyncMock(return_value=_db_result(row))
            with pytest.raises(PermissionError, match="team_budget_unset") as exc_info:
                await BudgetService().reserve_budget(
                    redis, uid, tid, period, Decimal("1"), request_id,
                    session_factory=_SessionFactory(db),
                )
            assert not isinstance(exc_info.value, BudgetBackendUnavailableError)
            assert await redis.get(team_config_key) is None
    finally:
        await redis.delete(*cleanup_keys)
        await redis.aclose()


@pytest.mark.asyncio
async def test_reserve_missing_client_during_invalidation_revalidates_and_refunds_once(
    fake_redis, monkeypatch
):
    """Reserve path: a missing client config at gen>0 is revalidated, not unlimited.

    The rejected client scope also unwinds already committed team/user reservations;
    usage counters return to zero exactly once.
    """
    from decimal import Decimal
    from pathlib import Path

    from app.services.lua_loader import LuaScriptLoader

    scripts = Path(__file__).parents[2] / "src" / "app" / "redis_scripts"
    LuaScriptLoader._scripts["budget_reserve"] = (scripts / "budget_reserve.lua").read_text()
    LuaScriptLoader._scripts["budget_settle"] = (scripts / "budget_settle.lua").read_text()

    redis = fake_redis
    uid, tid, client, period = "u1", "t1", "claude-code", "2026-05"
    user_gen = budget_generation_key("user", uid)
    team_gen = budget_generation_key("team", tid)
    await redis.set(user_gen, "1")
    await redis.set(
        f"budget:config:team:{{{tid}}}",
        json.dumps({"limit_usd": "100", "policy": "hard_block", "thresholds": [80], "_gen": "0"}),
    )
    await redis.set(
        f"budget:config:user:{{{uid}}}",
        json.dumps({"limit_usd": "100", "policy": "hard_block", "thresholds": [80], "_gen": "1"}),
    )

    async def _write_zero_client(self, redis, db, user_id, client_name):
        assert (user_id, client_name) == (uid, client)
        # Re-read after the invalidation: the client now has an explicit zero cap.
        await redis.set(
            f"budget:config:user:{{{uid}}}:{client}",
            json.dumps({"limit_usd": "0", "policy": "hard_block", "thresholds": [80], "_gen": "1"}),
        )

    monkeypatch.setattr(
        BudgetService, "_hydrate_client_config_cache", _write_zero_client
    )

    class _Factory:
        def __call__(self):
            return self
        async def __aenter__(self):
            return object()
        async def __aexit__(self, *exc):
            return False

    svc = BudgetService()
    with pytest.raises(PermissionError, match="client_budget_exceeded"):
        await svc.reserve_budget(
            redis, uid, tid, period, Decimal("1"), "req-invalidation-gap",
            client=client, session_factory=_Factory(),
        )

    assert float(await redis.get(f"budget:team:{{{tid}}}:{period}") or 0) == 0.0
    assert float(await redis.get(f"budget:user:{{{uid}}}:{period}") or 0) == 0.0


@pytest.mark.asyncio
async def test_reserve_retry_second_invalidation_unproven_absence_fails_closed(
    fake_redis, monkeypatch
):
    """두 번째 무효화 경합 — 재시도의 증거 없는 부재를 무정책으로 통과시키지 않는다.

    재현(60c50d53 기준 결함):
    1. team/user 예약 성공, client config 는 gen>0 에서 부재·무증거 → 재검증 진입
    2. 재검증이 client cap 을 재수화하는 직후 두 번째 무효화가 generation 을 올리고
       config 와 부재 표지를 함께 지움
    3. 재시도는 config_present=False + 무증거 — 수정 전: 앱 스코프를 조용히 생략하고
       team/user 예약만 반환. 수정 후: team/user 예약을 한 번만 환불하고 503.
    """
    from decimal import Decimal
    from pathlib import Path

    from app.services.budget_service import BudgetBackendUnavailableError
    from app.services.lua_loader import LuaScriptLoader

    scripts = Path(__file__).parents[2] / "src" / "app" / "redis_scripts"
    LuaScriptLoader._scripts["budget_reserve"] = (scripts / "budget_reserve.lua").read_text()
    LuaScriptLoader._scripts["budget_settle"] = (scripts / "budget_settle.lua").read_text()

    redis = fake_redis
    uid, tid, client, period = "u1", "t1", "claude-code", "2026-05"
    await redis.set(budget_generation_key("user", uid), "1")
    await redis.set(
        f"budget:config:team:{{{tid}}}",
        json.dumps({"limit_usd": "100", "policy": "hard_block", "thresholds": [80], "_gen": "0"}),
    )
    await redis.set(
        f"budget:config:user:{{{uid}}}",
        json.dumps({"limit_usd": "100", "policy": "hard_block", "thresholds": [80], "_gen": "1"}),
    )

    client_key = f"budget:config:user:{{{uid}}}:{client}"

    async def _rehydrate_then_second_invalidation(self, redis, db, user_id, client_name):
        # 정본 재확인 성공 — cap 을 쓴다…
        await redis.set(
            client_key,
            json.dumps({"limit_usd": "50", "policy": "hard_block", "thresholds": [80], "_gen": "1"}),
        )
        # …그리고 즉시 두 번째 무효화가 generation 을 올리고 증거를 지운다
        await _bump_and_delete(redis, client_key)

    monkeypatch.setattr(
        BudgetService, "_hydrate_client_config_cache", _rehydrate_then_second_invalidation
    )

    class _Factory:
        def __call__(self):
            return self
        async def __aenter__(self):
            return object()
        async def __aexit__(self, *exc):
            return False

    svc = BudgetService()
    with pytest.raises(BudgetBackendUnavailableError):
        await svc.reserve_budget(
            redis, uid, tid, period, Decimal("1"), "req-second-invalidation",
            client=client, session_factory=_Factory(),
        )

    # 커밋됐던 team/user 예약은 정확히 한 번만 환불돼 0 으로 돌아와야 한다
    assert float(await redis.get(f"budget:team:{{{tid}}}:{period}") or 0) == 0.0
    assert float(await redis.get(f"budget:user:{{{uid}}}:{period}") or 0) == 0.0


@pytest.mark.asyncio
@pytest.mark.parametrize("row_kind", ["no-row", "d-only"])
async def test_reserve_team_absence_at_current_nonzero_generation_returns_unset(
    fake_redis, row_kind
):
    """현재 generation 의 정본 조회가 팀 총한도 부재를 증명하면 429 unset 을 유지한다."""
    from decimal import Decimal

    from app.services.budget_service import BudgetBackendUnavailableError

    _load_reserve_scripts()
    redis = fake_redis
    uid, tid, period = "u1", "t1", "2026-05"
    team_gen = budget_generation_key("team", tid)
    team_config_key = f"budget:config:team:{{{tid}}}"
    await redis.set(team_gen, "1")

    row = None if row_kind == "no-row" else _config(None)
    db = AsyncMock()
    db.execute = AsyncMock(return_value=_db_result(row))

    svc = BudgetService()
    with pytest.raises(PermissionError, match="team_budget_unset") as exc_info:
        await svc.reserve_budget(
            redis, uid, tid, period, Decimal("1"), f"req-team-absent-{row_kind}",
            session_factory=_SessionFactory(db),
        )

    assert not isinstance(exc_info.value, BudgetBackendUnavailableError)
    assert db.execute.await_count == 1
    assert await redis.get(team_config_key) is None


@pytest.mark.asyncio
async def test_reserve_team_absence_second_invalidation_before_retry_fails_closed(fake_redis):
    """정본 조회 뒤 팀 generation 이 다시 움직였다면 그 부재 관측은 현재 증거가 아니다."""
    from decimal import Decimal

    from app.services.budget_service import BudgetBackendUnavailableError

    reserve_script = _load_reserve_scripts()
    redis = fake_redis
    uid, tid, period = "u1", "t1", "2026-05"
    team_gen = budget_generation_key("team", tid)
    team_config_key = f"budget:config:team:{{{tid}}}"
    await redis.set(team_gen, "1")

    db = AsyncMock()
    db.execute = AsyncMock(return_value=_db_result(None))

    original_eval = redis.eval
    reserve_evals = 0

    async def eval_with_second_invalidation(script, *args):
        nonlocal reserve_evals
        if script == reserve_script:
            reserve_evals += 1
            if reserve_evals == 2:
                # 재검증은 gen=1 을 관측했다. 재시도 직전의 두 번째 무효화는
                # 그 관측을 stale 하게 만들어야 한다.
                await redis.incr(team_gen)
                await redis.delete(team_config_key)
        return await original_eval(script, *args)

    redis.eval = eval_with_second_invalidation

    svc = BudgetService()
    with pytest.raises(BudgetBackendUnavailableError):
        await svc.reserve_budget(
            redis, uid, tid, period, Decimal("1"), "req-team-second-invalidation",
            session_factory=_SessionFactory(db),
        )

    assert reserve_evals == 2
    assert db.execute.await_count == 1


@pytest.mark.asyncio
async def test_reserve_team_zero_cap_at_nonzero_generation_still_blocks(fake_redis):
    """명시적 0 팀 캡은 '없음' 이 아니라 실제 차단 캡이다."""
    from decimal import Decimal

    from app.services.budget_service import BudgetBackendUnavailableError

    _load_reserve_scripts()
    redis = fake_redis
    uid, tid, period = "u1", "t1", "2026-05"
    team_gen = budget_generation_key("team", tid)
    team_config_key = f"budget:config:team:{{{tid}}}"
    await redis.set(team_gen, "1")

    db = AsyncMock()
    db.execute = AsyncMock(return_value=_db_result(_config("0")))

    svc = BudgetService()
    with pytest.raises(PermissionError, match="team_budget_exceeded") as exc_info:
        await svc.reserve_budget(
            redis, uid, tid, period, Decimal("1"), "req-team-zero-cap",
            session_factory=_SessionFactory(db),
        )

    assert not isinstance(exc_info.value, BudgetBackendUnavailableError)
    cached = json.loads(await redis.get(team_config_key))
    assert cached["limit_usd"] == "0"


@pytest.mark.asyncio
async def test_reserve_team_process_snapshot_is_not_proof_when_revalidation_fails(
    fake_redis, monkeypatch
):
    """프로세스 캐시의 ABSENT 스냅샷만으로는 이번 재검증의 authoritative 부재가 아니다."""
    from decimal import Decimal

    from sqlalchemy.exc import SQLAlchemyError

    from app.services import budget_degraded as bd
    from app.services.budget_service import BudgetBackendUnavailableError

    _load_reserve_scripts()
    redis = fake_redis
    uid, tid, period = "u1", "t1", "2026-05"
    team_gen = budget_generation_key("team", tid)
    await redis.set(team_gen, "1")

    pk = bd.DEGRADED.policy.team_key(tid)
    monkeypatch.setattr(bd.DEGRADED.policy.cache, "ttl", -1.0)
    bd.DEGRADED.policy.put(pk, None, generation="1")

    db = AsyncMock()
    db.execute = AsyncMock(side_effect=SQLAlchemyError("db down"))

    svc = BudgetService()
    with pytest.raises(BudgetBackendUnavailableError):
        await svc.reserve_budget(
            redis, uid, tid, period, Decimal("1"), "req-team-unproven-snapshot",
            session_factory=_SessionFactory(db),
        )

    assert db.execute.await_count == 1
