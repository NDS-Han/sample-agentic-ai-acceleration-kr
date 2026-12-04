// Copyright 2026 © Amazon.com and Affiliates: This deliverable is considered Developed Content as defined in the AWS Service Terms.

import { Suspense } from 'react';
import { getTranslations } from 'next-intl/server';
import type { AnalyticsFilterForm } from '@/types/api';
import type { PeriodType, GroupByType } from '@/types/enums';
import { SkeletonCard } from '@/components/common/SkeletonCard';
import { ErrorState } from '@/components/common/ErrorState';
import { buildAnalyticsQuery, fetchAnalyticsOnce } from '@/lib/utils/analyticsQuery';
import { RegisterScreenContext } from '@/components/chat/RegisterScreenContext';
import { AnalyticsFilter } from '@/components/analytics/AnalyticsFilter';
import { ROIMetricsCards } from '@/components/analytics/ROIMetricsCards';
import { CostTrendChart } from '@/components/analytics/CostTrendChart';
import { BreakdownChart } from '@/components/analytics/BreakdownChart';
import { TokenAnalysisCard } from '@/components/analytics/TokenAnalysisCard';
// ProductivityCards 제거 — git/IDE 연동 파이프라인 미구축으로 productivity_events·
// git_events 가 항상 0행이라 코드라인/커밋/PR/개발자 카드가 무의미. 연동 구현
// 후 복원. DEVLOG §21 "개발 필요" 참조. (ingest 엔드포인트는 admin-api 에 보존.)
import { ExportButton } from '@/components/analytics/ExportButton';
import { RefreshButton } from '@/components/analytics/RefreshButton';
import { ModelCostDetail } from '@/components/analytics/ModelCostDetail';
import { UserModelSection, UserModelSkeleton } from '@/components/analytics/UserModelSection';
import type { UserModelFilters } from '@/components/analytics/userModel';
import { fetchAvailablePeriods } from '@/lib/actions/dashboard';
import { fetchModelCostAnalytics } from '@/lib/actions/analytics-models';
import { customRangeIssue, isMonth, resolveMonth } from '@/lib/utils/period';
import { pageTitle } from '@/lib/pageMetadata';
import { DataFreshness, type FreshnessMeta } from '@/components/common/DataFreshness';

// Next 15: searchParams 는 Promise — 페이지에서 await 한 뒤 resolve 된 값을 쓴다.
interface AnalyticsSearchParams {
  period?: string;
  start_date?: string;
  end_date?: string;
  group_by?: string;
  scope?: string;
  client?: string;
}

interface AnalyticsPageProps {
  searchParams: Promise<AnalyticsSearchParams>;
}

/**
 * period 는 이제 'YYYY-MM'(월 선택기) 또는 'custom'(직접 날짜)만 의미를 가진다.
 * 레거시 7d/30d/90d 가 들어와도 월 선택기가 effectiveMonth 로 덮어쓰므로 무해.
 * filter.period 에는 custom 이면 'custom', 아니면 실제 월 문자열을 그대로 실어
 * resolveMonth 가 존중하게 한다.
 */
function parseFilter(
  searchParams: AnalyticsSearchParams,
  effectiveMonth: string,
): AnalyticsFilterForm {
  const validGroupBys: GroupByType[] = ['model', 'team', 'user'];
  const isCustom = searchParams.period === 'custom';

  const group_by = validGroupBys.includes(searchParams.group_by as GroupByType)
    ? (searchParams.group_by as GroupByType)
    : 'model';

  return {
    // custom 이면 'custom', 아니면 적용 월(YYYY-MM)을 period 에 직접 — resolveMonth 가 honor.
    period: (isCustom ? 'custom' : effectiveMonth) as PeriodType,
    group_by,
    start_date: searchParams.start_date ?? null,
    end_date: searchParams.end_date ?? null,
    scope: searchParams.scope ?? null,
    // 대시보드 client 필터의 드릴다운 보존(R25-N-UI4). 유효 앱 값만 통과시킨다 —
    // 임의 문자열이면 백엔드가 필터 값으로 그대로 쓸 수 있으므로 허용 집합으로 좁힌다.
    client: ['claude-code', 'cowork', 'codex', 'other'].includes(searchParams.client ?? '')
      ? searchParams.client
      : null,
  };
}

const GROUP_BY_LABEL: Record<GroupByType, string> = {
  model: '모델별',
  team: '팀별',
  user: '사용자별',
};

/**
 * 퀵챗 화면 컨텍스트 등록 — "지금 보는 분석 화면(적용 월/그룹)".
 *
 * analytics 는 표시 데이터를 자식 컴포넌트(ROIMetricsCards 등)가 각자 fetch 하므로
 * (모니터링과 달리 페이지 레벨 데이터가 없음), 컨텍스트 등록용으로 동일 집계 요약을
 * 독립적으로 한 번 더 조회한다. 자체 Suspense 경계 → 본문 렌더를 막지 않음.
 * cost_summary 는 순수 집계(요청/토큰/비용/활성자 수)라 PII 없음 — 헤드라인 수치만 동봉.
 */
async function ContextSection({
  filter,
  latestMonth,
  periodLabel,
}: {
  filter: AnalyticsFilterForm;
  latestMonth: string;
  periodLabel: string;
}) {
  interface CostSummaryResponse {
    cost_summary?: {
      total_requests: number;
      total_tokens: number;
      total_cost_usd: number;
      active_users: number;
      avg_cost_per_user_usd: number;
    };
  }
  // 표시 컴포넌트(ROIMetricsCards 등)와 **동일** buildAnalyticsQuery → 바이트 동일
  // 요청 → Next.js 요청 메모이제이션으로 1회 호출로 dedup(중복 네트워크 방지).
  const data = await fetchAnalyticsOnce<CostSummaryResponse>(
    JSON.stringify(buildAnalyticsQuery(filter, latestMonth)),
  ).catch(() => null);

  const s = data?.cost_summary;
  return (
    <RegisterScreenContext
      page="사용량 분석 (ROI)"
      period={periodLabel}
      data={{
        그룹기준: GROUP_BY_LABEL[filter.group_by],
        ...(s
          ? {
              총요청수: s.total_requests,
              총토큰수: s.total_tokens,
              총비용USD: Number(s.total_cost_usd ?? 0),
              활성사용자수: s.active_users,
              사용자당평균비용USD: Number(s.avg_cost_per_user_usd ?? 0),
            }
          : {}),
      }}
    />
  );
}

/**
 * 집계 기준 시각 + 지연 날짜 칩 — 개요(/admin/analytics) 응답 메타. 표시 컴포넌트와 같은
 * buildAnalyticsQuery 라 요청 메모이제이션으로 추가 호출이 없다.
 */
async function FreshnessSection({ filter, latestMonth }: { filter: AnalyticsFilterForm; latestMonth: string }) {
  const data = await fetchAnalyticsOnce<FreshnessMeta>(
    JSON.stringify(buildAnalyticsQuery(filter, latestMonth)),
  ).catch(() => null);
  return <DataFreshness meta={data} className="px-1" />;
}

/**
 * 모델별 상세 비용 섹션 — 과거엔 /analytics/models 별도 페이지였다. 개요 카드·
 * 차트와 같은 화면에 붙었으므로 같은 필터(월/custom 구간·scope)를 그대로 전달한다
 * (group_by 는 이 섹션의 고정 차원이라 적용하지 않는다). 백엔드 /admin/analytics/models
 * 도 같은 필터·TEAM_LEADER 격리를 받는다.
 */
async function ModelCostSection({
  filter,
  latestMonth,
}: {
  filter: AnalyticsFilterForm;
  latestMonth: string;
}) {
  const data = await fetchModelCostAnalytics({
    period: resolveMonth(filter, latestMonth),
    start_date: filter.period === 'custom' ? filter.start_date : null,
    end_date: filter.period === 'custom' ? filter.end_date : null,
    scope: filter.scope ?? 'all',
    client: filter.client ?? undefined,
  }).catch(() => null);
  // 같은 섹션의 형제 카드들은 compact 에러 — 여기만 전체 크기면 섹션 높이가
  // 튄다.
  return data ? <ModelCostDetail data={data} /> : <ErrorState compact />;
}

export const generateMetadata = pageTitle('nav', 'analytics');

export default async function AnalyticsPage(props: AnalyticsPageProps) {
  const searchParams = await props.searchParams;
  const t = await getTranslations('analytics');
  // 월 데이터 소스 (대시보드와 동일: /admin/dashboard/periods).
  const { periods, latest } = await fetchAvailablePeriods();

  // 적용 월 결정: ?period 가 데이터 있는 월이면 존중, 아니면 latest.
  const requested = searchParams.period;
  const effectiveMonth = isMonth(requested) && periods.includes(requested) ? requested : latest;

  const filter = parseFilter(searchParams, effectiveMonth);
  // custom 구간이 조회 불가(한쪽만·형식 오류/시작>끝/1년 초과)면 **아무것도 조회하지
  // 않는다**. 예전엔 끝 날짜만 넣어도 조회가 나가 'Successful Requests 0 · $0.00 ·
  // 집계된 사용량 없음' 이 떠서 실제 0 사용량처럼 읽혔다. 이유 안내는 필터의 날짜
  // 입력 아래 한 곳에만 두고(배너 중복 없음), 데이터 자리는 '구간 미선택' 빈 상태.
  const rangeIssue = filter.period === 'custom' ? customRangeIssue(filter.start_date, filter.end_date) : null;
  // 차트 key: custom 이면 날짜 구간, 아니면 월 — 변경 시 remount + 재요청.
  const sectionKey =
    filter.period === 'custom'
      ? `custom-${filter.start_date ?? ''}-${filter.end_date ?? ''}`
      : effectiveMonth;
  // 컨텍스트용 사람이 읽는 기간 라벨.
  const periodLabel =
    filter.period === 'custom'
      ? `${filter.start_date ?? '?'} ~ ${filter.end_date ?? '?'}`
      : `${effectiveMonth} 월간`;

  // 사용자 × 모델 섹션 필터 — 다른 analytics 호출(buildAnalyticsQuery/ModelCostSection)
  // 과 같은 값: 적용 월, custom 이면 두 날짜, scope(기본 all), 'all' 이 아닌 client.
  const userModelFilters: UserModelFilters = {
    period: resolveMonth(filter, effectiveMonth),
    start_date: filter.period === 'custom' ? filter.start_date : null,
    end_date: filter.period === 'custom' ? filter.end_date : null,
    scope: filter.scope ?? 'all',
    client: filter.client && filter.client !== 'all' ? filter.client : null,
  };

  return (
    <div className="space-y-6">
      {/* 퀵챗 화면 컨텍스트 등록(렌더 null) — 적용 월/그룹/집계 헤드라인. PII 없음.
          구간이 조회 불가면 등록하지 않는다(조회도 하지 않는다). */}
      {!rangeIssue && (
        <Suspense key={`ctx-${sectionKey}-${filter.group_by}`} fallback={null}>
          <ContextSection filter={filter} latestMonth={effectiveMonth} periodLabel={periodLabel} />
        </Suspense>
      )}

      <div className="flex flex-wrap items-center justify-between gap-3">
        <h1 className="text-2xl font-bold">{t('pageTitle')}</h1>
        <div className="flex flex-wrap items-center gap-2">
          <AnalyticsFilter defaultValue={filter} periods={periods} currentMonth={effectiveMonth} />
          <RefreshButton disabled={!!rangeIssue} />
          <ExportButton filter={filter} latestMonth={effectiveMonth} disabled={!!rangeIssue} />
        </div>
      </div>

      {!rangeIssue && (
        <Suspense key={`fresh-${sectionKey}-${filter.group_by}`} fallback={null}>
          <FreshnessSection filter={filter} latestMonth={effectiveMonth} />
        </Suspense>
      )}

      {/* custom 구간은 이관(seed) 사용량이 빠진다 — 월 버킷 개념이라 임의 일자에
          사상 불가. 차트가 조용히 달라 보이는 것보다 이유를 표시하는 편이 낫다. */}
      {filter.period === 'custom' && !rangeIssue && (
        <div className="rounded-apple border border-border bg-muted/30 px-3 py-2 text-xs text-muted-foreground">
          {t('customSeedHint')}
        </div>
      )}

      {/* R2-N-j — 대시보드에서 client 파라미터로 드릴다운해 온 상태를 표시.
          없으면 필터가 걸린 줄 모르고 "전체 앱" 수치로 오인한다. */}
      {filter.client && (
        <div className="flex items-center gap-2 rounded-apple border border-primary/30 bg-primary/5 px-3 py-2 text-sm">
          <span className="text-muted-foreground">{t('clientFilterLabel')}</span>
          <span className="font-medium text-foreground">{filter.client}</span>
          <a
            href={`/analytics?period=${filter.period === 'custom' ? 'custom' : effectiveMonth}` +
              (filter.period === 'custom' && filter.start_date ? `&start_date=${filter.start_date}` : '') +
              (filter.period === 'custom' && filter.end_date ? `&end_date=${filter.end_date}` : '') +
              `&group_by=${filter.group_by}${filter.scope ? `&scope=${filter.scope}` : ''}`}
            className="ml-auto text-xs text-primary hover:underline"
          >
            {t('clientFilterClear')}
          </a>
        </div>
      )}

      {/* 각 섹션은 개별 Suspense. key 에 적용 월/날짜 포함 — 변경 시 재요청 */}
      {rangeIssue ? (
        // 중립 빈 상태 — 0 지표를 그리지 않는다. 이유 문구는 필터에만(중복 금지).
        <div
          data-testid="custom-range-empty"
          className="rounded-apple border border-dashed border-border px-4 py-10 text-center text-sm text-muted-foreground"
        >
          {t('customRangeEmpty')}
        </div>
      ) : (
        <>
          <Suspense key={`roi-${sectionKey}`} fallback={<SkeletonCard count={4} />}>
            <ROIMetricsCards filter={filter} latestMonth={effectiveMonth} />
          </Suspense>

          <div className="grid grid-cols-1 items-start gap-6 lg:grid-cols-2">
            <div className="self-start">
              <Suspense key={`trend-${sectionKey}`} fallback={<SkeletonCard count={1} />}>
                <CostTrendChart filter={filter} latestMonth={effectiveMonth} />
              </Suspense>
            </div>
            <div className="self-start">
              <Suspense key={`breakdown-${sectionKey}`} fallback={<SkeletonCard count={1} />}>
                <BreakdownChart filter={filter} latestMonth={effectiveMonth} />
              </Suspense>
            </div>
            {/* 사용자 × 모델 토큰 사용량 — By User 모드 전용, Cost by User 바로 아래 전체 폭.
                클라이언트가 프록시로 직접 조회하므로 표 조작이 페이지를 다시 그리지 않는다. */}
            {filter.group_by === 'user' && (
              <div className="lg:col-span-2">
                <Suspense
                  key={`usermodels-${sectionKey}-${filter.scope ?? 'all'}-${filter.client ?? 'all'}`}
                  fallback={<UserModelSkeleton />}
                >
                  <UserModelSection
                    key={`usermodels-${sectionKey}-${filter.scope ?? 'all'}-${filter.client ?? 'all'}`}
                    filters={userModelFilters}
                  />
                </Suspense>
              </div>
            )}
            {/* 토큰 버킷 비율(input/output/cache read/write) — 전체 폭 카드,
                내부는 도넛+목록 중앙 정렬(dashboard app share 와 같은 레이아웃). */}
            <Suspense key={`token-${sectionKey}`} fallback={<SkeletonCard count={1} />}>
              <div className="lg:col-span-2">
                <TokenAnalysisCard filter={filter} latestMonth={effectiveMonth} />
              </div>
            </Suspense>
          </div>

          {/* 모델별 상세 — 기간(scope 포함)이 바뀌면 재요청. group_by 는 고정(model). */}
          <Suspense
            key={`models-${sectionKey}-${filter.scope ?? 'all'}`}
            fallback={<SkeletonCard count={2} />}
          >
            <ModelCostSection filter={filter} latestMonth={effectiveMonth} />
          </Suspense>
        </>
      )}
    </div>
  );
}
