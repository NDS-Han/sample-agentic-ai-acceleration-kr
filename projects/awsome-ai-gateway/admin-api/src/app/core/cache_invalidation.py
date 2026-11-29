# Copyright 2026 © Amazon.com and Affiliates: This deliverable is considered Developed Content as defined in the AWS Service Terms.

from __future__ import annotations

import uuid
from datetime import datetime, timezone

import redis.asyncio as aioredis
import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.audit import CacheInvalidationFailure

logger = structlog.get_logger()

#: gateway-proxy subscribes here and evicts its in-process auth caches (wave 1).
GATEWAY_AUTH_INVALIDATION_CHANNEL = "gateway:auth:invalidate"
_VK_KEY_PREFIXES = ("key:cache:vk:", "key:vk:")


async def publish_gateway_auth_invalidation(
    redis, keys: list[str] | None = None, *, user_ids: list[str] | None = None
) -> None:
    """Tell gateway pods to drop local auth entries for these VKs/users. Best-effort.

    The gateway re-validates against Redis/DB on every request while those are healthy;
    its local copy is a TTL cache + last-known-good fallback. This message makes
    revocations/entitlement changes also clear that fallback immediately. If the publish
    fails, the gateway's TTL (``auth_local_cache_ttl_sec``) bounds the staleness.
    """
    hashes = sorted({
        k[len(p):] for k in (keys or []) for p in _VK_KEY_PREFIXES if k.startswith(p)
    })
    users = sorted({str(u) for u in (user_ids or [])})
    if not hashes and not users:
        return
    try:
        import json as _json

        await redis.publish(
            GATEWAY_AUTH_INVALIDATION_CHANNEL,
            _json.dumps({"key_hashes": hashes, "user_ids": users}),
        )
    except Exception:
        logger.warning("gateway_auth_invalidation_publish_failed", keys=len(hashes),
                       users=len(users))


#: gateway-proxy subscribes here and evicts its in-process model/catalog cache (wave 1d).
GATEWAY_MODEL_INVALIDATION_CHANNEL = "gateway:model:invalidate"


def _model_invalidation_payload(keys: list[str] | None = None,
                                pattern: str | None = None) -> dict | None:
    """Map the Redis keys admin-api DELs to the gateway's local model-cache scopes.

    ``model:{alias}`` / ``model:pmid:{pmid}`` / ``model:nx:{ref}`` / ``model:nx:*:{ref}``
    → ref; ``model:list`` → the list; ``routing_profile:{client}[:stale]`` → client.
    Other keys (auth, budget, …) → None (no message).
    """
    refs: set[str] = set()
    clients: set[str] = set()
    model_list = False
    for k in [*(keys or []), *([pattern] if pattern else [])]:
        if not isinstance(k, str):
            continue
        if k == "model:list":
            model_list = True
        elif k.startswith("model:nx:"):
            ref = k[len("model:nx:"):]
            if ref.startswith("*:"):
                ref = ref[2:]
            refs.add(ref)
        elif k.startswith("model:pmid:"):
            refs.add(k[len("model:pmid:"):])
        elif k.startswith("model:"):
            refs.add(k[len("model:"):])
        elif k.startswith("routing_profile:"):
            c = k[len("routing_profile:"):]
            if c.endswith(":stale"):
                c = c[: -len(":stale")]
            if c and "*" not in c:
                clients.add(c)
    refs = {r for r in refs if r and "*" not in r}
    if not refs and not clients and not model_list:
        return None
    return {"model_refs": sorted(refs), "model_list": model_list,
            "routing_clients": sorted(clients)}


async def publish_gateway_model_invalidation(
    redis, keys: list[str] | None = None, *, pattern: str | None = None
) -> None:
    """Tell gateway pods to drop local model/catalog entries for these keys. Best-effort.

    Sent after the Redis DEL, from the same place (post-commit). If the publish fails, the
    gateway's background refresh (``model_cache_refresh_sec``) bounds the staleness.
    """
    payload = _model_invalidation_payload(keys, pattern)
    if payload is None:
        return
    try:
        import json as _json

        await redis.publish(GATEWAY_MODEL_INVALIDATION_CHANNEL, _json.dumps(payload))
    except Exception:
        logger.warning("gateway_model_invalidation_publish_failed",
                       refs=len(payload["model_refs"]),
                       clients=len(payload["routing_clients"]))



# Budget policy coherence fence. The generation key shares the owner hash tag
# with every config/usage key of that owner, so Redis Cluster keeps the fence
# and the keys it guards in one hash slot.
_BUDGET_USER_CONFIG_RE = __import__("re").compile(
    r"^budget:config:user:\{([^{}]+)\}(?::([^:]+))?$"
)
_BUDGET_TEAM_CONFIG_RE = __import__("re").compile(
    r"^budget:config:team:\{([^{}]+)\}$"
)
_BUDGET_GEN_PREFIX = "budgetcfg:"
_BUDGET_BUMP_DEL_LUA = """
local gen = redis.call('INCR', KEYS[1])
for i = 2, #KEYS do
  redis.call('DEL', KEYS[i])
end
return gen
"""


def budget_generation_key_for_config(key: str) -> str | None:
    """Return the per-owner generation fence key for a budget config key."""
    m = _BUDGET_USER_CONFIG_RE.match(key)
    if m:
        return f"budget:configgen:user:{{{m.group(1)}}}"
    m = _BUDGET_TEAM_CONFIG_RE.match(key)
    if m:
        return f"budget:configgen:team:{{{m.group(1)}}}"
    return None


def budget_invalidation_keys_for_config(key: str) -> list[str]:
    """Config key plus the negative markers guarded by the same owner fence."""
    keys = [key]
    m = _BUDGET_USER_CONFIG_RE.match(key)
    if m:
        uid, client = m.group(1), m.group(2)
        if client:
            keys.append(f"budget:config:user:{{{uid}}}:{client}:none")
        else:
            keys.append(f"budget:config:user:{{{uid}}}:none")
    return keys


def budget_invalidation_groups(keys: list[str]) -> tuple[dict[str, list[str]], list[str]]:
    """Group budget config invalidations by owner fence; return (groups, other)."""
    groups: dict[str, list[str]] = {}
    other: list[str] = []
    for key in keys:
        gen = budget_generation_key_for_config(key)
        if gen is None:
            other.append(key)
            continue
        bucket = groups.setdefault(gen, [])
        for k in budget_invalidation_keys_for_config(key):
            if k not in bucket:
                bucket.append(k)
    return groups, other




_TEAM_COMMIT_UPDATE_LUA = """
local cur = redis.call('GET', KEYS[1]) or '0'
local newgen = redis.call('INCR', KEYS[1])
redis.call('DEL', KEYS[2])
if cur == ARGV[1] then
  local payload = string.gsub(ARGV[2], '__GEN__', tostring(newgen))
  redis.call('SET', KEYS[2], payload, 'EX', tonumber(ARGV[3]))
  return 1
end
return 0
"""

_TEAM_PUBLISH_IF_UNRACED_LUA = """
local cur = tonumber(redis.call('GET', KEYS[1]) or '0')
local expected = tonumber(ARGV[1]) or 0
if cur ~= expected and (ARGV[4] ~= '1' or cur ~= expected + 1) then
  return 0
end
local payload = string.gsub(ARGV[2], '__GEN__', tostring(cur))
redis.call('SET', KEYS[2], payload, 'EX', tonumber(ARGV[3]))
return 1
"""


async def read_budget_generation_fence(redis, config_key: str) -> str | None:
    """Sample the owner fence before a budget mutation is committed.

    ``None`` means Redis could not be read — callers must skip the positive
    warm write but still attempt (and record) the invalidation action.
    """
    gen = budget_generation_key_for_config(config_key)
    if gen is None:
        return None
    try:
        raw = await redis.get(gen)
    except Exception:
        return None
    if isinstance(raw, bytes):
        raw = raw.decode()
    return str(raw or "0")


async def publish_team_config_if_unraced(redis, config_key: str,
                                         payload_template: str,
                                         expected_generation: str | None,
                                         ttl: int,
                                         *,
                                         allow_own_increment: bool = False) -> bool:
    """Publish an absolute team config only while no newer owner generation exists.

    Warm/startup writes do not own any invalidation increment, so only an
    unchanged fence may publish. Mutation-time warm writes use the combined
    INCR+DEL+publish action instead of this helper; accepting expected+1 here
    would make an unrelated single invalidation indistinguishable from the
    writer's own increment.
    """
    if expected_generation is None:
        return False
    gen = budget_generation_key_for_config(config_key)
    if gen is None:
        return False
    ok = await redis.eval(
        _TEAM_PUBLISH_IF_UNRACED_LUA, 2, gen, config_key,
        str(expected_generation), payload_template, str(ttl),
        "1" if allow_own_increment else "0",
    )
    return bool(ok)


async def bump_budget_generation_and_delete(redis, keys: list[str]) -> None:
    """Atomically bump the owner fence and DEL all keys guarded by it.

    The Lua script is the whole post-commit invalidation action for budget
    config keys: generation increment and DEL are indivisible, so a reader can
    never observe the old generation together with the missing config and
    republish a stale DB snapshot as if it were current.
    """
    groups, _ = budget_invalidation_groups(keys)
    for gen, grouped in groups.items():
        await redis.eval(_BUDGET_BUMP_DEL_LUA, len(grouped) + 1, gen, *grouped)


class CacheInvalidationManager:
    """Best-effort Redis DEL with failure logging and manual retry support."""

    def __init__(self, redis: aioredis.Redis) -> None:
        self._redis = redis

    async def invalidate(
        self,
        keys: list[str],
        *,
        session: AsyncSession | None = None,
    ) -> None:
        """Delete Redis cache keys. On failure, log to cache_invalidation_failures table."""
        if not keys:
            return

        budget_groups, plain_keys = budget_invalidation_groups(keys)

        # Plain keys keep the legacy DEL behaviour. Budget config keys are
        # different: INCR(owner fence)+DEL must be one action, and failure of
        # that whole action is what the recovery table records.
        for key in plain_keys:
            try:
                await self._redis.delete(key)
                logger.debug("cache.invalidated", key=key)
            except Exception:
                logger.warning("cache.invalidation_failed", key=key, exc_info=True)
                if session:
                    await self._record_failure(session, key)

        for gen, grouped in budget_groups.items():
            try:
                await self._redis.eval(
                    _BUDGET_BUMP_DEL_LUA, len(grouped) + 1, gen, *grouped
                )
                logger.debug("cache.invalidated_budget_generation", key=gen, keys=len(grouped))
            except Exception:
                logger.warning("cache.budget_invalidation_failed", key=gen, exc_info=True)
                if session:
                    await self._record_failure(
                        session,
                        f"{_BUDGET_GEN_PREFIX}{gen}",
                        context={"keys": list(grouped)},
                    )

        await publish_gateway_auth_invalidation(self._redis, keys)
        await publish_gateway_model_invalidation(self._redis, keys)

    async def invalidate_pattern(
        self,
        pattern: str,
        *,
        session: AsyncSession | None = None,
    ) -> int:
        """Delete all Redis keys matching ``pattern`` via SCAN+DEL. Returns deleted count.

        Use for fan-out invalidation when a single source-of-truth update should
        invalidate many cached keys (e.g. one rate-limit policy change → all
        per-model cache entries for that user/team). On failure, logs the
        pattern as a single failure entry; partial deletes are not rolled back.
        """
        try:
            deleted = await self._scan_delete(pattern)
            logger.debug("cache.invalidated_pattern", pattern=pattern, deleted=deleted)
        except Exception:
            logger.warning("cache.invalidation_pattern_failed", pattern=pattern, exc_info=True)
            if session is not None:
                await self._record_failure(session, f"pattern:{pattern}")
            deleted = 0
        await publish_gateway_model_invalidation(self._redis, pattern=pattern)
        return deleted

    async def _scan_delete(self, pattern: str) -> int:
        """SCAN+DEL — 예외를 삼키지 않아 retry 경로에서도 쓸 수 있다."""
        deleted = 0
        async for key in self._redis.scan_iter(match=pattern, count=200):
            await self._redis.delete(key)
            deleted += 1
        return deleted

    async def retry_failed(
        self,
        session: AsyncSession,
        *,
        vk_decrypt=None,
    ) -> int:
        """Retry all unresolved cache invalidation failures. Returns count of resolved.

        ``vk_decrypt``: ``vkrev:<key_id>`` 실패행의 해시 재계산용 복호화 callable
        (``bytes -> str``). None 이면 그 유형은 매번 실패로 retry_count 만 늘고
        암호키(extra_keys)가 배선된 프로세스가 드레인할 때까지 대기한다.
        """
        from sqlalchemy import select

        # LIMIT + 재시도 횟수 상한 — 무제한 조회는 한 요청이 모든 미해소
        # 실패를 들고 와 retry 폭풍/장기 트랜잭션을 만든다(R21 S9).
        # 영구 실패 키는 retry_count 상한 이후 매 요청 재시도하지 않는다.
        stmt = (
            select(CacheInvalidationFailure)
            .where(CacheInvalidationFailure.resolved_at.is_(None))
            .where(CacheInvalidationFailure.retry_count < 100)
            .order_by(CacheInvalidationFailure.failed_at)
            .limit(500)
            # SKIP LOCKED — 스케줄러와 수동 호출이 동시에 돌면 같은 미해소 행을
            # 둘이 잡아 DEL 을 이중 실행한다(R21 r2).
            .with_for_update(skip_locked=True)
        )
        result = await session.execute(stmt)
        failures = result.scalars().all()

        resolved_count = 0
        for failure in failures:
            try:
                # cache_key 에는 실패 유형이 접두어로 박혀 있다 — 리터럴 DEL 로
                # "해소" 처리하면 진짜 대상 키들은 stale 한 채로 남는다(R16-V8).
                await self._retry_one(failure, session=session, vk_decrypt=vk_decrypt)
                failure.resolved_at = datetime.now(timezone.utc)
                resolved_count += 1
                logger.info("cache.retry_resolved", key=failure.cache_key)
            except Exception:
                failure.retry_count += 1
                failure.last_retry_at = datetime.now(timezone.utc)
                logger.warning("cache.retry_failed", key=failure.cache_key, retry_count=failure.retry_count)

        return resolved_count

    async def _retry_one(
        self,
        failure: CacheInvalidationFailure,
        *,
        session: AsyncSession | None = None,
        vk_decrypt=None,
    ) -> None:
        """실패 유형별 재시도 — pattern:/swap:/vkrev: 접두어를 복원해 실행한다."""
        key = failure.cache_key
        if key.startswith("vkrev:"):
            # 폐기는 커밋됐지만 해시를 못 구해 key:vk DEL 을 못 한 행 —
            # context.enc_hex 를 복호화해 sha256 → 두 캐시키 DEL.
            # 행이 purge 돼도 enc 가 context 에 있으므로 재시도 가능하다.
            if vk_decrypt is None:
                raise RuntimeError("vkrev retry needs vk_decrypt")
            enc_hex = (failure.context or {}).get("enc_hex")
            if not enc_hex:
                raise RuntimeError(f"vkrev retry missing enc_hex: {key}")
            import hashlib as _hl

            raw = vk_decrypt(bytes.fromhex(enc_hex))
            h = _hl.sha256(raw.encode()).hexdigest()
            keys = [f"key:vk:{h}", f"key:cache:vk:{h}"]
            team_id = (failure.context or {}).get("team_id")
            if team_id:
                # 역인덱스의 유령 멤버도 정리 — 읽기 경로의 EXISTS 필터가
                # 방어하지만 셋이 불필요하게 커지는 걸 막는다.
                await self._redis.srem(f"team:vk_hashes:{team_id}", h)
            await self._redis.delete(*keys)
            return
        if key.startswith("pattern:"):
            await self._scan_delete(key[len("pattern:"):])
            await publish_gateway_model_invalidation(self._redis, pattern=key[len("pattern:"):])
            return
        if key.startswith("swap:"):
            spec = key[len("swap:"):]
            old_key, new_key = spec.split("->", 1)
            members = (failure.context or {}).get("members") or []
            if not members:
                # 멤버 목록을 모르는 구형 실패행은 재시도 불가 — 예외로 두고
                # unresolved 상태를 유지해 수동 처리 대상으로 남긴다.
                raise RuntimeError(
                    f"swap retry needs member list: {key}"
                )
            pipe = self._redis.pipeline(transaction=False)
            pipe.srem(old_key, *members)
            pipe.sadd(new_key, *members)
            await pipe.execute()
            return
        if key.startswith(_BUDGET_GEN_PREFIX):
            gen = key[len(_BUDGET_GEN_PREFIX):]
            keys = list((failure.context or {}).get("keys") or [])
            if not keys:
                raise RuntimeError(f"budget invalidation retry missing keys: {key}")
            publish = (failure.context or {}).get("team_publish")
            if publish is not None:
                await self._redis.eval(
                    _TEAM_COMMIT_UPDATE_LUA, 2, gen, keys[0],
                    str((failure.context or {}).get("expected_generation", "0")),
                    publish,
                    str((failure.context or {}).get("ttl", 300)),
                )
            else:
                await self._redis.eval(
                    _BUDGET_BUMP_DEL_LUA, len(keys) + 1, gen, *keys
                )
            return
        # Legacy rows contain the raw config key. Retrying them must replay the
        # atomic bump+DEL action, not degrade to a DEL alone.
        if budget_generation_key_for_config(key):
            await bump_budget_generation_and_delete(self._redis, [key])
        else:
            await self._redis.delete(key)
        await publish_gateway_model_invalidation(self._redis, [key])

    async def invalidate_team_config_with_publish(
        self,
        *,
        config_key: str,
        payload_template: str,
        expected_generation: str | None,
        ttl: int,
    ) -> None:
        """Post-commit team update as one action: bump+DEL+(conditional) publish.

        If a newer generation is already present, the invalidation still happens
        but the older commit's payload is not published; the gateway rehydrates
        the newest DB row on the next miss. Failure records payload/fence context
        so recovery replays the whole action rather than degrading to DEL alone.
        """
        gen = budget_generation_key_for_config(config_key)
        if gen is None:
            raise RuntimeError("team budget commit update needs a generation key")
        # Fence sampling may have failed before the commit while Redis was down.
        # The post-commit action must still be attempted (and failure recorded):
        # use an impossible fence so the script performs INCR+DEL but cannot
        # publish a positive payload whose baseline is unknown.
        expected = str(expected_generation) if expected_generation is not None else "__unknown__"
        try:
            await self._redis.eval(
                _TEAM_COMMIT_UPDATE_LUA, 2, gen, config_key,
                expected, payload_template, str(ttl),
            )
        except Exception:
            logger.warning("cache.team_budget_commit_update_failed", key=gen, exc_info=True)
            from app.core.db import AsyncSessionLocal

            async with AsyncSessionLocal() as s2:
                await self._record_failure(
                    s2,
                    f"{_BUDGET_GEN_PREFIX}{gen}",
                    context={
                        "keys": [config_key],
                        "team_publish": payload_template,
                        "expected_generation": expected,
                        "ttl": ttl,
                    },
                )
                await s2.commit()
            raise

    async def live_vk_hashes(self, team_id: uuid.UUID) -> list[str]:
        """``team:vk_hashes:{tid}`` 역인덱스에서 **살아있는** VK 해시만 반환한다.

        멤버는 발급 시 sadd 되고 폐기·만료·팀이동 시 srem 되지만, 자연 TTL 만료는
        아무도 srem 하지 않아 집합이 무한히 자란다(죽은 해시가 smembers 마다
        재처리된다). 읽는 지점에서 ``key:vk:{h}`` EXISTS 를 한 파이프라인으로
        확인해 죽은 멤버를 srem 정리 — self-healing 으로 상한을 둔다.
        읽기 실패 시 빈 리스트(호출부는 TTL 자연 만료에 맡긴다).
        """
        index_key = f"team:vk_hashes:{team_id}"
        try:
            raw = await self._redis.smembers(index_key)
            members = [
                m.decode() if isinstance(m, bytes) else m for m in raw
            ]
            if not members:
                return []
            pipe = self._redis.pipeline(transaction=False)
            for h in members:
                pipe.exists(f"key:vk:{h}")
            alive = await pipe.execute()
            dead = [h for h, ok in zip(members, alive) if not ok]
            if dead:
                try:
                    await self._redis.srem(index_key, *dead)
                except Exception:
                    logger.warning(
                        "vk_reverse_index.srem_failed",
                        team_id=str(team_id), exc_info=True,
                    )
            return [h for h, ok in zip(members, alive) if ok]
        except Exception:
            logger.warning(
                "vk_reverse_index.read_failed", team_id=str(team_id), exc_info=True,
            )
            return []

    async def swap_reverse_index_membership(
        self,
        *,
        old_key: str,
        new_key: str,
        members: list[str],
        session: AsyncSession | None = None,
    ) -> None:
        """SREM old_key + SADD new_key in one pipeline. Failure → audit + raise."""
        if not members:
            return
        try:
            pipe = self._redis.pipeline(transaction=False)
            pipe.srem(old_key, *members)
            pipe.sadd(new_key, *members)
            await pipe.execute()
        except Exception:
            logger.warning(
                "cache.swap_reverse_index_failed",
                old_key=old_key,
                new_key=new_key,
                member_count=len(members),
                exc_info=True,
            )
            if session is not None:
                # 멤버 목록을 함께 기록해 retry_failed 가 SREM/SADD 를 재실행
                # 할 수 있게 한다 — 없으면 swap 실패행은 재시도 불가로 남는다.
                await self._record_failure(
                    session,
                    f"swap:{old_key}->{new_key}",
                    context={"members": list(members)},
                )
            raise

    async def _record_failure(
        self,
        session: AsyncSession,
        cache_key: str,
        *,
        context: dict | None = None,
    ) -> None:
        entry = CacheInvalidationFailure(
            id=uuid.uuid4(),
            cache_key=cache_key,
            failed_at=datetime.now(timezone.utc),
            retry_count=0,
            context={"source": "admin-api", **(context or {})},
        )
        session.add(entry)


async def invalidate_after_commit(
    session: AsyncSession,
    cache_mgr: CacheInvalidationManager,
    keys: list[str] | None = None,
    *,
    pattern: str | None = None,
    extra: list | None = None,
) -> None:
    """cache DEL 을 ``session`` 의 커밋 이후로 지연한다 (R4: commit-전 DEL race).

    왜 DEL 도 미뤄야 하는가 — CommittingRoute 는 핸들러 반환 후에 commit 한다.
    DEL→commit 창에 게이트웨이 요청이 cache-miss 로 들어오면 **아직 커밋 안 된**
    구 정책 행을 읽어 ≤TTL 동안 재캐시한다: 방금 내린 예산/끈 모델이 수 분간
    살아있는다(R3-8 부류 — team/user allowed-models·apps·routing 은 이미
    post-commit 패턴). 롤백 자가치유 논리는 **rollback 케이스**만 커버하고
    이 commit-성공 재캐시 창은 커버하지 못한다.

    실패 기록(``cache_invalidation_failures``)은 요청 세션과 경합하지 않도록
    별도 세션에서 커밋한다 — 지연 콜백은 ``asyncio.create_task`` 로 응답 경로와
    동시에 실행될 수 있고 AsyncSession 은 태스크 간 공유가 불가능하다.
    세션이 이벤트를 지원하지 않으면(mock 테스트) 즉시 실행해 기존 동작을 유지.

    ``extra``: DEL 이후 같은 타이밍에 실행할 부가 Redis 연산 callable 목록
    (예: per-app 키 직접 DEL, 역인덱스 srem). 실패해도 로그만 남기고 계속한다.
    """
    from app.core.budget_cache import defer_redis_write_until_commit
    from app.core.db import AsyncSessionLocal

    async def _do() -> None:
        try:
            async with AsyncSessionLocal() as s2:
                if keys:
                    await cache_mgr.invalidate(keys, session=s2)
                if pattern:
                    await cache_mgr.invalidate_pattern(pattern, session=s2)
                await s2.commit()
        except Exception:
            logger.warning("cache.deferred_invalidate_failed", exc_info=True)
        for op in extra or []:
            try:
                await op()
            except Exception:
                logger.warning("cache.deferred_op_failed", exc_info=True)

    await defer_redis_write_until_commit(session, _do)
