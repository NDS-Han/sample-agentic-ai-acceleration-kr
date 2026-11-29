# Copyright 2026 © Amazon.com and Affiliates: This deliverable is considered Developed Content as defined in the AWS Service Terms.

"""Router-level rate limit enforcement (pre-reserve/post-settle 배선).

라우터(bedrock.py / openai_compat.py)가 `model_config` 해결 직후 호출.
이 모듈이 다음을 수행:
    1. 요청 body에서 max_tokens/추정 input tokens 추출
    2. 예약 토큰 계산 (`estimate_reserved_tokens`)
    3. 3-스코프 RPM 체크
    4. 3-스코프 TPM 체크 (pre-reserve)
    5. 거부 시 429 JSONResponse 반환 / 통과 시 state에 settle용 정보 주입

Step 5에서 `_load_scope_limits()`를 `model.rate_limit_configs` DB 조회로 교체 예정.
현재는 FR-4.1 배선 검증용 기본값 사용.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import time
from decimal import Decimal

import structlog
from fastapi.responses import JSONResponse

from app.config import get_settings
from app.observability.provider_metrics import record_rate_limit_hit
from app.schemas.domain import AuthContext, BudgetStatus, DegradationLevel, ModelConfigSchema
from app.schemas.errors import anthropic_error
from app.services.rate_limit_config_loader import (
    AllScopeLimits,
    ScopeLimits,
    load_all_scope_limits,
)
from app.services.rate_limit_scope import (
    GLOBAL_WILDCARD,
    RateLimitScope,
    ScopeDescriptor,
    build_scope_descriptors,
    estimate_reserved_tokens,
)
from app.services.rate_limit_service import RateLimitService

logger = structlog.get_logger(__name__)

# 모델별 기본 max_output 상한 (Anthropic spec 기준 대체값).
_DEFAULT_MAX_OUTPUT = 4096

# 간단 추정: 평균 bytes per token (Bedrock count_tokens 호출 비용 회피).
# tiktoken/Anthropic tokenizer 반영은 추후 정확도 튜닝 단계에서.
_BYTES_PER_TOKEN = 4


def _extract_max_output(body: dict) -> int:
    """요청 body에서 max output 토큰 추출 (Bedrock/OpenAI/Responses 공통 필드).

    max_output_tokens 는 OpenAI **Responses API**(Codex/GPT-5.x) 필드 — 빠지면
    Codex 요청이 _DEFAULT_MAX_OUTPUT(4096)로 과대 예약돼 거짓 TPM/CPM throttle 유발.

    여러 필드가 동시에 있으면 **최댓값**을 쓴다 — 예약은 과대 쪽이 안전하고,
    max_tokens=1 + max_output_tokens=32k 같은 조합에서 앞 필드만 보면
    예약이 실제 출력 한도를 밑돌아 하드캡이 샌다. Converse 는 한도가
    ``inferenceConfig.maxTokens`` 에 중첩돼 있다.
    """
    candidates: list[int] = []
    for key in ("max_tokens", "max_completion_tokens", "max_new_tokens", "max_output_tokens"):
        value = body.get(key)
        if isinstance(value, int) and value > 0:
            candidates.append(value)
    nested = body.get("inferenceConfig")
    if isinstance(nested, dict):
        value = nested.get("maxTokens")
        if isinstance(value, int) and value > 0:
            candidates.append(value)
    return max(candidates) if candidates else _DEFAULT_MAX_OUTPUT


# 이미지 블록의 보수적 토큰 상한 — Anthropic 최대 해상도(~1568px) 기준
# 실청구는 대부분 1.6k 이하라 3.5k 는 안전한 상한이다. base64 길이로 추정하면
# 1MB 이미지가 ~330k 토큰으로 둔갑해 정상 요청이 TPM/CPM 에 막힌다(E2E S2-6).
_TOKENS_PER_IMAGE = 3500

# PDF 등 document 블록 — base64 길이에서 과금 근사. 텍스트 PDF 는 페이지당
# ~2.5k 토큰, base64 는 원문의 ~4/3 배라 chars/27 ≈ 1KB→~37토큰(50KB/페이지
# 상정). 스캔본은 페이지 이미지로 더 비싸므로 부족분은 이미지 근사와 병합.
_BASE64_CHARS_PER_DOC_TOKEN = 27


def _sanitize_media_blocks(node, media_tokens: list[int]):
    """base64 미디어를 과금 근사 토큰으로 치환한 복사본을 만든다."""
    if isinstance(node, dict):
        ntype = node.get("type")
        source = node.get("source")
        if ntype == "image":
            # Anthropic Messages — source.base64/data
            media_tokens[0] += _TOKENS_PER_IMAGE
            return {k: _sanitize_media_blocks(v, media_tokens)
                    for k, v in node.items() if k != "source"}
        if ntype in ("image_url", "input_image"):
            # OpenAI chat(image_url 블록) / Responses(input_image — image_url 이
            # data URI 문자열) — 양쪽 다 페이로드가 커지는 필드를 통째로 뺀다.
            media_tokens[0] += _TOKENS_PER_IMAGE
            return {k: _sanitize_media_blocks(v, media_tokens)
                    for k, v in node.items()
                    if k not in ("image_url", "source")}
        if ntype == "document" and isinstance(source, dict) and isinstance(
            source.get("data"), str
        ):
            media_tokens[0] += max(2000, len(source["data"]) // _BASE64_CHARS_PER_DOC_TOKEN)
            return {k: _sanitize_media_blocks(v, media_tokens)
                    for k, v in node.items() if k != "source"}
        return {k: _sanitize_media_blocks(v, media_tokens) for k, v in node.items()}
    if isinstance(node, list):
        return [_sanitize_media_blocks(i, media_tokens) for i in node]
    return node


_INTERNAL_BODY_PREFIX = "_gw_"


def strip_internal_body_fields(body):
    """클라이언트 바디에서 게이트웨이 내부 필드(``_gw_*``)를 제거한다.

    ``_gw_admission_input_mult``/``_add`` 는 웹서치 루프가 입장심사용 복사본에만
    심는 내부 배수·가산이다 — 스트립 없이는 클라이언트가 같은 키를 보내
    ``estimated_input_billing = (est - add) // mult`` 를 수축시켜 연결 끊김/
    무usage 폴백 과금을 0 으로 디플레이트할 수 있다(18차 리뷰 F-1).
    라우터의 ``json.loads`` 직후에 적용하고, ``conservative_admission_body`` 는
    입력에서 한 번 스트립한 뒤 자기 값을 심는다.
    """
    if not isinstance(body, dict):
        return body
    return {k: v for k, v in body.items()
            if not (isinstance(k, str) and k.startswith(_INTERNAL_BODY_PREFIX))}


def _estimate_input_tokens(body: dict) -> int:
    """body 전체 문자열 길이 기반 보수적 추정.

    정확한 카운팅은 tokenizer 필요하나 reserve는 과대 예약이 허용되므로
    문자 계열별 상한으로 잡는다 — ASCII 는 ~4자/토큰, 비ASCII(한국어·CJK·
    이모지)는 ~1자/토큰까지 낼 수 있어 예전 bytes/4 는 한국어 프롬프트를
    0.75토큰/자로 과소 추정해 예약이 실입력 아래로 샜다. post-settle에서
    차액 환불되므로 과대 쪽이 안전하다.
    """
    media_tokens = [0]
    sanitized = _sanitize_media_blocks(body, media_tokens)
    try:
        serialized = json.dumps(sanitized, ensure_ascii=False)
    except Exception:
        # 직렬화 실패 폴백에도 심사 배수·가산을 적용해야 호출측의 역산
        # (subtract add, divide mult) 이 정확히 폴백값을 복원한다 — 미적용
        # 시 max(0, 4096-add)//mult ≈ 0 으로 과소청구됐다(R20 round-3 N-6).
        _mult = body.get("_gw_admission_input_mult")
        _add = body.get("_gw_admission_input_add")
        fallback = _DEFAULT_MAX_OUTPUT
        if isinstance(_mult, int) and _mult > 1:
            fallback *= _mult
        if isinstance(_add, int) and _add > 0:
            fallback += _add
        return fallback
    # C 수준 카운트 — 0.5~2MB 바디를 문자별 파이썬 루프로 순회하면 요청당
    # 수십 ms 이벤트루프가 멈춰 같은 워커의 SSE 스트림 전부가 끊긴다(R22 r1 S2).
    if serialized.isascii():
        ascii_count, non_ascii_count = len(serialized), 0
    else:
        non_ascii_count = len(serialized) - len(serialized.encode("ascii", "ignore"))
        ascii_count = len(serialized) - non_ascii_count
    estimate = ascii_count // _BYTES_PER_TOKEN + non_ascii_count + media_tokens[0]
    # 심사 전용 배수(웹서치 루프): 턴당 입력이 재청구되므로 입장 예약도 배수로.
    mult = body.get("_gw_admission_input_mult")
    if isinstance(mult, int) and mult > 1:
        estimate *= mult
    # 루프 누적 결과 재전송분 가산 — 배수만으로는 짧은 프롬프트의 성장분을 놓친다.
    add = body.get("_gw_admission_input_add")
    if isinstance(add, int) and add > 0:
        estimate += add
    return max(1, estimate)


def _apply_budget_throttle(
    limits: AllScopeLimits, budget_status: BudgetStatus | None
) -> AllScopeLimits:
    """Budget throttle 활성 시 USER RPM을 설정값에 따라 감경.

    예산 throttle은 **USER 스코프에만** 적용 — 팀/전체는 별도 독립 한도.
    USER RPM 미설정(unlimited)인 경우 throttle 무시 (감경 대상 없음).
    """
    if not (budget_status and budget_status.throttle_active):
        return limits
    if limits.user.rpm is None:
        return limits
    pct = budget_status.throttle_rpm_pct or 50
    limits.user = dataclasses.replace(
        limits.user, rpm=max(1, int(limits.user.rpm * pct / 100))
    )
    return limits



def _spawn_admission_unwind(
    *,
    redis,
    svc: "RateLimitService",
    descriptors,
    request_id: str,
    rpm_committed_keys,
    tpm_committed,
    tpm_reserved: int,
    tpm_reserved_at: float,
    cost_result,
    cost_committed,
    estimated_cost: Decimal,
    budget_reservation,
    released: dict,
    user_id: str,
    team_id: str | None,
) -> None:
    """``enforce_rate_limits`` 의 catch-all 환불 — 커밋 후 state 주입 전에
    탈출하는 예외/취소 경로에서, 아직 반납 안 한 예약만 되돌린다.

    취소 중엔 ``await`` 가 재취소로 잘리므로 ``_BACKGROUND_TASKS`` 에
    강참조로 추적되는 태스크가 완주한다 — ``fallback_loop.spawn_release_
    reservations`` 와 같은 패턴(6차 리뷰 m4). ``released`` 플래그는 내부
    경로가 되돌리기를 **시도 완료한** 단계를 건너뛴다 — settle_* 은 내부
    예외를 삼키고 정상 반환하므로 플래그는 "성공"이 아니라 "시도됨"이다.
    반대로 await 중간의 취소는 서버 적용 여부가 모호한 채 플래그 미설정으로
    재시도가 비멱등 settle 을 이중 적용할 수 있다 — 좁은 창의 허용된
    트레이드오프(10차 리뷰). ``_run`` 의 카테고리별 except 는 BaseException
    — 이 태스크 자체가 취소돼도 한 카테고리 실패가 나머지 환불을 중단시키지
    않게 한다(11차 리뷰).
    """

    async def _run() -> None:
        try:
            if tpm_committed and not released["tpm"]:
                await svc.settle_tpm(
                    redis, tpm_committed, tpm_reserved, 0,
                    reserved_at=tpm_reserved_at,
                )
        except BaseException:
            logger.warning("tpm_unwind_on_admission_abort_failed")
        try:
            if (
                cost_result is not None
                and not released["cost"]
                and cost_result.reserved_cost is not None
                and cost_result.reserved_cost != Decimal("0")
            ):
                await svc.settle_cost(
                    redis,
                    user_id=user_id,
                    actual_cost=Decimal("0"),
                    reserved_cost=cost_result.reserved_cost,
                    team_id=team_id,
                    committed_scopes=cost_result.committed_scopes,
                    cpm_window_ts=cost_result.cpm_window_ts or None,
                    cph_window_ts=cost_result.cph_window_ts or None,
                    committed_keys=cost_result.committed_keys or None,
                )
            elif cost_committed and not released["cost"]:
                # reserve_cost 가 eval 도중 취소돼 결과 객체조차 없는 경우 —
                # 부분 커밋만 노출된 튜플 목록으로 되돌린다.
                await svc._refund_committed_cost(
                    redis, cost_committed, estimated_cost
                )
        except BaseException:
            logger.warning("cost_unwind_on_admission_abort_failed")
        try:
            if budget_reservation:
                # reserve_budget 반환~state 주입 사이는 await 가 없어 사실상
                # 도달 불가하지만, 예약 스펙이 있으면 settle(0) 마커 멱등으로
                # 되돌려 창을 완전히 닫는다(10차 리뷰).
                from app.services.budget_service import BudgetService

                await BudgetService().settle_budget(
                    redis, budget_reservation, Decimal("0")
                )
        except BaseException:
            logger.warning("budget_unwind_on_admission_abort_failed")
        try:
            if not released["rpm"]:
                await svc.undo_rpm(
                    redis, descriptors, request_id,
                    committed_keys=rpm_committed_keys,
                )
        except BaseException:
            logger.warning("rpm_unwind_on_admission_abort_failed")

    from app.services.budget_service import _BACKGROUND_TASKS

    coro = _run()
    try:
        t = asyncio.ensure_future(coro)
    except RuntimeError:
        # 이벤트 루프 종료 중 — 예약은 창 TTL(60s~7200s)로 자연 회수된다.
        coro.close()
        logger.warning("admission_unwind_spawn_loop_closed")
        return
    _BACKGROUND_TASKS.add(t)
    t.add_done_callback(_BACKGROUND_TASKS.discard)

async def enforce_rate_limits(
    *,
    redis,
    auth_context: AuthContext,
    model_config: ModelConfigSchema,
    body: dict,
    state: dict,
    request_id: str,
    budget_status: BudgetStatus | None = None,
    metrics=None,
    reservation_id: str | None = None,
) -> JSONResponse | None:
    """라우터용 admission 진입점 — 한도 집행(``_enforce_rate_limits``) + 통과 시 'start' 이벤트.

    wave 3b(B2): 통과한 요청마다 ``cost:stream`` 에 start 를 보낸다(``cost_ledger``). 파드가
    finalize 없이 죽으면 워커 sweeper 가 이 시작으로 추정 행을 쓴다. Redis 가 없거나 열화여서 한도
    집행을 건너뛴 통과도 여기서 똑같이 start 를 남긴다(XADD 대신 spool → DB 폴백).
    """
    rejected = await _enforce_rate_limits(
        redis=redis, auth_context=auth_context, model_config=model_config, body=body,
        state=state, request_id=request_id, budget_status=budget_status, metrics=metrics,
        reservation_id=reservation_id,
    )
    if rejected is None and auth_context is not None:
        from app.services import cost_ledger

        await cost_ledger.publish_start(
            state=state, auth_context=auth_context, model_config=model_config,
            request_id=request_id, body=body,
        )
    return rejected


async def _enforce_rate_limits(
    *,
    redis,
    auth_context: AuthContext,
    model_config: ModelConfigSchema,
    body: dict,
    state: dict,
    request_id: str,
    budget_status: BudgetStatus | None = None,
    metrics=None,
    reservation_id: str | None = None,
) -> JSONResponse | None:
    """라우터용 Pre-reserve RPM + TPM 체크 진입점.

    ``reservation_id`` 는 월예산 예약 마커에만 쓰는 별도 식별자다 — 폴백
    루프가 후보마다 ``request_id#N`` 을 넘겨 앞 후보의 settle 툼스톤과
    충돌하지 않게 한다. RPM ZADD 멤버·undo·dedup 은 계속 ``request_id``
    를 쓴다 — 클라이언트 요청 1건의 상류 재시도가 RPM 슬롯을 추가로
    소비하면 안 된다(5차 리뷰 M1).

    Returns:
        거부 시 ``JSONResponse(status_code=429)``, 통과 시 ``None``.
        통과한 경우 ``state`` 에 ``rate_limit_state`` 키로 settle 정보 주입:
            - ``tpm_descriptors``: list[ScopeDescriptor]
            - ``tpm_reserved``: int
    """
    if redis is None:
        # Redis 다운 — fail-open (NFR-2.4). Middleware의 in-memory fallback이 처리 중.
        return None

    dm = state.get("_degradation_manager")

    # REDIS_DEGRADED 에도 라우터는 raw _redis 를 넘긴다 — 그대로 쓰면
    # reserve/settle 호출마다 소켓 타임아웃까지 기다려 요청을 지연시킨다.
    # 디그레이드 시엔 미들웨어의 in-memory fallback 이 RPM 을 대신하므로
    # 여기선 조기 통과시킨다.
    if dm and dm.level in (
        DegradationLevel.REDIS_DEGRADED,
        DegradationLevel.BOTH_DEGRADED,
    ):
        return None

    model_alias = model_config.alias or model_config.provider_model_id

    # 공용 Redis 브레이커가 열려 있다(p1-hotpath-redis) — 이 프로세스의 요청 경로 Redis 호출이 방금
    # 타임아웃/연결 오류를 냈다. REDIS_DEGRADED 와 같은 처리: 메모리 fallback 한도(미들웨어 통과
    # 뒤 열렸으면 여기서 세운다)만 걸고 Redis 한도·예약은 건너뛴다. 예전에는 헬스체커가 강등할
    # 때까지(수십 초) 요청마다 Lua 마다 소켓 타임아웃을 기다린 뒤 fail-open 했다 — 결과는 같고
    # 기다림만 없다. rl_fail_mode=closed 면 아래 경로가 그대로 차단한다(eval 이 즉시 실패).
    from app.middleware.rate_limit import (
        check_fallback_limits,
        fallback_429_parts,
        redis_breaker_open,
    )
    from app.services.rate_limit_service import _fail_closed

    if redis_breaker_open():
        if not state.get("_rl_fallback_checked"):
            rejected = check_fallback_limits(state, auth_context, model_alias, metrics)
            if rejected is not None:
                result, scope_name = rejected
                body, headers = fallback_429_parts(result, scope_name)
                return JSONResponse(
                    status_code=429,
                    content=json.loads(body),
                    headers={k.decode(): v.decode() for k, v in headers
                             if k != b"content-type"},
                )
        if not _fail_closed():
            return None

    # DB fallback 가용성 확인 (NFR-2.4 degradation 반영)
    is_db_degraded = dm and dm.level in (
        DegradationLevel.DB_DEGRADED,
        DegradationLevel.BOTH_DEGRADED,
    )
    session_factory = state.get("_session_factory")

    # short-lived session: rate limit config 조회 후 즉시 반환.
    if not is_db_degraded and session_factory is not None:
        async with session_factory() as db:
            limits = await load_all_scope_limits(
                redis=redis,
                db=db,
                user_id=auth_context.user_id,
                team_id=auth_context.team_id,
                model_alias=model_alias,
            )
    else:
        limits = await load_all_scope_limits(
            redis=redis,
            db=None,
            user_id=auth_context.user_id,
            team_id=auth_context.team_id,
            model_alias=model_alias,
        )
    limits = _apply_budget_throttle(limits, budget_status)

    # 한도 행의 model_alias=NULL(전체 모델 합산)은 카운터 키도 `*` 여야 한다 —
    # 실제 alias 로 만들면 모델별로 따로 세어 NULL 한도가 "모델별 한도"로
    # 오적용되고, N개 모델을 쓰는 사용자는 N배의 실효 한도를 얻는다.
    def _key_alias(scope_limits: ScopeLimits) -> str:
        return GLOBAL_WILDCARD if scope_limits.model_agnostic else model_alias

    descriptors = build_scope_descriptors(
        user_id=auth_context.user_id,
        team_id=auth_context.team_id,
        model_alias=model_alias,
        user_rpm=limits.user.rpm,
        user_tpm=limits.user.tpm,
        team_rpm=limits.team.rpm,
        team_tpm=limits.team.tpm,
        global_rpm=limits.global_.rpm,
        global_tpm=limits.global_.tpm,
    )
    _scope_alias = {
        RateLimitScope.USER: _key_alias(limits.user),
        RateLimitScope.TEAM: _key_alias(limits.team),
        RateLimitScope.GLOBAL: _key_alias(limits.global_),
    }
    descriptors = [
        dataclasses.replace(d, model_alias=_scope_alias[d.scope]) for d in descriptors
    ]

    svc = RateLimitService()

    # 이후 구간에서 커밋되는 예약들 — 추정 계산·역직렬화·취소 등 어느 지점에서
    # 탈출해도(try 밖이던 _estimate_*/request_period/get_settings 포함) 커밋분이
    # 창 TTL 까지 고아가 되지 않게, 바깥 catch-all 이 아직 반납 안 한 것만
    # 되돌린다. settle 은 멱등이 아니라(두 번 부르면 두 번 차감) 내부 경로가
    # 되돌린 것은 _released 플래그로 표시해 이중 환불을 막는다(9차 리뷰).
    _released = {"rpm": False, "tpm": False, "cost": False}
    cost_result = None
    budget_reservation = None
    tpm_committed: list[ScopeDescriptor] = []
    reserved = 0
    tpm_now_sec = 0
    estimated_cost = Decimal("0")
    # 부분 커밋 노출 — eval 도중 취소/예외로 결과 반환 전에 탈출해도 이 목록엔
    # 그 시점까지 커밋된 키가 남아 catch-all 이 되돌릴 수 있다(10차 리뷰 —
    # RPM 은 ZSET 멤버, cost 는 (label,cpm_key,cph_key) 튜플).
    rpm_committed_out: list[str] = []
    cost_committed: list = []
    try:
        # RPM 체크 (요청 수)
        rpm_result = await svc.check_multi_scope_rpm(
            redis, descriptors, request_id=request_id,
            committed_out=rpm_committed_out,
        )
        if not rpm_result.allowed:
            return _build_429(rpm_result, metrics)

        # TPM 체크 (Pre-reserve)
        max_output = _extract_max_output(body)
        estimated_input = _estimate_input_tokens(body)
        # 청구 폴백용 추정치 — _gw_admission_input_mult/_add 는 입장 심사 전용
        # 배수·가산(웹서치 루프가 턴당 입력을 재청구하므로 예약도 늘린다). 종결
        # usage 미수신 시 과금에 쓰는 추정치는 단일 턴 기준이어야 한다 — 그대로면
        # 끊긴 웹서치 요청이 iters 배로 과대청구된다.
        _mult = body.get("_gw_admission_input_mult")
        _add = body.get("_gw_admission_input_add")
        # 추정치가 폴백값(4096)인데 가산분이 크면 음수가 된다 — 티어 판정 입력과
        # 로그에 음수가 새지 않게 클램프한다(R20 round-2).
        estimated_input_billing = max(0, estimated_input - (
            _add if isinstance(_add, int) and _add > 0 else 0
        ))
        if isinstance(_mult, int) and _mult > 1:
            estimated_input_billing //= _mult
        reserved = estimate_reserved_tokens(
            estimated_input_tokens=estimated_input,
            max_output_tokens=max_output,
        )

        # TPM 커밋 목록 — 비용 단계가 거절하면 이 목록으로 예약을 되돌린다.
        # (check_multi_scope_tpm 내부에서 스코프 간 거절은 이미 해제한다.)
        tpm_committed: list[ScopeDescriptor] = []
        # now_sec 를 체크에 주입하고 그대로 reserved_at 으로 쓴다 — 따로 찍으면
        # 분 경계에서 예약 버킷(Lua 의 now)과 환불 버킷이 어긋난다.
        tpm_now_sec = int(time.time())
        tpm_result = await svc.check_multi_scope_tpm(
            redis,
            descriptors,
            reserved_tokens=reserved,
            committed_out=tpm_committed,
            now_sec=tpm_now_sec,
        )
        if not tpm_result.allowed:
            # 거절된 스코프 예약은 check 내부가 이미 환불했다 — committed_out 은
            # stale 환불분을 담으므로 비워 둬야 바깥 catch-all 이 이중 환불하지 않는다.
            tpm_committed.clear()
            await svc.undo_rpm(redis, descriptors, request_id, committed_keys=rpm_result.committed_keys)
            _released["rpm"] = True
            return _build_429(tpm_result, metrics)

        # CPM/CPH 체크 (Pre-reserve, FR-4.6 — USER+TEAM 2 스코프)
        # 티어 판정은 턴 단위 추정치 — 배수가 섞인 estimated_input 으로 판정하면
        # 웹서치 요청이 iters×구간배수(5×) 과대예약된다.
        estimated_cost = _estimate_cost(
            model_config, estimated_input, max_output,
            tier_input=estimated_input_billing,
        )
        cost_result = await svc.reserve_cost(
            redis,
            user_id=auth_context.user_id,
            estimated_cost=estimated_cost,
            user_cpm_limit=limits.user.cpm,
            user_cph_limit=limits.user.cph,
            team_id=auth_context.team_id,
            team_cpm_limit=limits.team.cpm,
            team_cph_limit=limits.team.cph,
            # RPM/TPM 의 _key_alias 와 동일 규칙 — 모델별 한도는 모델별 카운터에.
            user_key_alias=_scope_alias[RateLimitScope.USER],
            team_key_alias=_scope_alias[RateLimitScope.TEAM],
            committed_out=cost_committed,
        )
        if not cost_result.allowed:
            # ⚠️ TPM 예약은 이미 전 스코프에 커밋됐다 — 비용 거절로 요청이 나가면
            #    수만 토큰의 예약이 버킷 만료까지 남아, 거절당한 재시도가 TEAM TPM
            #    카운터를 부풀려 팀 전체를 기아시키는 양의 피드백이 됐다.
            #    rate_limit_state 는 전 단계 통과 후에만 채워지므로 여기서 직접
            #    해제해야 한다. 실패해도 거절은 진행(누수분은 버킷 TTL 이 회수).
            try:
                await svc.settle_tpm(redis, tpm_committed, reserved, 0, reserved_at=tpm_now_sec)
                _released["tpm"] = True
            except Exception:
                logger.warning("tpm_unwind_on_cost_reject_failed")
            await svc.undo_rpm(redis, descriptors, request_id, committed_keys=rpm_result.committed_keys)
            _released["rpm"] = True
            return _build_cost_429(cost_result, metrics)

        # 월예산 admission 예약 — budget_check(middleware)는 읽기 전용이라
        # 동시 요청이 같은 used 를 보고 전부 통과해 하드캡을 넘길 수 있었다.
        # 여기서 최악비용을 원자적으로 선예약하고, finalize 의 settle 이 실비로
        # 정산한다(실패/거절 경로는 release_reservations 가 환불).
        from app.periods import request_period
        from app.services.budget_service import BudgetBackendUnavailableError, BudgetService

        # 예약 추정의 출력 상한은 별도 클램프 — 클라이언트 max_tokens 가 매우 크면
        # 비싼 모델에서 worst-case 선예약이 소액 예산을 통째로 잠가 호출이 막힌다.
        # 실비 정산은 실제 사용량을 쓰므로, 초과분은 settle 이 카운터를 cap 위로
        # 올려 다음 요청 차단 방향으로 수렴한다(잔여 클램프와 같은 정책).
        _res_out_cap = get_settings().budget_reservation_max_output_tokens
        worst_cost = _estimate_worst_cost(
            model_config, estimated_input,
            min(max_output, _res_out_cap) if _res_out_cap else max_output,
            tier_input=estimated_input_billing,
        )
        # 웹 검색 비용도 월예산 청구액이다(DECISION 2) — 웹 검색 루프가 켜진 요청은 요청당
        # 검색 상한 × 단가만큼 더 예약한다(라우터가 state 에 상한을 심는다). 실비 정산은 finalize.
        _ws_q = state.get("_ws_reserve_queries")
        if isinstance(_ws_q, int) and _ws_q > 0:
            from app.services.web_search_price import PRICE as _WS_PRICE
            from app.services.web_search_price import web_search_cost

            worst_cost += web_search_cost(_ws_q, _WS_PRICE.current())
        if state.get("budget_degraded") == "grace":
            # 예산 미들웨어가 정책·상태를 몰라 유예 창으로 통과시킨 요청(wave 1c) — Redis 에
            # 팀 설정이 없을 수 있어 reserve 가 team_budget_unset 으로 다시 막는다. 예약 없이
            # 진행한다(예약 eval 실패의 fail-open 과 같은 결과). 비용 기록은 그대로다.
            budget_reservation = []
        else:
            try:
                budget_reservation = await BudgetService().reserve_budget(
                    redis,
                    str(auth_context.user_id),
                    str(auth_context.team_id) if auth_context.team_id else None,
                    request_period(),
                    worst_cost,
                    reservation_id or request_id,
                    client=state.get("client"),
                    marker_ttl=get_settings().budget_reservation_ttl_seconds,
                    session_factory=state.get("_session_factory"),
                    db_degraded=bool(is_db_degraded),
                )
            except PermissionError as exc:
                # 앞서 커밋된 TPM + 비용 예약을 되돌린다 — 월예산 거절로 요청이 나가도
                # 분/시간 한도를 실비 없이 물고 있으면 같은 기아 피드백이 생긴다.
                try:
                    await svc.settle_tpm(redis, tpm_committed, reserved, 0, reserved_at=tpm_now_sec)
                    _released["tpm"] = True
                except Exception:
                    logger.warning("tpm_unwind_on_budget_reject_failed")
                if (
                    cost_result.reserved_cost is not None
                    and cost_result.reserved_cost != Decimal("0")
                ):
                    try:
                        await svc.settle_cost(
                            redis,
                            user_id=str(auth_context.user_id),
                            actual_cost=Decimal("0"),
                            reserved_cost=cost_result.reserved_cost,
                            team_id=str(auth_context.team_id) if auth_context.team_id else None,
                            committed_scopes=cost_result.committed_scopes,
                            cpm_window_ts=cost_result.cpm_window_ts or None,
                            cph_window_ts=cost_result.cph_window_ts or None,
                            committed_keys=cost_result.committed_keys or None,
                        )
                        _released["cost"] = True
                    except Exception:
                        logger.warning("cost_unwind_on_budget_reject_failed")
                await svc.undo_rpm(
                    redis, descriptors, request_id, committed_keys=rpm_result.committed_keys
                )
                _released["rpm"] = True
                # BudgetBackendUnavailableError 도 PermissionError 서브클래스라 여기에
                # 잡힌다 — 인프라 장애를 'no_budget_assigned' 429 로 오보하면 BudgetMiddleware
                # 의 503 계약과 어긋나고 클라이언트가 rate-limit 백오프로 잘못 재시도한다.
                reason = (
                    "budget_backend_unavailable"
                    if isinstance(exc, BudgetBackendUnavailableError)
                    else str(exc)
                )
                return _build_budget_429(reason, metrics)
            except Exception:
                # 예약 경로 자체의 장애(스크립트 미로드·직렬화 오류 등)는 요청을 막지
                # 않는다 — 예약 없이 진행하면 기존 체크 전용 동작으로 회귀할 뿐이다.
                logger.exception("budget_reserve_unexpected_failure")
                budget_reservation = []

        # 통과 — settle용 정보 주입. 윈도우/커밋 스코프도 싣는다 — settle 이
        # **예약이 실제로 들어간** 버킷/스코프 키를 치게 하는 근거이다(윈도우 경계를
        # 넘은 스트리밍 요청의 환불이 다음 버킷에 새는 결함 + 무한도 스코프에 TTL
        # 없는 음수 팬텀 키가 생기던 결함).
        state["rate_limit_state"] = {
            # tpm_committed — 실제로 예약이 들어간 스코프만. fail-open 으로 통과된
            # 스코프(committed_out 미포함)에 환불/정산을 적용하면 예약하지 않은
            # 버킷이 부풀어 그 분 창의 한도가 늘어난다.
            "tpm_descriptors": _only_tpm(tpm_committed),
            "tpm_reserved": reserved,
            "tpm_reserved_at": float(tpm_now_sec),
            "cost_reserved": cost_result.reserved_cost,
            "cost_committed_scopes": cost_result.committed_scopes,
            "cost_committed_keys": cost_result.committed_keys,
            "cost_cpm_window_ts": cost_result.cpm_window_ts,
            "cost_cph_window_ts": cost_result.cph_window_ts,
            "budget_reservation": budget_reservation,
            # admission 시 계산한 입력 추정치(배수 제외) — 종결 usage 를 못 받은 채
            # 끊긴 스트림(response.completed 미수신 disconnect/idle timeout)은
            # finalize 가 0 토큰으로 보고 기록을 생략한다. provider 는 프롬프트를
            # 이미 청구했으므로 이 추정치로 과금한다(cost_recorder 가 읽는다).
            "estimated_input": estimated_input_billing,
        }
    except BaseException:
        # state 주입 전에 탈출 — 커밋분의 소유권은 아직 여기 있으니 되돌린다.
        # state 주입 후면 rate_limit_state 경로가 소유하니 건드리지 않는다.
        if "rate_limit_state" not in state:
            _spawn_admission_unwind(
                redis=redis,
                svc=svc,
                descriptors=descriptors,
                request_id=request_id,
                rpm_committed_keys=rpm_committed_out,
                tpm_committed=tpm_committed,
                tpm_reserved=reserved,
                tpm_reserved_at=tpm_now_sec,
                cost_result=cost_result,
                cost_committed=cost_committed,
                estimated_cost=estimated_cost,
                budget_reservation=budget_reservation,
                released=_released,
                user_id=str(auth_context.user_id),
                team_id=str(auth_context.team_id) if auth_context.team_id else None,
            )
        raise
    return None


#: 문자 기반 입력 추정(``_estimate_input_tokens``)은 실제 토크나이저보다 가볍게
#: 세므로 임계 경계 근처에서 실제 long/short 판정과 어긋날 수 있다. 선예약은
#: settle 시 환불되므로 경계 아래를 long 으로 과대예약하는 편이 과소예약(한도
#: 침투 — Haiku 5.5 는 5배 차이)보다 안전하다. 추정이 임계의 70% 를 넘으면
#: long 요율을 적용한다.
_LONG_TIER_ESTIMATE_MARGIN = Decimal("0.7")


def _uses_long_tier(pricing, estimated_input: int) -> bool:
    """선예약 단계의 보수적 티어 판정 — 실제 청구 판정(cost_recorder)보다
    넓게 잡아 경계 추정 오차가 한도를 새지 않게 한다."""
    t = pricing.long_context_threshold_tokens
    return (
        t is not None
        and Decimal(estimated_input) > Decimal(t) * _LONG_TIER_ESTIMATE_MARGIN
    )


def _estimate_cost(
    model_config: ModelConfigSchema,
    estimated_input: int,
    max_output: int,
    *,
    tier_input: int | None = None,
) -> Decimal:
    """Pre-reserve용 보수적 비용 추정 (USD).

    ``pricing.input_per_1k × input + pricing.output_per_1k × max_output`` 로
    *과대* 예약. post-settle에서 실제 비용과의 차액이 환불됨.
    Cache 단가는 Pre-reserve 단계에서 판정 불가하므로 제외.
    추정 입력이 long-context 임계 근처를 넘으면 long 요율을 적용한다 —
    short 로만 예약하면 100K 초과 요청이 CPM/CPH 창을 실비의 1/5 로 통과한다.

    ``tier_input``: 티어 판정 전용 추정치 — ``estimated_input`` 은 웹서치
    입장 배수(iters)가 곱해진 예약 총량이라, 그걸로 티어를 판정하면
    턴당 단가가 실제보다 큰 구간으로 잡혀 iters×5배 과대예약이 된다.
    실제 청구의 티어 판정은 턴 단위(resolve_context_tier)라 턴 추정치를 넘긴다.
    """
    pricing = model_config.pricing
    long_ctx = _uses_long_tier(
        pricing, tier_input if tier_input is not None else estimated_input
    )
    input_rate = (
        pricing.long_input_per_1k
        if long_ctx and pricing.long_input_per_1k is not None
        else pricing.input_per_1k
    )
    output_rate = (
        pricing.long_output_per_1k
        if long_ctx and pricing.long_output_per_1k is not None
        else pricing.output_per_1k
    )
    input_cost = (Decimal(estimated_input) / Decimal(1000)) * input_rate
    output_cost = (Decimal(max_output) / Decimal(1000)) * output_rate
    return (input_cost + output_cost).quantize(Decimal("0.000001"))


def _estimate_worst_cost(
    model_config: ModelConfigSchema,
    estimated_input: int,
    max_output: int,
    *,
    tier_input: int | None = None,
) -> Decimal:
    """월예산 선예약용 **최악비용** 추정 (USD).

    ``_estimate_cost`` 와 달리 입력을 단가가 가장 비싼 버킷(1h cache write
    포함)으로 청구되는 경우로 잡는다 — 캐시 쓰기 단가는 입력 단가보다 높아,
    일반 추정으로는 실비가 예약을 초과해 하드캡이 새는 경계가 남는다.
    프롬프트 추정치가 long-context 임계를 넘으면 long 요율을 적용한다.
    ``tier_input`` 은 턴 단위 티어 판정 전용 — 웹서치 배수는 비용 곱셈에만
    적용한다(_estimate_cost 와 같은 이유).

    잔여 구멍: ``_estimate_input_tokens`` 는 비ASCII 문자당 1토큰으로 잡지만
    일부 토크나이저는 CJK 를 1자/토큰 이상으로 세므로 완벽한 상한은 아니다 —
    실입력이 추정을 크게 넘으면 그 차이만큼 한도 초과가 가능하다.
    출력(max_tokens)은 API 강제 상한이라 완전히 덮인다.
    """
    p = model_config.pricing
    long_ctx = _uses_long_tier(
        p, tier_input if tier_input is not None else estimated_input
    )

    def _rate(short: Decimal | None, long: Decimal | None) -> Decimal:
        if long_ctx and long is not None:
            return long
        return short or Decimal("0")

    # 입력 계열 4개 버킷 중 최고 단가 — 어떤 캐시 형태로 청구돼도 덮이게.
    input_rate = max(
        _rate(p.input_per_1k, p.long_input_per_1k),
        _rate(p.cache_write_per_1k, p.long_cache_write_per_1k),
        _rate(p.cache_write_1h_per_1k, p.long_cache_write_1h_per_1k),
    )
    output_rate = _rate(p.output_per_1k, p.long_output_per_1k)

    cost = (Decimal(estimated_input) / 1000) * input_rate + (
        Decimal(max_output) / 1000
    ) * output_rate
    return cost.quantize(Decimal("0.000001"))


def _build_budget_429(reason: str, metrics=None) -> JSONResponse:
    """월예산 거절 429 — middleware/budget.py 의 에러 어휘와 맞춘다."""
    messages = {
        "no_team_assigned": "No team assigned. Contact your admin.",
        "team_budget_unset": "Team budget is not configured. Contact your admin.",
        "budget_backend_unavailable": "Budget service temporarily unavailable. Please retry.",
    }
    # 백엔드 장애는 월예산 고갈 429 가 아니라 503 — 클라이언트가 rate-limit
    # 백오프를 타지 않게, 재시도 가능함을 Retry-After 로 알린다(R22 r1 N4).
    if reason == "budget_backend_unavailable":
        return JSONResponse(
            status_code=503,
            headers={"Retry-After": "5"},
            content=anthropic_error(
                "service_unavailable", messages[reason], code=reason
            ),
        )
    record_rate_limit_hit(metrics, scope="budget", limit_type="monthly")
    # Retry-After 를 달지 않는다 — 월예산은 다음 달 롤오버까지 풀리지 않는데
    # 60초 재시도를 시사하면 클라이언트 재시도 폭풍을 부른다. 재시도 의미가
    # 있는 건 분/시간 창의 RPM/TPM/CPM/CPH 뿐이다.
    # 예약 차단(잔량 있음)은 실고갈과 구분된 메시지 — 대시보드 잔량 아래에서
    # "예산 초과" 오보를 막는다(R22 r1 S6).
    # ⚠️ 잔여-클램프 도입(A 정책)으로 신버전 Lua 는 이 사유를 방출하지 않는다 —
    #    롤링 배포 창의 구버전 스크립트 응답을 위해 분기 유지.
    if reason.endswith("_budget_reservation_exceeded"):
        message = (
            "Worst-case cost reservation exceeds the remaining monthly budget. "
            "Reduce max_tokens or retry after in-flight requests settle."
        )
    else:
        message = messages.get(reason, "Budget limit exceeded.")
    return JSONResponse(
        status_code=429,
        content=anthropic_error(
            "rate_limit_error",
            message,
            code=reason,
        ),
    )


def _build_cost_429(result, metrics=None) -> JSONResponse:
    scope = result.scope or "USER"
    limit_type = result.limit_type or "cpm"
    # ⚠️ 429 를 내는 **모든** 경로에서 올려야 한다. 한 경로만 빠지면 그 한도 위반은
    #    지표에서 사라지고, "스로틀 없음" 으로 읽힌다(observability/provider_metrics.py
    #    record_rate_limit_hit 주석 참조).
    record_rate_limit_hit(metrics, scope=scope, limit_type=limit_type)
    code = f"{scope.lower()}_{limit_type}_exceeded"
    retry_after = str(result.retry_after or 60)
    limit_value = str(result.limit) if result.limit is not None else ""
    remaining_value = str(result.remaining) if result.remaining is not None else "0"

    return JSONResponse(
        status_code=429,
        content=anthropic_error(
            "rate_limit_error",
            f"Cost rate limit exceeded at {scope} scope ({limit_type}). "
            f"Please retry after {retry_after} seconds.",
            code=code,
            scope=result.scope,
            limit_type=result.limit_type,
            retry_after=result.retry_after,
        ),
        headers={
            "Retry-After": retry_after,
            "X-RateLimit-Scope": scope,
            "X-RateLimit-Type": limit_type,
            "X-RateLimit-Remaining": remaining_value,
            "X-RateLimit-Limit": limit_value,
        },
    )


def _only_tpm(descriptors: list[ScopeDescriptor]) -> list[ScopeDescriptor]:
    """TPM 한도가 있는 스코프만 필터 (settle 대상 축소)."""
    return [d for d in descriptors if d.tpm_limit and d.tpm_limit > 0]


def _build_429(result, metrics=None) -> JSONResponse:
    scope = result.scope or "USER"
    limit_type = result.limit_type or "rpm"
    record_rate_limit_hit(metrics, scope=scope, limit_type=limit_type)
    code = f"{scope.lower()}_{limit_type}_exceeded"
    retry_after = str(result.retry_after or 60)

    return JSONResponse(
        status_code=429,
        content=anthropic_error(
            "rate_limit_error",
            f"Rate limit exceeded at {scope} scope ({limit_type}). "
            f"Please retry after {retry_after} seconds.",
            code=code,
            scope=result.scope,
            limit_type=result.limit_type,
            retry_after=result.retry_after,
        ),
        headers={
            "Retry-After": retry_after,
            "X-RateLimit-Scope": scope,
            "X-RateLimit-Type": limit_type,
            "X-RateLimit-Remaining": "0",
            "X-RateLimit-Limit": str(result.limit),
            "X-RateLimit-Reset": str(result.window_reset),
        },
    )
