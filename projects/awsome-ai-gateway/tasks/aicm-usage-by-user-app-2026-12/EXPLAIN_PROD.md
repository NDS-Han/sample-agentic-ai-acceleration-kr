# EXPLAIN evidence — prod (read-only)

- When: 2026-12-04 ~11:10 UTC, admin-api pod (image a1a20480), analytics session, `SET TRANSACTION READ ONLY`, statement_timeout 5s.
- Plain `EXPLAIN` (no ANALYZE): the query was planned, never executed.
- Query: `usage_by_user_app.page_sql()` for period 2026-12, admin scope, limit 1000 offset 0.
- Result: no `usage_logs` node in the plan (rollup tables + registries + auth/budget only).

```
SIZE auth.users 234 240 kB
SIZE budget.budget_configs 30 96 kB
SIZE budget.user_app_group_budgets -1 16 kB
SIZE usage.daily_aggregates 592 600 kB
SIZE usage.hourly_aggregates 180 216 kB
SIZE usage.monthly_aggregates 468 288 kB
SIZE usage.usage_logs 20977 15 MB
Sort  (cost=10828.25..10829.38 rows=455 width=621)
  Sort Key: keys_1.user_id, keys_1.client
  CTE r_dclass
    ->  Hash Left Join  (cost=1.81..27.11 rows=5 width=13)
          Hash Cond: ((g.d)::date = r.date)
          InitPlan 3 (returns $2)
            ->  Result  (cost=0.00..0.01 rows=1 width=4)
          ->  Function Scan on generate_series g  (cost=0.01..20.01 rows=5 width=8)
                Filter: (((d)::date <= '2026-12-04'::date) AND ((d)::date >= COALESCE($2, '2026-12-05'::date)))
          ->  Hash  (cost=1.35..1.35 rows=35 width=26)
                ->  Seq Scan on daily_aggregate_days r  (cost=0.00..1.35 rows=35 width=26)
          SubPlan 2
            ->  Seq Scan on rollup_dirty_marks dm  (cost=0.00..1.03 rows=1 width=4)
                  Filter: (hour_start IS NULL)
  CTE r_months
    ->  Nested Loop Anti Join  (cost=5.20..18.54 rows=1 width=16)
          Join Filter: ((c.d >= m.period) AND (c.d <= m.covered_through) AND ((NOT c.trusted) OR (c.aggregated_at > m.built_at)))
          ->  Bitmap Heap Scan on monthly_aggregate_months m  (cost=5.20..18.35 rows=1 width=16)
                Recheck Cond: (period >= '2026-12-01'::date)
                Filter: ((grain_version >= 3) AND (covered_through <= '2026-12-31'::date) AND (covered_through < '2026-12-04'::date) AND ((tz)::text = 'Asia/Seoul'::text))
                ->  Bitmap Index Scan on monthly_aggregate_months_pkey  (cost=0.00..5.20 rows=140 width=0)
                      Index Cond: (period >= '2026-12-01'::date)
          ->  CTE Scan on r_dclass c  (cost=0.00..0.10 rows=5 width=13)
  CTE r_src
    ->  CTE Scan on r_dclass c_1  (cost=0.00..0.23 rows=5 width=44)
          SubPlan 6
            ->  CTE Scan on r_months m_1  (cost=0.00..0.03 rows=1 width=0)
                  Filter: ((c_1.d >= period) AND (c_1.d <= covered_through))
  CTE u
    ->  HashAggregate  (cost=129.26..131.76 rows=200 width=80)
          Group Key: "*SELECT* 1".user_id, "*SELECT* 1".client
          ->  Append  (cost=0.02..123.87 rows=718 width=54)
                ->  Subquery Scan on "*SELECT* 1"  (cost=0.02..30.58 rows=369 width=54)
                      ->  Seq Scan on monthly_aggregates a  (cost=0.02..26.89 rows=369 width=458)
                            Filter: ((user_id IS NOT NULL) AND ((request_count > 0) OR (web_search_count > 0)) AND (period = ANY ($7)))
                            InitPlan 8 (returns $7)
                              ->  CTE Scan on r_months  (cost=0.00..0.02 rows=1 width=4)
                ->  Subquery Scan on "*SELECT* 2"  (cost=0.11..43.47 rows=208 width=54)
                      ->  Seq Scan on daily_aggregates a_1  (cost=0.11..41.39 rows=208 width=458)
                            Filter: ((user_id IS NOT NULL) AND ((request_count > 0) OR (web_search_count > 0)) AND (date = ANY ($8)))
                            InitPlan 9 (returns $8)
                              ->  CTE Scan on r_src  (cost=0.00..0.11 rows=1 width=4)
                                    Filter: (kind = 'd'::text)
                ->  Subquery Scan on "*SELECT* 3"  (cost=30.89..46.23 rows=141 width=55)
                      ->  Seq Scan on hourly_aggregates a_2  (cost=30.89..44.82 rows=141 width=459)
                            Filter: ((user_id IS NOT NULL) AND ((request_count > 0) OR (web_search_count > 0)) AND (hour_start = ANY ($12)))
                            InitPlan 12 (returns $12)
                              ->  Nested Loop  (cost=3.12..30.89 rows=16 width=8)
                                    InitPlan 11 (returns $10)
                                      ->  Hash Anti Join  (cost=1.18..3.10 rows=16 width=8)
                                            Hash Cond: (h.hour_start = dm_1.hour_start)
                                            InitPlan 10 (returns $9)
                                              ->  CTE Scan on r_src r_src_1  (cost=0.00..0.11 rows=1 width=4)
                                                    Filter: (kind = 'h'::text)
                                            ->  Seq Scan on hourly_aggregate_hours h  (cost=0.00..1.72 rows=17 width=8)
                                                  Filter: ((grain_version >= 3) AND ((tz)::text = 'Asia/Seoul'::text) AND (date = ANY ($9)))
                                            ->  Hash  (cost=1.03..1.03 rows=3 width=8)
                                                  ->  Seq Scan on rollup_dirty_marks dm_1  (cost=0.00..1.03 rows=3 width=8)
                                    ->  CTE Scan on r_src s  (cost=0.00..0.11 rows=1 width=4)
                                          Filter: (kind = 'h'::text)
                                    ->  Function Scan on generate_series b  (cost=0.02..27.52 rows=16 width=8)
                                          Filter: ((s < ('2026-12-04 11:00:00+00'::timestamp with time zone + '00:10:00'::interval)) AND (s = ANY ($10)))
  CTE keys
    ->  HashAggregate  (cost=10547.42..10551.97 rows=455 width=48)
          Group Key: us_1.id, ac.client
          ->  Append  (cost=0.28..10545.15 rows=455 width=48)
                ->  Merge Left Join  (cost=0.28..10538.87 rows=255 width=48)
                      Merge Cond: (us_1.team_id = tm.id)
                      Filter: CASE WHEN (hashed SubPlan 15) THEN (hashed SubPlan 17) WHEN (hashed SubPlan 19) THEN (hashed SubPlan 21) WHEN (hashed SubPlan 23) THEN (hashed SubPlan 25) ELSE true END
                      ->  Nested Loop  (cost=0.15..62.35 rows=510 width=64)
                            ->  Index Scan using idx_users_team_id on users us_1  (cost=0.15..52.15 rows=255 width=32)
                                  Filter: (is_active AND (NOT is_service_account))
                            ->  Function Scan on unnest ac  (cost=0.00..0.02 rows=2 width=32)
                      ->  Materialize  (cost=0.13..13.24 rows=2 width=32)
                            ->  Nested Loop Left Join  (cost=0.13..13.23 rows=2 width=32)
                                  Join Filter: (dp.id = tm.dept_id)
                                  ->  Index Scan using teams_pkey on teams tm  (cost=0.13..12.16 rows=2 width=32)
                                  ->  Materialize  (cost=0.00..1.03 rows=2 width=32)
                                        ->  Seq Scan on departments dp  (cost=0.00..1.02 rows=2 width=32)
                      SubPlan 15
                        ->  Seq Scan on user_allowed_clients p  (cost=0.00..15.40 rows=540 width=16)
                      SubPlan 17
                        ->  Seq Scan on user_allowed_clients p_1  (cost=0.00..15.40 rows=540 width=48)
                      SubPlan 19
                        ->  Seq Scan on team_allowed_clients p_2  (cost=0.00..15.40 rows=540 width=16)
                      SubPlan 21
                        ->  Seq Scan on team_allowed_clients p_3  (cost=0.00..15.40 rows=540 width=48)
                      SubPlan 23
                        ->  Seq Scan on org_allowed_clients p_4  (cost=0.00..15.40 rows=540 width=16)
                      SubPlan 25
                        ->  Seq Scan on org_allowed_clients p_5  (cost=0.00..15.40 rows=540 width=48)
                ->  CTE Scan on u u_1  (cost=0.00..4.00 rows=200 width=48)
  ->  Nested Loop Left Join  (cost=67.85..78.56 rows=455 width=621)
        ->  Aggregate  (cost=10.24..10.25 rows=1 width=8)
              ->  CTE Scan on keys  (cost=0.00..9.10 rows=455 width=0)
        ->  Hash Left Join  (cost=57.61..63.76 rows=455 width=142)
              Hash Cond: (keys_1.user_id = us.id)
              ->  Merge Left Join  (cost=40.83..45.76 rows=455 width=80)
                    Merge Cond: ((keys_1.user_id = u.user_id) AND (keys_1.client = u.client))
                    ->  Limit  (cost=29.19..30.33 rows=455 width=48)
                          ->  Sort  (cost=29.19..30.33 rows=455 width=48)
                                Sort Key: keys_1.user_id, keys_1.client
                                ->  CTE Scan on keys keys_1  (cost=0.00..9.10 rows=455 width=48)
                    ->  Sort  (cost=11.64..12.14 rows=200 width=80)
                          Sort Key: u.user_id, u.client
                          ->  CTE Scan on u  (cost=0.00..4.00 rows=200 width=80)
              ->  Hash  (cost=13.57..13.57 rows=257 width=78)
                    ->  Seq Scan on users us  (cost=0.00..13.57 rows=257 width=78)
```
