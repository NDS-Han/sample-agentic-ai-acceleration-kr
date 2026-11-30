# Gateway Proxy 요청 처리·Redis·예산 집행

**한국어** · [English](gateway-proxy.en.md) · [비교 목차](README.md)

운영자는 429·503을 발생시킨 판단 지점을 찾을 수 있고, 개발자는 해당 미들웨어·Lua·회귀 테스트를 따라갈 수 있습니다. [비용 원장과 복구](workers-aux.md)에서 요청 이후의 비용 흐름을 설명합니다.

## 인증 DB 격리와 로컬 VK 캐시

- **기존** — 프록시는 Redis의 VK 매핑을 읽고, 캐시 미스나 장애 시 저장소를 조회했습니다.
- **문제점** — 짧은 Redis 장애나 대규모 동시 시작에 요청이 주 DB 풀로 몰리면 인증 지연이 전파됩니다. 인프라 장애를 401로 응답하면 클라이언트가 재로그인·재발급을 시도해 부하를 키웁니다.
- **해결** — 인증·정책의 제한된 DB 조회는 별도 핫패스 풀과 데드라인을 사용합니다. 프로세스 로컬 VK 캐시에는 TTL과 무효화 채널을 적용하고, 지원되는 열화 경로에서만 제한된 이전 값을 사용합니다. 실제 자격 증명 거절과 인증 백엔드 불가 503을 구분합니다. 운영자는 Redis 오류와 인증 fallback·DB 포화를 같은 시간대에 확인합니다.

변경 근거 `103962ab` · `b73d917a` · [auth service](../../../gateway-proxy/src/app/services/auth_service.py) · [isolation tests](../../../gateway-proxy/tests/unit/test_hot_path_isolation.py)

## Redis 왕복과 공용 서킷 브레이커

- **기존** — 인증·모델·분당 호출 제한·예산·다운그레이드·비용 이벤트가 각각 Redis를 호출했습니다.
- **문제점** — 순차 왕복이 한 요청에 누적됐고, Redis 접속이 지연되면 각 계층에서 타임아웃을 반복했습니다. 반대로 업무 오류를 연결 장애로 취급하면 무관한 요청까지 열화 모드로 들어갈 수 있습니다.
- **해결** — 레이트리밋 설정 조회를 파이프라인과 로컬 캐시로 묶고 Lua는 스크립트 등록을 통해 EVALSHA로 재사용합니다. 공용 Redis 브레이커가 인프라 장애에서 열리면 호출자가 자기 열화 경로로 즉시 분기합니다. 기존 RL 전용 breaker 설정은 no-op이며 fallback RPM은 사용자·팀·전역별로 조정할 수 있습니다. 당시 구현 커밋은 대표 경로의 순차 왕복을 약 35회에서 27회로 기록했습니다. 운영 환경의 절대값은 트래픽·캐시 상태별로 검증합니다.

변경 근거 `623547cc` · `045e84fd` · `bd914f76` · [hot-path guard](../../../gateway-proxy/src/app/services/hot_path.py) · [Redis tests](../../../gateway-proxy/tests/unit/test_p1_hotpath_redis.py)

## 모델 카탈로그 캐시와 새 인스턴스 예열

- **기존** — 모델과 단가를 요청 시 해결하고 DB·Redis 풀은 연결 수요가 생기면 채웠습니다.
- **문제점** — 롤아웃 직후 첫 사용자들이 연결 생성과 카탈로그 로딩 비용을 함께 냈습니다. 활성 모델마다 최신 단가를 별도 조회해 준비 비용이 모델 수에 따라 증가했습니다.
- **해결** — 관리 API가 카탈로그 변경을 통지하고 프록시는 프로세스 캐시를 갱신합니다. 초기화에서 DB·Redis 연결, 모델·예산 캐시와 제한된 최근 VK를 예열합니다. 활성 모델의 현재 유효 단가는 PostgreSQL LATERAL 조회 한 번에 고릅니다. 기존 유효기간 기준을 유지합니다. 로컬 검증에서는 활성 별칭 128개의 카탈로그 조회가 129회에서 1회로 감소했습니다.

변경 근거 `96e0177a` · `c12bb0eb` · `55429d2b` · [warmup](../../../gateway-proxy/src/app/services/startup_warmup.py) · [model cache](../../../gateway-proxy/src/app/services/model_cache.py)

## 정책과 멀티 계정 모델 라우팅

- **기존** — 기준에도 모델 별칭, 클라이언트 종류, Bedrock 및 OpenAI 호환 경로가 있었습니다.
- **문제점** — 하나의 클라이언트 프로필만으로는 모델별 리전·구독 계정을 분리하기 어려웠고, 사용자가 선택한 별칭과 실제 provider ID를 혼용하면 권한과 장애 원인 추적이 어려웠습니다.
- **해결** — 앱 기본 모델과 조직·팀·사용자 허용 규칙을 해석한 뒤 별칭과 실제 provider ID를 분리합니다. 계정은 모델별 역할 ARN, 앱·클라이언트별 역할 ARN, 워크로드 IAM 순으로 선택합니다. 일반 추론·호환 passthrough의 계정과 리전을 맞췄습니다. 권한 오류는 모델 허용 여부와 실제 계정의 구독·IAM을 함께 확인합니다.

변경 근거 `53b0964e` · `17cb9f80` · `8d645e41` · [routing](../../../gateway-proxy/src/app/services/router_service.py) · [routing profiles](../../../gateway-proxy/src/app/services/routing_profile_loader.py)

## 예산 예약, 앱 그룹과 자동 다운그레이드

- **기존** — 사용자·팀의 한도와 사용량을 확인하는 예산 제어가 있었습니다.
- **문제점** — 동시에 들어온 요청이 같은 남은 금액을 보면 초과할 수 있습니다. Claude Code와 Cowork 정책을 따로 운영할 때 개인 앱 한도와 통합 설정의 우선순위도 필요했습니다.
- **해결** — 비용을 처리 전에 예약하고 실제 계량으로 정산하며, 일부 범위만 예약된 상태에서 거부되면 잡힌 범위를 환불합니다. Claude Code와 Cowork는 각각 같은 이름의 그룹 상한과 사용자 앱 한도 중 작은 값을 적용합니다. 0은 차단이며 그룹 제한을 삭제하면 개인 앱 규칙이 계속 적용됩니다. 다운그레이드는 켜진 팀 정책의 임계값과 후보 모델 권한·단가를 확인하고 선택합니다.

변경 근거 `682a40a9` · `8ad2016f` · `31ad882e` · [budget service](../../../gateway-proxy/src/app/services/budget_service.py) · [downgrade loader](../../../gateway-proxy/src/app/services/downgrade_loader.py)

## Redis Cluster 무효화와 정책 세대

- **기존** — 관리 API가 DB 변경 후 캐시를 지웠고, 프록시가 캐시 미스에서 설정을 다시 읽었습니다.
- **문제점** — 느린 reader가 삭제 뒤 이전 정책이나 부재 마커를 다시 게시할 수 있었습니다. 재시도 직전 두 번째 변경으로 부재 증거가 사라지면 앱 한도가 반영되지 않은 예약이 통과할 수 있었습니다.
- **해결** — 관리 쓰기가 성공하면 정책 소유자 세대를 올리고 캐시를 무효화합니다. 같은 해시 슬롯의 Lua가 세대를 검사하고 경합 시 DB 재확인과 제한된 재시도를 합니다. 같은 세대에서 확인한 팀 설정 부재는 `team_budget_unset` 429를 유지합니다. 재시도 뒤에도 증거가 없으면 잡힌 예약을 한 번 환불하고 503을 반환합니다. 인수 시 세대 인식 읽기 경로를 먼저 배포하고 쓰기 경로를 이어서 배포합니다.

변경 근거 `60c50d53` · `927174f1` · `a9ba24dc` · [generation regression tests](../../../gateway-proxy/tests/regression/test_budget_generation_coherence.py)

## 백엔드 장애와 한도 초과의 구분

- **기존** — Redis 제한기와 예산 캐시가 정상일 때 각 요청의 한도를 평가했습니다.
- **문제점** — Redis 장애가 곧 업무 한도 초과처럼 보이거나, 오래된 값으로 보호 대상 예산을 무제한 승인하는 문제가 있었습니다.
- **해결** — 데드라인과 마지막 것으로 확인된 정책의 사용 범위를 제한하고, 예산 백엔드 판단을 확보할 수 없으면 503을 반환합니다. 실제 cap 도달·팀 정책 부재와 RPM 초과는 해당 429 계약으로 응답합니다. 운영자는 `error.type`과 요청 ID로 제한 범위, 예산 backend 장애, 공급자 오류를 구분합니다.

변경 근거 `103962ab` · `f17d6667` · [budget degraded behavior](../../../gateway-proxy/src/app/services/budget_degraded.py) · [rate-limit enforcement](../../../gateway-proxy/src/app/services/rate_limit_enforcement.py)

## 웹 검색 도구와 쿼터

- **기존** — 기준에는 검색 관련 필드와 요청 데이터가 있었습니다.
- **문제점** — 검색을 실행할지 결정하는 정책, 모델의 도구 메시지, 검색 호출 수, 청구액이 서로 독립적이면 결과와 비용을 예측하기 어려웠습니다.
- **해결** — AgentCore 검색의 도구 호출과 결과를 모델 루프에 연결하고 클라이언트 도구가 섞인 경우도 처리합니다. 조직·팀 공유 사용량, 사용자 정책·예외, 요청당 상한을 평가하며 검색 한도에 닿으면 웹 검색을 제한하는 soft block을 적용합니다. 모델 토큰과 검색 호출을 별도 계량합니다. 실제 검색 배포 여부와 count quota, 비용 cap을 각각 확인합니다.

변경 근거 `13912dbe` · `779eee20` · `d8bddad4` · [search loop](../../../gateway-proxy/src/app/services/web_search_loop.py) · [quota service](../../../gateway-proxy/src/app/services/web_search_quota.py)

## 공급자 스트림, 요청 격리와 본문 로그

- **기존** — 기준의 스트리밍·호환 경로와 사용 로그가 모델 호출을 처리했습니다.
- **문제점** — 포화된 executor가 probe와 빠른 요청을 가로막고, 중간 스트림 오류는 하나의 상태 코드로 설명하기 어려웠습니다. 메타데이터만으로 도구 호출과 세션 오류를 추적하는 데도 한계가 있었습니다.
- **해결** — Bedrock executor의 inflight를 측정하고 EKS의 선택적 HPA 신호로 연결합니다. 스트림 사용량과 중단 상태를 수집하고 이미 공급자가 처리했을 수 있는 요청의 재시도를 제한합니다. 선택 본문 로깅은 Firehose/S3에 수집하며 요청·세션 ID를 운영 조회와 연결합니다. 본문 접근은 관리자·플래그·감사 조건을 적용합니다.

변경 근거 `11934592` · `fc96366c` · `b531f47e` · `19813278` · [streaming](../../../gateway-proxy/src/app/services/streaming.py) · [observability guide](../op-guide/monitoring/observability.md)

## 공급자 장애 폴백과 예산 다운그레이드 구분

- **기존** — 모델 선택 이후 공급자 호출을 실행했고, 별도의 예산 경로에서 사용량과 정책을 검사했습니다.
- **문제점** — 공급자 throttling과 게이트웨이가 사전 거절한 429를 같은 실패로 해석하거나, 스트림이 이미 시작된 요청을 재전송하면 정책 우회나 중복 비용으로 이어질 수 있습니다.
- **해결** — Anthropic 호환 `/v1/messages`의 가용성 폴백은 같은 공급자에 속하는 승인 후보를 사용하고 후보별 scope·레이트리밋을 검사합니다. 공급자의 429와 일부 가용성 오류를 후보 변경 신호로 사용하며, 게이트웨이의 사전 거절과 이미 시작한 스트림 오류는 폴백 대상에서 빼고 실패 상태를 유지합니다. 운영자는 팀 예산에 의한 다운그레이드와 공급자 장애에 의한 후보 변경을 로그에서 구분합니다.

변경 근거 `11934592` · `b38ea96d` · `61944939` · [fallback implementation](../../../gateway-proxy/src/app/services/fallback_loop.py)
