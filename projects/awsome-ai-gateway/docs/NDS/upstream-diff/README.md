# NDS Gateway 변경 내역

**한국어** · [English](README.en.md) · [NDS 문서 목차](../README.md) · [운영 인수인계](../op-guide/README.md)

고정 upstream 기준과 `nds/dev` 사이에 들어온 변경을 **기존 → 문제점 → 해결** 순서로 정리했습니다. 운영자는 증상과 확인 지점에서 읽기 시작하고, 개발자는 각 변경의 대표 커밋·구현 파일·회귀 테스트를 따라갈 수 있습니다.

## 비교 범위

| 항목 | 기준 |
|---|---|
| 시작 | `e3a3975745716bc7413c125a50a6bac3fcd94c95` · 2026-07-14 00:02 KST · upstream PR #17 머지 |
| 종료 | `5b58a469efbc9a00acd3972f14d2ba567b3c1a9e` · 2026-11-30 09:25 KST · 작업 시 확인한 로컬 `nds/dev`와 로컬 원격 추적 ref `origin/nds/dev` |
| 범위 | 시작점 이후 전체 도달 이력. NDS 고유 변경과 이후 합쳐진 upstream·팀 브랜치를 포함 |
| 적용 상태 | 소스 비교의 종료 커밋입니다. 배포 태그·활성 기능·ADFS 실제 로그인 등 환경 상태는 인수인계 절차로 검증 |

구성요소마다 기준에 이미 있던 기능을 밝혔습니다. 이후 여러 차례 수정된 기능은 최종 동작을 설명하고, 문제점에는 해당 변경의 직전 구현에서 드러난 경우도 포함합니다. 커밋 본문이나 로컬 테스트의 측정값은 해당 검증 범위로 표시합니다.

## 상세 변경

| 문서 | 운영자가 찾는 내용 | 개발자가 확인하는 경계 |
|---|---|---|
| [인증·VK 발급 폭주 가드](identity.md) | 재로그인·429·키 교체, 첫 로그인과 팀 배정, ADFS와 비상 계정 | 5초 중복 제거와 유효 만료, 교환 제한, Redis 매핑 복구, Cognito 그룹과 AICM 활성화 |
| [Gateway Proxy·Redis·예산 집행](gateway-proxy.md) | 지연·롤아웃·429/503, 실제 모델과 계정, 예산·검색 한도 | 로컬 캐시, Redis pipeline/EVALSHA, 공용 breaker, SQL warmup, 예약·환불·정책 세대 |
| [비용 원장·집계·알림](workers-aux.md) | 화면과 원장 차이, 검색 비용, 추정 사용량, 비용 경보 | 가격 티어, 시작·종료 이벤트, 재처리·sweeper·bulk INSERT, 하이브리드 롤업과 대사 |
| [관리 API·AICM·데이터 계약](admin-api.md) | 정책 상속, 모델·단가 승인, 서비스 토큰 발급, 감사, 이전 버전 롤백 | 26개 미러 계약, 보호 대상·필드 소유권, 커밋 후 캐시, 스키마 |
| [관리자 콘솔](admin-ui.md) | Dashboard, Users/Teams, 모델·앱·예산, 키·Agents, Monitoring, Analytics, BI, Audit, Integration | 화면이 표시하는 유효 정책·시간대·비용과 API 원본 |
| [배포·AWS 인프라](deployment.md) | 설치·편입·업데이트, DNS/TLS, Aurora·Redis 용량, 수신 알림 | `gateway.yaml`과 타깃별 산출물, state 소유권, 실제 VPC CIDR smoke, 오프라인 검증 |
| [클라이언트·직원 배포](clients.md) | Claude Code·Cowork·Codex, 사용자 설정·배포·복구 | API key helper, 자격 파일·캐시, 패키징과 정책 공급 |

### 증상에서 시작하기

| 운영 증상 | 먼저 확인할 것 | 구현 근거 |
|---|---|---|
| 출근 직후 로그인 또는 추론 401/429 급증 | IdP 로그인과 VK 교환·재사용·교체를 분리하고, 출발지의 교환 제한과 프록시 인증 결과를 비교 | [인증·VK](identity.md) |
| 롤아웃 직후 지연 또는 503 | startup·readiness 시각, 카탈로그 조회, Redis breaker·DB pool·executor 포화와 공급자 오류 확인 | [Proxy](gateway-proxy.md) · [배포](deployment.md) |
| 정책 저장 직후 호출 429/503 | 적용된 팀·앱 cap, 현재 정책 세대 확인, 설정 불확실로 환불된 경로와 실제 초과 구분 | [Proxy 예산](gateway-proxy.md) · [관리 API](admin-api.md) |
| 예산·Dashboard·Analytics 금액 불일치 | 같은 보고 기간·앱·사용자, 모델/검색 비용, 추정 행, 원본 대비 롤업 커버리지와 마지막 대사 확인 | [비용 원장](workers-aux.md) · [콘솔](admin-ui.md) |
| ADFS 로그인 후 팀·역할 없음 또는 AICM 접근 거부 | assertion → Cognito → JWT 그룹 → 사용자 등록, 별도로 환경 활성 게이트와 토큰 범위 확인 | [인증](identity.md) · [AICM 계약](../aicm/README.md) |

## 비교 통계

| 범위 | 커밋 | 파일 | 추가 줄 | 삭제 줄 |
|---|---:|---:|---:|---:|
| 전체 저장소 | 1,661 | 2,151 | 402,991 | 16,855 |
| `projects/awsome-ai-gateway` | 1,575 | 1,865 | 338,925 | 16,855 |

전체 1,661개에는 병합 97개가 포함됩니다. 프로젝트 커밋 수는 경로 제한 이력이며 Git의 병합 단순화가 적용됩니다. 파일과 줄 수는 `-M`으로 이름 이동을 인식한 양 끝 트리의 순변경입니다. 바이너리는 파일에만 포함됩니다. 직전 보고서 기준 `98e825a0` 이후 추가 도달 이력은 23개입니다.

| 게이트웨이 프로젝트 내 경로 | 파일 | 추가 줄 | 삭제 줄 |
|---|---:|---:|---:|
| `docs/` | 360 | 71,156 | 1,202 |
| `admin-ui/` | 324 | 49,693 | 7,478 |
| `gateway-proxy/` | 253 | 61,981 | 2,878 |
| `admin-api/` | 238 | 61,606 | 2,574 |
| `installer/` · `cowork-installer/` | 156 | 31,676 | 0 |
| `deployment/` | 153 | 16,815 | 1,325 |
| 비용·알림 워커 | 120 | 19,950 | 511 |
| `db/` | 75 | 8,266 | 162 |
| `tasks/` | 73 | 7,630 | 0 |
| `gateway-cli/` · `gateway-clients/` · `policy-helper/` | 53 | 4,246 | 395 |
| `admin-chat-agent/` · `litellm-pricing-lambda/` · `loadtest/` · `mock/` | 39 | 2,911 | 182 |
| 프로젝트 루트 파일 · `guides/` · `config/` · `scripts/` | 21 | 2,995 | 148 |

## 전체 이력 재현

상세 문서는 중간 시도와 수정이 같은 기능에 속하면 한 항목으로 설명합니다. 모든 개별 커밋과 경로는 저장소 루트에서 다음 명령으로 확인할 수 있습니다.

```bash
git merge-base --is-ancestor e3a39757 5b58a469
git log --topo-order --oneline e3a39757..5b58a469
git log --first-parent --oneline e3a39757..5b58a469
git rev-list --count e3a39757..5b58a469
git rev-list --count e3a39757..5b58a469 -- projects/awsome-ai-gateway
git diff --shortstat -M e3a39757 5b58a469
git diff --numstat -M e3a39757 5b58a469 -- projects/awsome-ai-gateway
```

[Upstream 동기화 절차](upstream-sync.md) · [AWS 인프라 운영](../op-guide/aws-infrastructure-operations.md) · [운영 인수인계](../op-guide/README.md)
