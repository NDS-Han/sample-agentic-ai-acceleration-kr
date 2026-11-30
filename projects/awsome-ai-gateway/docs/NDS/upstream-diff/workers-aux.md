# 비용 원장·집계·알림과 부속 서비스

**한국어** · [English](workers-aux.en.md) · [비교 목차](README.md)

한 요청의 비용은 공급자 사용량, 가격표, 프록시 정산, 워커 저장, 관리자 집계를 거칩니다. 아래 변경은 각 구간의 책임과 장애 시 확인할 데이터를 함께 기록합니다.

## 청구 대상과 취소·스트림 중단

- **기존** — 기준의 사용 이벤트·비용 워커가 공급자 응답을 기록하고 여러 화면이 개별 기준으로 사용량을 계산했습니다.
- **문제점** — 성공 건만 합산하는 화면은 공급자가 이미 처리한 취소·타임아웃·중간 오류 비용을 제외해 예산 사용액과 어긋났습니다.
- **해결** — 상태와 관계없이 토큰·금액·검색 사용량이 있는 행을 청구 대상에 넣고, 공급자 처리 전 거절 등 0 사용량 실패는 비용에서 빠지게 합니다. 스트림 종료·취소 경로에서 확보한 사용량을 기록하며 필요한 추정은 표시합니다. 모니터링의 오류율은 0 사용량 실패도 셉니다.

변경 근거 `654d5519` · [billable filters](../../../admin-api/src/app/core/usage_filters.py) · [cost exactness tests](../../../gateway-proxy/tests/unit/test_wave3_cost_exactness.py)

## 가격 시점, 장문 티어와 웹 검색 비용

- **기존** — 기준은 모델 토큰 단가와 검색 관련 사용 데이터를 갖고 있었습니다.
- **문제점** — 같은 모델도 입력 규모·캐시 토큰·가격 적용 시간에 따라 비용이 달라집니다. 검색 단가 변경을 과거 요청에 소급 적용하거나 검색을 예산에서 빠뜨리면 비용 비교가 달라집니다.
- **해결** — 장문 context tier와 입력·출력·캐시 요율을 적용하고 요청에 선택된 티어를 감사 가능하게 기록합니다. 웹 검색은 건수와 기록 시점 단가를 사용해 `usage_logs.web_search_cost_usd`에 분리 저장합니다. 청구 총액과 예산 정산에는 모델과 검색을 합산합니다. 과거 검색 비용·예산 차이는 별도 이력 보정 절차를 따릅니다.

변경 근거 `2e21d7d0` · `4b23530a` · `2ee9ad74` · `654d5519` · `8e320ea7` · [search history backfill](../../../cost-recorder-worker/src/worker/backfill_ws_history.py)

## 요청 수명주기와 스트림 전달 내구성

- **기존** — 프록시가 종료 이벤트를 Redis Stream에 보내고 워커가 소비했습니다.
- **문제점** — 요청 중 파드 종료, XADD 장애 또는 처리 도중 워커 재시작이 일어나면 종료 이벤트가 빠지거나 다시 전달될 수 있었습니다. 이때 정산 누락과 중복 가산이 발생할 수 있습니다.
- **해결** — admission 시작과 최종·비청구 종료를 연결합니다. Redis 쓰기 실패 시 DB pending event 저장 경로가 있으며 종료는 진행 중 작업을 먼저 드레인한 뒤 spool을 처리합니다. 워커는 요청 ID와 이벤트 상태를 기준으로 재처리를 견디고, 버퍼·consumer pending·dead letter를 확인할 수 있습니다.

변경 근거 `24e7390d` · `31ad882e` · [cost ledger](../../../gateway-proxy/src/app/services/cost_ledger.py) · [worker flusher](../../../cost-recorder-worker/src/worker/batch_flusher.py) · [lifecycle tests](../../../cost-recorder-worker/tests/regression/test_wave3b_lifecycle_realpg.py)

## 종료 이벤트가 없는 요청의 복구

- **기존** — 정상 경로에서는 요청이 끝날 때 실제 사용량과 비용을 받았습니다.
- **문제점** — 공급자 처리 중 프로세스가 사라지면 최종 사용량이 전달되지 않아 예약과 청구 이력이 열린 상태로 남을 수 있었습니다.
- **해결** — sweeper가 시작 이벤트의 경과 시간과 프록시 heartbeat, 스트림 지연을 확인합니다. 복구 기준을 넘은 요청은 admission 입력량·비용을 근거로 추정 행을 남기고 출력은 0으로 표시합니다. 뒤늦게 온 확정 이벤트와 기존 추정 행의 관계를 워커가 처리합니다. 운영자는 추정 건수와 sweep 실패, 스트림 지연을 함께 확인합니다.

변경 근거 `24e7390d` · [request sweeper](../../../cost-recorder-worker/src/worker/sweeper.py) · [unit coverage](../../../cost-recorder-worker/tests/unit/test_wave3b_lifecycle.py)

## 집계 기반 읽기와 워커 배치 쓰기

- **기존** — 관리 화면은 사용 로그를 넓게 집계했으며, 워커는 사용 행의 삽입 작업을 반복했습니다.
- **문제점** — 사용 행이 늘면 장기간 Analytics와 CSV가 DB를 오래 점유했습니다. 일 집계가 아직 없거나 수정 중인 구간에는 합계가 늦거나 누락될 수 있었습니다.
- **해결** — v2 일·월·시간 집계, 커버리지 레지스트리, dirty 표시를 둡니다. 집계된 구간은 롤업으로, 미완료·미집계 구간은 원본으로 읽는 하이브리드와 별도 분석 풀을 사용합니다. 워커는 사용 로그 bulk INSERT로 DB 왕복을 줄입니다. 집계 지연 시 원본 기준과 보정 대상 기간을 먼저 확인합니다.

변경 근거 `4862d279` · `12637277` · `b80dcf06` · [usage reads](../../../admin-api/src/app/services/usage_reads.py) · [PostgreSQL tests](../../../admin-api/tests/regression/test_usage_rollup_realpg.py)

## 내부 비용 대사와 원장 보정

- **기존** — 사용 로그, 집계, DB 예산 원장과 Redis 잔액은 서로 다른 시스템에서 유지됐습니다.
- **문제점** — 시차와 정밀도 차이가 실제 유실과 함께 경보를 만들 수 있었습니다. 당일을 완결된 일 집계처럼 비교하면 정상 지연까지 불일치로 표시됐습니다.
- **해결** — 완료된 시간 구간은 시간 롤업으로 비교하며 진행 중 시간은 제외하고 집계 지연에 유예를 둡니다. DB와 Redis 비교는 설정된 허용 오차를 사용합니다. 원장 보정 CLI는 기본 dry-run이며 대상 기간·감사·중복 적용을 통제합니다. 내부 대사 결과와 마지막 성공 시각을 지표로 노출합니다. AWS CUR·CloudWatch를 이용한 공급자 청구서 대사는 별도 R7 설계입니다.

변경 근거 `3f04ccea` · `8e320ea7` · [reconciliation](../../../cost-recorder-worker/src/worker/reconciliation.py) · [R7 design (KO)](../reference/cost-reconciliation-r7.md) · [English R7](../reference/cost-reconciliation-r7.en.md)

## 알림·관측과 비용 경보

- **기존** — 기존 알림 워커와 배포별 관측 기능이 예산·키 이벤트, 인프라 상태를 일부 전달했습니다.
- **문제점** — 비용 대사 실패와 워커 중단이 눈에 띄지 않았고, 경보 경로와 수신 채널이 환경마다 달라 장애 알림을 놓치거나 중복 수신할 수 있었습니다.
- **해결** — CloudWatch/SNS, EKS Prometheus/Alertmanager, 비즈니스 비용 알림을 각각 배선합니다. 비용 Slack 경로는 별도 opt-in 및 중복 방지·전송 제한을 사용하고 EKS Secret, ECS 앱 secret, Compose 환경 변수에서 수신 정보를 읽습니다. 워커 lag, pending, 롤업·대사 마지막 성공과 채널 수신을 함께 점검합니다.

변경 근거 `66468616` · `c5d844bd` · `1b79888b` · `0d2ecad7` · [notification worker](../../../notification-worker) · [observability (KO)](../op-guide/monitoring/observability.md) · [observability (EN)](../op-guide/monitoring/observability.en.md)

## BI Insight, 단가 공급원과 부하 검증

- **기존** — 기준에는 분석 chat agent와 기존 가격 관리가 있었습니다.
- **문제점** — AgentCore Runtime과 읽기 DB가 수동으로 연결되면 환경마다 소유권이 달라졌습니다. 외부 모델 가격의 검증과 실서비스에서 하기 어려운 동시 로그인·SSE 실험에도 별도 도구가 필요했습니다.
- **해결** — BI Insight의 Runtime과 DB reader를 배포·정리 흐름에 연결합니다. 승인된 외부 단가 소스로 LiteLLM Lambda를 선택할 수 있고 AWS Price List나 수동 단가를 사용할 수 있습니다. mock과 loadtest로 동시 로그인, Redis·DB 포화, SSE·executor HPA를 실공급자 부하와 별도로 점검합니다.

변경 근거 `3e036db6` · `c7f373e7` · `ed92fa90` · [price Lambda](../../../litellm-pricing-lambda) · [load test (KO)](../op-guide/loadtest.md) · [load test (EN)](../op-guide/loadtest.en.md)

## 알림 유실·재처리와 스케줄러 작업

- **기존** — 기준 워커는 Redis 이벤트를 소비해 알림을 전달하고 스케줄러는 기간 작업을 실행했습니다.
- **문제점** — 일시적인 수신 채널 오류, 계속 실패하는 메시지, 워커 재시작으로 전달이 누락되거나 한 이벤트가 여러 번 처리될 수 있었습니다. 집계 작업에서 보고 시간대 경계도 맞춰야 했습니다.
- **해결** — 재시도 가능한 408·429와 영구 실패를 구분하고, 전송 재처리와 중복 방지를 보강했습니다. 계속 실패하는 입력은 다른 알림 처리를 방해하지 않도록 격리합니다. 스케줄러는 작업 잠금과 보고 시간대, 이전 기간 재계산 창을 확인합니다. 운영자는 stream pending과 전송 이력, 실제 수신을 같이 점검합니다.

변경 근거 `89e4559e` · `471f7273` · `5fcb1948` · [notification implementation](../../../notification-worker/src/worker) · [scheduler implementation](../../../admin-api/src/app/scheduler)
