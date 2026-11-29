# Copyright 2026 © Amazon.com and Affiliates: This deliverable is considered Developed Content as defined in the AWS Service Terms.

"""Batch active-model pricing lookup regression.

The shared model list used to read one active alias page and then issue one pricing query per
alias. The replacement must keep the per-alias ``latest effective price`` semantics while
bounding the number of SQL round trips.
"""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.services import router_service as rs

PROOF_DSN = os.environ.get("PROOF_DSN")


def _alias(alias: str, *, status: str = "ACTIVE"):
    return SimpleNamespace(
        alias=alias,
        provider="BEDROCK",
        provider_model_id=f"pmid-{alias}",
        endpoint_url=None,
        api_format="BEDROCK_NATIVE",
        status=status,
        description=None,
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
        allowed_clients=None,
        account_role_arn=None,
        external_id=None,
        region=None,
    )


def _pricing(alias: str, input_price: str):
    return SimpleNamespace(
        model_alias=alias,
        input_price_per_1k_tokens=Decimal(input_price),
        output_price_per_1k_tokens=Decimal("0.015000"),
        cache_creation_5m_price_per_1k_tokens=Decimal("0"),
        cache_creation_1h_price_per_1k_tokens=Decimal("0"),
        cache_read_price_per_1k_tokens=Decimal("0"),
        long_context_threshold_tokens=None,
        long_context_input_price_per_1k_tokens=None,
        long_context_output_price_per_1k_tokens=None,
        long_context_cache_creation_5m_price_per_1k_tokens=None,
        long_context_cache_creation_1h_price_per_1k_tokens=None,
        long_context_cache_read_price_per_1k_tokens=None,
    )


class _Scalars:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return self._rows


class _Result:
    def __init__(self, *, tuples=None, scalars=None, scalar=None):
        self._tuples = tuples or []
        self._scalars = scalars or []
        self._scalar = scalar

    def all(self):
        return self._tuples

    def scalars(self):
        return _Scalars(self._scalars)

    def scalar_one_or_none(self):
        return self._scalar


async def test_db_active_models_bounded_queries_and_unpriced_model_stays_present():
    aliases = [
        _alias("batch-missing"),
        _alias("batch-expired"),
        _alias("batch-future"),
        _alias("batch-multi"),
    ]
    prices = {
        "batch-expired": None,
        "batch-future": None,
        "batch-multi": _pricing("batch-multi", "0.009000"),
    }
    batch_rows = [(row, prices.get(row.alias)) for row in aliases]
    calls = []

    async def execute(stmt):
        calls.append(stmt)
        sql = str(stmt).upper()
        if "LATERAL" in sql:
            return _Result(tuples=batch_rows)
        if len(calls) == 1:
            return _Result(scalars=aliases)
        row = aliases[len(calls) - 2]
        return _Result(scalar=prices.get(row.alias))

    models = await rs._db_active_models(SimpleNamespace(execute=execute))
    by_alias = {m.alias: m for m in models}

    assert len(calls) <= 2, "active-model list must not scale SQL round trips with alias count"
    assert set(by_alias) == {row.alias for row in aliases}
    assert by_alias["batch-missing"].pricing.pricing_missing is True
    assert by_alias["batch-expired"].pricing.pricing_missing is True
    assert by_alias["batch-future"].pricing.pricing_missing is True
    assert by_alias["batch-multi"].pricing.input_per_1k == Decimal("0.009000")


def test_batch_pricing_sql_preserves_latest_effective_price_semantics():
    from sqlalchemy.dialects import postgresql

    stmt = rs._active_models_with_pricing_stmt()
    sql = " ".join(str(stmt.compile(dialect=postgresql.dialect())).split())

    assert "LEFT OUTER JOIN LATERAL" in sql
    assert "model.model_aliases.status" in sql
    assert "model.model_pricings.model_alias = model.model_aliases.alias" in sql
    assert "model.model_pricings.effective_from <= now()" in sql
    assert "model.model_pricings.effective_until IS NULL" in sql
    assert "model.model_pricings.effective_until > now()" in sql
    assert "ORDER BY model.model_pricings.effective_from DESC" in sql
    assert "LIMIT" in sql


@pytest.mark.skipif(not PROOF_DSN, reason="PROOF_DSN 미설정 — 실 PostgreSQL 필요")
async def test_real_pg_latest_price_edges_and_bounded_query_count():
    from sqlalchemy import event, text
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

    from app.models.model import ModelAlias, ModelPricing

    engine = create_async_engine(PROOF_DSN)
    queries = []

    def capture(_conn, _cursor, statement, _parameters, _context, _executemany):
        if "model_aliases" in statement or "model_pricings" in statement:
            queries.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", capture)
    try:
        async with engine.connect() as conn:
            trans = await conn.begin()
            try:
                async with AsyncSession(
                    bind=conn, join_transaction_mode="create_savepoint"
                ) as session:
                    suffix = uuid.uuid4().hex[:10]
                    user_id = str(uuid.uuid4())
                    await session.execute(
                        text(
                            "INSERT INTO auth.users "
                            "(id, team_id, email, display_name, role, sso_subject) "
                            "VALUES (:id, NULL, :email, 'batch pricing proof', "
                            "CAST('ADMIN' AS auth.user_role), :subject)"
                        ),
                        {
                            "id": user_id,
                            "email": f"batch-pricing-{suffix}@example.com",
                            "subject": f"batch-pricing-{suffix}",
                        },
                    )

                    names = {
                        key: f"bp-{suffix}-{key}"
                        for key in ("missing", "expired", "future", "multi", "inactive")
                    }
                    for key, alias in names.items():
                        session.add(
                            ModelAlias(
                                alias=alias,
                                provider="BEDROCK",
                                provider_model_id=f"pmid-{alias}",
                                api_format="BEDROCK_NATIVE",
                                status="INACTIVE" if key == "inactive" else "ACTIVE",
                                created_by=user_id,
                            )
                        )

                    now = datetime.now(UTC)
                    past = now - timedelta(days=2)
                    future = now + timedelta(days=2)

                    def price(alias, effective_from, effective_until, input_price):
                        return ModelPricing(
                            model_alias=alias,
                            input_price_per_1k_tokens=Decimal(input_price),
                            output_price_per_1k_tokens=Decimal("0.018000"),
                            cache_creation_5m_price_per_1k_tokens=Decimal("0.010000"),
                            cache_creation_1h_price_per_1k_tokens=Decimal("0.020000"),
                            cache_read_price_per_1k_tokens=Decimal("0.001000"),
                            effective_from=effective_from,
                            effective_until=effective_until,
                            created_by=user_id,
                        )

                    session.add_all(
                        [
                            price(names["expired"], past - timedelta(days=2), past, "0.002000"),
                            price(names["future"], future, None, "0.003000"),
                            price(names["inactive"], past, None, "0.004000"),
                            # Insert the newer current row first so selection cannot depend on
                            # insertion order. Both rows are current at query time.
                            price(names["multi"], past + timedelta(days=1), future, "0.009000"),
                            price(names["multi"], past, None, "0.001000"),
                        ]
                    )
                    await session.flush()
                    queries.clear()

                    models = await rs._db_active_models(session)

                    by_alias = {m.alias: m for m in models}
                    assert len(queries) <= 2, (
                        "active-model list must use a constant number of SQL round trips; "
                        f"got {len(queries)}"
                    )
                    for key in ("missing", "expired", "future"):
                        model = by_alias[names[key]]
                        assert model.pricing.pricing_missing is True, key
                        assert model.pricing.input_per_1k == Decimal("0")
                    assert names["inactive"] not in by_alias

                    multi = by_alias[names["multi"]].pricing
                    assert multi.pricing_missing is False
                    assert multi.input_per_1k == Decimal("0.009000")
                    assert multi.output_per_1k == Decimal("0.018000")
                    assert multi.cache_write_per_1k == Decimal("0.010000")
                    assert multi.cache_write_1h_per_1k == Decimal("0.020000")
                    assert multi.cache_read_per_1k == Decimal("0.001000")
            finally:
                await trans.rollback()
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", capture)
        await engine.dispose()
