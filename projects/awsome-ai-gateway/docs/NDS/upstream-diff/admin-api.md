# 관리 API·AICM·데이터 계약

**한국어** · [English](admin-api.en.md) · [비교 목차](README.md)

운영자는 정책의 유효값과 감사 결과를, 개발자는 라우트·캐시·스키마의 계약을 확인합니다. AICM 연동 상태와 범위는 별도 고객 계약을 사용합니다. [AICM 연동](../aicm/README.md)

## 앱·조직·팀·사용자 정책

- **기존** — 관리 API는 사용자·팀·모델과 기본 예산을 관리했습니다.
- **문제점** — 앱별로 허용 모델과 기본 모델을 달리 쓰려면 정책이 여러 위치에 흩어졌습니다. 명시 제한, 상속된 제한과 비어 있는 목록의 의미를 UI와 프록시가 동일하게 해석해야 했습니다.
- **해결** — 앱·팀·조직 접근 설정과 유효 정책 조회를 추가합니다. 사용자/팀 상세에서 상속 출처와 선택 가능한 설정을 보여주고, 쓰기를 사람 관리자·권한 있는 리더 등 허용 범위로 제한합니다. 개발자는 저장값과 실제 요청 평가를 모두 검증합니다.

변경 근거 `53b0964e` · `ba414db6` · `92670d53` · [apps router](../../../admin-api/src/app/routers/apps.py) · [effective-policy tests](../../../admin-api/tests/unit/test_effective_policy.py)

## 모델 등록, 단가 승인과 계정 프로필

- **기존** — 기준에 모델 카탈로그와 기본 단가 관리가 있었습니다.
- **문제점** — 별칭·공급자 ID·호출 계정·장문 가격을 하나의 설정처럼 변경하면 라우팅과 청구가 함께 영향을 받았습니다. 외부 소스의 가격을 미리 보지 않고 반영하기도 어려웠습니다.
- **해결** — 모델 context·가격 티어, 모델별 AWS 계정 라우팅 및 앱 프로필 설정을 추가합니다. 공식 단가의 출처·가격 차이를 미리 보고 적용하며, 비활성화와 삭제는 별개 작업입니다. 테스트는 단가 유효기간·정밀도와 변경 후 카탈로그 무효화를 포함합니다.

변경 근거 `b38045c3` · `ac836b9d` · `1c511714` · [models router](../../../admin-api/src/app/routers/models.py) · [pricing tests](../../../admin-api/tests/unit/test_pricing_sync_service.py)

## 관리 변경 트랜잭션과 조회 부하

- **기존** — 관리 변경은 DB와 Redis 캐시에 걸쳐 있었고, 비용·정책·레이트리밋 화면은 여러 조회 경로를 사용했습니다.
- **문제점** — DB 커밋 전 캐시 변경을 발행하면 저장 실패 이후에도 요청 경로가 바뀔 수 있었습니다. 넓은 조회와 한꺼번에 만드는 export는 관리 DB를 오래 점유했습니다.
- **해결** — 감사와 권한·동시성 보호를 쓰기 경로에 연결하고, DB 커밋 뒤 정책·인증·모델 캐시 무효화를 수행합니다. 조회는 사용량 롤업, 정책 계획 재사용과 배치 조회를 사용하며 export 스트리밍과 분석 풀 격리를 추가했습니다. 예산 캐시 세대는 관리자 쓰기와 프록시 읽기 사이의 계약입니다.

변경 근거 `eed423d6` · `12637277` · `a42cb776` · `f2de565e` · [cache invalidation](../../../admin-api/src/app/core/cache_invalidation.py) · [analytics implementation](../../../admin-api/src/app/services/analytics_service.py)

## AICM 미러와 별도 서비스 토큰

- **기존** — 일반 관리자 API와 서비스 토큰이 있었습니다. AICM을 도입하는 중간 버전에는 별도 `itg-` 자격과 레거시 경로도 있었습니다.
- **문제점** — 통합 토큰이 사람 관리자 API 전반에 쓰이거나 일반 토큰과 섞이면 의도한 권한과 계약을 확인하기 어려웠습니다. 레거시와 미러가 동시에 살아 있으면 연동 대상도 모호합니다.
- **해결** — `/aicm/v1/admin/*`에 26개 계약 항목과 HTTP method/path 25개를 allowlist로 노출합니다. 공통 budget summary는 USER와 TEAM으로 조회합니다. 최초 scoped `svc-` 발급은 사람 관리자의 `POST /admin/service-tokens`에서 하며, scope·CIDR·요청 제한·만료를 적용합니다. 사람 JWT·일반 `svc-`와 scoped 토큰의 경계를 분리하고 회전 시 승인 범위를 유지합니다.

변경 근거 `e70d8bed` · `df3731a5` · `feb38cc9` · [mirror source](../../../admin-api/src/app/routers/aicm_admin.py) · [contract tests](../../../admin-api/tests/unit/test_aicm_admin_mirror_contract.py)

## AICM 예산·보호 대상·필드 소유권

- **기존** — 사람 관리자와 팀 리더가 관리하는 예산, 사용자 정책과 동기화가 있었습니다.
- **문제점** — 외부 통합에서 사람 관리자 또는 시스템·서비스 계정을 바꾸거나, 소속 없는 사용자에 앱 한도를 저장하거나, 사람과 통합이 같은 필드를 덮어쓸 수 있었습니다.
- **해결** — 보호 대상에 대한 통합 쓰기를 막고, 앱 그룹 예산은 현재 팀 소속이 없는 사용자에게 `403 user_not_in_team`을 반환합니다. 팀 허용 모델 읽기와 팀 예산 설정이 있으며, spend 일괄 쓰기는 USER와 TEAM을 지원합니다. 통합 필드 소유권을 기록하며 잠금 옵션 사용 시 사람의 변경은 충돌할 수 있습니다. 해제에는 감사 기록을 남깁니다.

변경 근거 `79835797` · `c9a63ffa` · `6a13f260` · [budget mutations](../../../admin-api/src/app/services/budget_service.py) · [field ownership](../../../admin-api/src/app/routers/managed_fields.py)

## 감사·본문 조회와 식별자

- **기존** — 기준의 관리 데이터와 메타데이터로 변경 행위와 모델 요청을 조사했습니다.
- **문제점** — 변경·요청·세션·키 사용의 식별자가 다르면 운영자가 한 사건을 연결하기 어렵습니다. 원문 로그에는 본문이 포함될 수 있어 일반 통합 토큰과 분리해야 했습니다.
- **해결** — 감사 조회, 대조 및 선택 본문 로그 조회를 제공합니다. 요청 ID는 프록시·관리 경계에서 추적에 쓰이고 session ID와 키 prefix가 요청·대화·키 사용을 이어 줍니다. 제한된 관리 표면에는 사람 권한과 감사 기록을 적용합니다.

변경 근거 `5f87df45` · `4da8906f` · `ad189d43` · [audit API](../../../admin-api/src/app/routers/audit_reconcile.py) · [body logs API](../../../admin-api/src/app/routers/body_logs.py)

## DB 마이그레이션과 호환성

- **기존** — 기준에는 `db/versions`의 Python 파일 28개와 기본 사용자·팀·키·예산·사용 스키마가 있었습니다.
- **문제점** — 정책 계층, 가격 버전, 장기 키, 요청 수명주기와 대사를 영속화해야 했습니다. 신규 설치의 초기 스키마와 기존 설치의 Alembic 적용 결과가 달라질 위험도 있었습니다.
- **해결** — 종료점은 Python 파일 73개로 45개가 순증했고 현재 체인의 head는 `0071`입니다. `0024–0057`에 인덱스·모델 가격·앱 권한·서비스 계정·요청 식별자를 확장했습니다. `0058–0063`은 웹 검색·롤업·비용 정밀성·내구성, `0064–0065`는 초기 통합 스키마, `0069–0071`은 비용 알림·앱 그룹·소유권입니다. 롤백 검토 시 적용 DB revision과 이전 이미지의 읽기·쓰기 호환성을 확인합니다.

변경 근거 [Migration history](../../../db/versions) · [schema tests](../../../db/tests) · [upgrade guide (KO)](../op-guide/runbooks/update.md) · [upgrade guide (EN)](../op-guide/runbooks/update.en.md)
