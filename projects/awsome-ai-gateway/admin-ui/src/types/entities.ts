// Copyright 2026 © Amazon.com and Affiliates: This deliverable is considered Developed Content as defined in the AWS Service Terms.

import type {
  AlertLevel,
  BudgetScope,
  KeyStatus,
  OrgNodeType,
  RateLimitScope,
  UserRole,
} from './enums';

// ─── Auth / Session ───────────────────────────────────────────────────────────

export interface AdminSession {
  user_id: string;
  email: string;
  display_name: string;
  role: UserRole;
  team_id: string | null;
  department_id: string | null;
  issued_at: string; // ISO 8601
  expires_at: string; // ISO 8601
}

// ─── Virtual Keys ─────────────────────────────────────────────────────────────

export interface VirtualKeyListItem {
  key_id: string;
  key_prefix: string;
  user_id: string;
  user_email: string | null;
  status: KeyStatus;
  created_at: string; // ISO 8601
  expires_at: string | null; // ISO 8601
  last_used_at: string | null; // ISO 8601
  kind?: string; // 'exchange' | 'sts' | 'internal' | 'service'
  issued_by_email?: string | null;
  last_request_at?: string | null; // ISO 8601 — usage_logs 집계
}

// ─── Service accounts ─────────────────────────────────────────────────────────

export interface ServiceAccountReadiness {
  team_budget_ok: boolean;
  allowed_clients_clear: boolean;
  usable_models: number;
}

export interface ServiceAccountItem {
  user_id: string;
  email: string;
  display_name: string;
  team_id: string | null;
  team_name: string | null;
  is_active: boolean;
  readiness: ServiceAccountReadiness;
  active_key_id: string | null;
  active_key_prefix: string | null;
  active_key_issued_at: string | null;
  active_key_expires_at: string | null;
  last_request_at: string | null;
  active_key_last_request_at: string | null;
  month_requests: number;
  month_tokens: number;
  month_cost_usd: number;
}

export interface ServiceAccountListResponse {
  items: ServiceAccountItem[];
  max_ttl_days: number;
  /** features.service_keys=false 배포면 false — 발급 버튼을 숨긴다 */
  service_keys_enabled?: boolean;
}

export interface IssueServiceKeyResponse {
  key_id: string;
  key_prefix: string;
  user_id: string;
  status: string;
  expires_at: string | null;
  virtual_key: string | null;
}

// ─── Budgets ──────────────────────────────────────────────────────────────────

export interface ManagedByInfo {
  source: string;
  since: string;
  field: string;
}

export interface BudgetSummaryItem {
  target_id: string;
  target_type: BudgetScope;
  target_name: string;
  team_id?: string | null;
  is_active?: boolean;
  limit: number | null;  // null = 개인 예산 미설정 (팀 예산 적용)
  used: number;
  remaining: number | null;
  usage_pct: number | null;
  alert_level: AlertLevel;
  /** TEAM 행만: 기본 유저 cap D(§3-2). USER 행은 항상 null/부재. */
  default_user_cap_usd?: number | null;
  /** USER 행만: cap 출처 — 'individual'(A_u) | 'team_default'(D) | null(팀 한도만). */
  cap_source?: 'individual' | 'team_default' | null;
  /** TEAM 행만: 다운그레이드 최신 배치 규칙 수 + 활성 여부(펼친 패널과 같은 기준). */
  downgrade_rule_count?: number | null;
  downgrade_enabled?: boolean | null;
  // 저장된 알림 임계값. ⚠️ 예전에는 서버가 이 값을 돌려주지 않아서 SetBudgetDialog 가
  // 항상 [80,90,100] 으로 초기화됐다 — 50% 를 저장한 뒤 다시 열면 저장한 값이 사라진
  // 것처럼 보였다. null = 예산 미설정, [] = "알림 없음"(유효한 설정).
  alert_thresholds?: number[] | null;
  managed_by?: ManagedByInfo;
  default_cap_managed_by?: ManagedByInfo;
}

// ─── Models ───────────────────────────────────────────────────────────────────

export interface ModelListItem {
  alias: string;
  provider: string;
  model_id: string;
  endpoint_url: string | null;
  is_active: boolean;
  input_price_per_1k: number;
  output_price_per_1k: number;
  cache_creation_5m_price_per_1k: number;
  cache_creation_1h_price_per_1k: number;
  cache_read_price_per_1k: number;
  /** 장문(>threshold) 구간 단가 — threshold 가 null 이면 무티어 모델이고
      아래 5개는 무의미(전부 null). 카탈로그 동기화가 안 되는 모델은
      생성/편집 폼에서 수동 입력한다(백엔드 all-or-none 규약). */
  long_context_threshold_tokens: number | null;
  long_context_input_price_per_1k: number | null;
  long_context_output_price_per_1k: number | null;
  long_context_cache_creation_5m_price_per_1k: number | null;
  long_context_cache_creation_1h_price_per_1k: number | null;
  long_context_cache_read_price_per_1k: number | null;
  /** current_pricing 행 존재 여부 — false 면 위 가격 필드는 placeholder(0)로
      '$0.00000/M' 가 아니라 '—' 로 렌더해야 한다. */
  has_pricing: boolean;
  /** null = API 에 스펙이 등록돼 있지 않음. 0K 처럼 가짜 값으로 렌더 금지. */
  max_tokens: number | null;
  context_window: number | null;
  /** 카탈로그 등록일(모델 릴리즈일이 아님). ISO. */
  created_at: string | null;
  description: string | null;
  display_name: string | null;
  /** 모델×앱 허용 축. null=제한 없음, []=모든 앱 차단, 목록=그 앱만. 편집은 /apps. */
  allowed_clients: string[] | null;
  /** 모델 레벨 크로스계정 라우팅(0049) — null=미지정(클라이언트 프로필 폴백).
      ARN 이 있으면 이 모델의 호출은 그 계정의 Bedrock 으로 나간다. */
  account_role_arn: string | null;
  external_id: string | null;
  region: string | null;
}

// ─── Team Model Access ───────────────────────────────────────────────────────

export interface TeamAllowedModels {
  team_id: string;
  model_aliases: string[];
}

// ─── Auto-Downgrade ──────────────────────────────────────────────────────────

export interface DowngradeRule {
  id: string;
  from_model_alias: string;
  to_model_alias: string;
  threshold_pct: number;
  is_active: boolean;
  created_at: string;
}

export interface AutoDowngradeConfig {
  scope: string;
  scope_id: string;
  enabled: boolean;
  rules: DowngradeRule[];
}

/** GET /admin/budgets/{scope}/{scope_id} — 예산 다이얼로그 prefill 용 현재 설정. */
export interface BudgetConfigDetail {
  configured: boolean;
  max_budget_usd: string | null;
  policy: 'HARD_BLOCK' | 'SOFT_WARNING' | 'THROTTLE' | null;
  /** null = 서버값 불명(Redis 키 미스) — PUT 생략으로 보존해야 한다. */
  alert_thresholds: number[] | null;
  default_user_cap_usd: string | null;
  managed_by?: ManagedByInfo;
  default_cap_managed_by?: ManagedByInfo;
}

// ─── Rate Limits ──────────────────────────────────────────────────────────────

export interface RateLimitConfig {
  target_id: string;
  scope: RateLimitScope;
  rpm: number | null; // requests per minute
  tpm: number | null; // tokens per minute
  cpm: number | null; // cost per minute (USD)
  cph: number | null; // cost per hour (USD)
}

// ─── Organisation Tree ────────────────────────────────────────────────────────

/**
 * 조직 트리 검색창의 사용자 결과 1건.
 *
 * `UserResponse` 와 별개인 이유: 검색은 트리에서 노드를 찾아 선택하는 용도라
 * created_at/is_active 가 불필요하고, 반대로 `team_id` 가 **반드시** 필요하다 —
 * 팀 멤버는 트리에서 lazy-load 되므로 조상 경로를 펼치려면 팀 id 를 알아야 한다.
 */
export interface UserSearchItem {
  id: string;
  email: string;
  saml_email?: string | null;
  display_name: string;
  role: UserRole;
  team_id: string | null;
  team_name: string | null;
}

export interface OrgNodeMeta {
  /** 항상 **사람 수**. 노드 타입과 무관하다(admin-api OrgNodeMeta 주석 참조). */
  member_count: number | null;
  /** 하위 팀 수. DEPARTMENT / ORGANIZATION 만 채워지고 TEAM·USER 는 null. */
  team_count: number | null;
  leader_name: string | null;
  leader_user_id: string | null;
  email: string | null;
  saml_email?: string | null;
  role: UserRole | null;
  team_name: string | null;
  /** USER 만 — 앱/모델 정책 개별 override 존재 여부(트리 점 표시). */
  has_custom_policies?: boolean | null;
  /** TEAM 만 — 개별 설정을 가진 활성 멤버 수. */
  custom_policy_count?: number | null;
  /** TEAM(과 그 USER) — 예산 관리와 같은 팀 표시 이름("NDS_Developers"). 구 API 는 없음. */
  team_display_name?: string | null;
  // budgets / rate-limits 트리에서 동일한 OrgTree 컴포넌트를 재사용하면서
  // 우측 패널에 보여줄 데이터를 메타로 붙인다.
  budget?: {
    limit: number | null;
    used: number;
    remaining: number | null;
    usage_pct: number | null;
    alert_level: AlertLevel;
  };
  rateLimit?: {
    config: RateLimitConfig | null;
    scope: RateLimitScope;
    inherited_from: string | null;
    is_active: boolean;
  };
}

export interface OrgTreeNode {
  id: string;
  name: string;
  type: OrgNodeType;
  children: OrgTreeNode[];
  meta: OrgNodeMeta;
}

// ─── CLI Downloads ────────────────────────────────────────────────────────────

export interface CLIDownloadItem {
  os: string;
  arch: string;
  filename: string;
  download_url: string;
  version: string;
  file_size_bytes: number;
  checksum_sha256: string;
}

// ─── Analytics breakdowns ─────────────────────────────────────────────────────

// ⚠️ 대시보드 KPI·ROI 계열은 여기가 아니라 actions/dashboard.ts·actions/analytics*.ts
// 의 와이어 타입이 계약이다 — 예전 이 파일에 있던 DashboardKPI/ROIAnalyticsResponse
// 타입들은 실제 응답(total_cost_usd·budget_utilization_pct)과 다른 필드명
// (total_usage_usd·budget_utilization_percent)이었고 아무 데도 안 쓰여 삭제했다.

export interface ModelBreakdown {
  model_alias: string;
  cost_usd: number;
  token_count: number;
  request_count: number;
}

export interface TeamBreakdown {
  team_id: string;
  team_name: string;
  cost_usd: number;
  token_count: number;
  request_count: number;
}

/** /admin/analytics `by_user` 항목(Cost by User 막대). */
export interface UserBreakdown {
  /** 실사용자면 항상 있다 — 막대 클릭 시 사용자×모델 상세를 바로 연다. 구버전 API 는 없음. */
  user_id?: string | null;
  user: string;
  email: string;
  cost_usd: number;
  requests: number;
}

// ─── Budget Allocation ────────────────────────────────────────────────────────

export interface AllocationEntry {
  target_id: string;
  target_name: string;
  target_type: BudgetScope;
  /** USER 행의 계정 역할(ADMIN|TEAM_LEADER|USER). TEAM 행은 null/부재. */
  target_role?: string | null;
  allocated_usd: number;
  used_usd: number;
  remaining_usd: number;
  alert_level: AlertLevel;
  /** USER 행만: cap 출처 — 'individual'(A_u 명시 설정) | 'team_default'(D 상속)
   *  | null(개인 cap 없음, 팀 한도만). TEAM 행은 null/부재. */
  cap_source?: 'individual' | 'team_default' | null;
  /** USER 행만: 실효 cap = A_u ?? D. 개인 cap 없으면 null(팀 한도만). */
  effective_cap_usd?: number | null;
  managed_by?: ManagedByInfo;
}

export interface TeamBudgetAllocation {
  team_id: string;
  team_name: string;
  total_budget_usd: number;
  entries: AllocationEntry[];
  /** 팀 기본 유저 cap D(§3-2). null = 미설정. */
  default_user_cap_usd?: number | null;
  /** ΣA_u — 개별 cap 합계(D 제외). */
  sum_allocated_usd?: number | null;
  /** (ΣA_u + D × N_미설정) / T — >1 이면 초과 약정. */
  overcommit_ratio?: number | null;
}

// ─── UI State ─────────────────────────────────────────────────────────────────

export interface ToastNotification {
  type: 'success' | 'error' | 'warning' | 'info';
  message: string;
  auto_dismiss_ms: number | null;
}

export interface FormFieldError {
  field: string;
  message: string;
}


// ─── Effective Policy (GET /admin/users/{id}/effective-policy) ────────────────

export interface EffectivePolicyCell {
  client: string;
  model_alias: string;
  allowed: boolean;
  blocked_by: string[]; // "user_app" | "user_model" | "model_app"
}

export interface EffectiveBudgetEntry {
  scope: string;
  client: string | null;
  max_budget_usd: string;
  used_usd: string | null;
  policy: string;
}

export interface EffectiveRateLimitEntry {
  scope: string;
  model_alias: string | null;
  rpm_limit: number | null;
  tpm_limit: number | null;
  cpm_limit_usd: string | null;
  cph_limit_usd: string | null;
}

export interface EffectiveDowngradeRule {
  scope: string;
  threshold_pct: number;
  from_model_alias: string;
  to_model_alias: string;
}

export interface EffectivePolicyModel {
  alias: string;
  output_price_per_1k: string | null;
  /** 카탈로그 표시명 — 현재 admin-api 응답에는 없다(있으면 라벨에 쓴다). */
  display_name?: string | null;
}

/** 다이어그램/정책 카드가 요구하는 최소 모델 정보 — ModelListItem 이 이를
 *  구조적으로 만족하므로 어느 소스든 그대로 넘길 수 있다. */
export interface PolicyModelRef {
  alias: string;
  output_price_per_1k: number | null;
  /** 표시명 — modelDisplay(alias, display_name) 재료. 없으면 alias 로 표기. */
  display_name?: string | null;
}

export interface EffectivePolicy {
  // 팀 스코프 뷰(GET /admin/teams/{id}/effective-policy)에서는 null.
  user_id: string | null;
  email: string | null;
  team_id: string | null;
  team_name: string | null;
  allowed_clients: string[] | null;
  allowed_clients_source: 'user' | 'team' | 'organization' | 'none';
  allowed_models: string[] | null;
  allowed_models_source: 'user' | 'team' | 'none';
  web_search: Record<string, boolean>;
  cells: EffectivePolicyCell[];
  budgets: EffectiveBudgetEntry[];
  rate_limits: EffectiveRateLimitEntry[];
  downgrade_rules: EffectiveDowngradeRule[];
  // cells + 규칙에 등장하는 별칭의 현재 output 단가 — /admin/models 가
  // ADMIN 전용이라 비-ADMIN 소비자(/my)용으로 응답에 포함된다.
  models?: EffectivePolicyModel[];
  /** 웹 검색 통제(검색 수 기준, 예산과 별개) — 유효 월 한도·사용·잔여·팀 풀·요청당 상한. */
  web_search_quota?: WebSearchQuotaEffective | null;
}

// ── 서비스 계정 키 단위 사용량 (GET /admin/service-accounts/{id}/usage) ──

export interface ServiceAccountKeyUsageItem {
  key_id: string;
  key_prefix: string;
  status: 'ACTIVE' | 'EXPIRED' | 'REVOKED';
  issued_at: string;
  expires_at: string;
  revoked_at: string | null;
  last_used_at: string | null;
  requests: number;
  cost_usd: number;
  last_request_at: string | null;
}

export interface ServiceAccountUsageResponse {
  user_id: string;
  email: string;
  display_name: string;
  team_id: string | null;
  team_name: string | null;
  period: string;
  attribution_since: string;
  keys: ServiceAccountKeyUsageItem[];
  summary: {
    requests: number;
    success: number;
    error: number;
    timeout: number;
    input_tokens: number;
    output_tokens: number;
    cache_creation_tokens: number;
    cache_read_tokens: number;
    reasoning_tokens: number;
    web_search_count: number;
    cost_usd: number;
    avg_latency_ms: number | null;
    last_request_at: string | null;
    unattributed_requests: number;
    unattributed_cost_usd: number;
  };
  by_model: {
    model_alias: string;
    requests: number;
    tokens: number;
    cost_usd: number;
    cost_share: number;
  }[];
  daily: { date: string; requests: number; tokens: number; cost_usd: number }[];
  /** 모니터링 전용 웹 검색 — summary.cost_usd(모델 비용)·예산과 별개. 구 캐시 응답엔 없을 수 있다. */
  web_search?: WebSearchUsage;
}

/**
 * AgentCore 웹 검색 사용량(admin-api ``web_search``). **모니터링 전용** — 모델 비용
 * (``cost_usd``·``total_cost_usd``)과 예산·요청 한도 어디에도 포함되지 않는다.
 *
 * ``cost_usd === null`` 은 "미추적"(비용 추적 이전 사용분) — $0(무료)으로 그리면 안 된다.
 * ``untracked_queries > 0`` 이면 ``cost_usd`` 는 추적된 부분만의 합계다.
 */
/** Total (charged) — admin-api ChargedBreakdown(wave 3). 웹 검색 null = 미추적($0 아님). */
export interface ChargedBreakdown {
  success_usd: number;
  /** ERROR + TIMEOUT 중 프로바이더가 토큰을 처리해 청구된 부분. */
  failed_usd: number;
  /** 클라이언트가 끊은 스트림(CANCELLED)의 청구분. */
  cancelled_usd: number;
  model_usd: number;
  web_search_usd: number | null;
  total_usd: number;
}

export interface WebSearchUsage {
  queries: number;
  cost_usd: number | null;
  untracked_queries: number;
  /** ISO — 워커가 처음 비용을 기록한 시각. 아직 없으면 null. (화면에는 표시하지 않는다.) */
  tracking_since: string | null;
  /** features.web_search 배포 여부 — 표시 규칙(lib/utils/webSearchVisibility)의 입력. */
  deployed?: boolean;
  /** 현재 단가 USD / 1,000 queries(문자열 Decimal) — ⓘ 툴팁용. */
  price_per_1k_queries?: string;
}

// ── 감사 로그 (GET /admin/audit/logs) ──

export type AuditActorKind = 'user' | 'service_token' | 'dev' | 'unknown';

export interface AuditServiceTokenRef {
  id: string;
  name: string;
  token_prefix: string;
}

export interface AuditLogItem {
  id: string;
  timestamp: string;
  action: string;
  group: string;
  actor_user_id: string;
  actor_role: string;
  actor_email: string | null;
  actor_display_name: string | null;
  actor_kind: AuditActorKind;
  service_token: AuditServiceTokenRef | null;
  resource_type: string;
  resource_id: string;
  changes: Record<string, unknown>;
  result: string;
  ip_address: string;
  request_id: string;
}

export interface AuditLogListResponse {
  items: AuditLogItem[];
  pagination: { cursor: string | null; limit: number; has_more: boolean };
}

export interface AuditActionGroup {
  key: string;
  actions: string[];
}

export interface AuditActionCatalogResponse {
  groups: AuditActionGroup[];
}

// ── 웹 검색 통제 (GET /admin/web-search-quotas, budget.web_search_policies) ──
// 검색 수 기준 — 예산·HARD_BLOCK 과 별개. 한도에 닿으면 게이트웨이가 web_search 도구만 뺀다.

export interface WebSearchQuotaEffective {
  period: string;
  /** 개인 월 한도(null = 무제한). 팀 뷰에서는 null. */
  monthly_limit: number | null;
  monthly_limit_source: 'user' | 'organization' | 'none';
  used: number;
  remaining: number | null;
  /** 팀 공용 풀(null = 무제한 또는 팀 없음). */
  team_pool_limit: number | null;
  team_used: number;
  team_remaining: number | null;
  per_request_cap: number;
  per_request_cap_source: 'user' | 'team' | 'organization' | 'default';
}

export interface WebSearchPolicyValues {
  monthly_query_limit: number | null;
  per_request_cap: number | null;
}

export interface WebSearchQuotaTeamItem extends WebSearchPolicyValues {
  team_id: string;
  team_name: string;
  dept_name: string | null;
  used: number;
}

export interface WebSearchQuotaUserItem extends WebSearchPolicyValues {
  user_id: string;
  email: string;
  display_name: string | null;
  team_name: string | null;
  used: number;
}

export interface WebSearchQuotaOverview {
  period: string;
  default_per_request_cap: number;
  org: (WebSearchPolicyValues & { updated_at: string | null }) | null;
  org_used: number;
  teams: WebSearchQuotaTeamItem[];
  users: WebSearchQuotaUserItem[];
}
