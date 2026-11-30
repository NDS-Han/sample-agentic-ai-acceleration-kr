# 인증·인가와 VK 발급 폭주 가드

**한국어** · [English](identity.en.md) · [비교 목차](README.md)

웹 등록, 직원 키 발급, 에이전트 장기키 및 관리 토큰의 수명과 권한이 다릅니다. 운영자는 접점별 오류와 배포 조건을, 개발자는 발급·폐기·그룹 매핑의 회귀 경계를 확인합니다.

## VK 발급 폭주 가드

- **기존** — 기준의 OIDC 교환은 요청마다 새 키를 만들고, 기존 키 교체와 INSERT를 한 DB 작업으로 묶었습니다. baseline에도 부팅 부하를 줄인 DB 왕복 최적화는 있었습니다.
- **문제점** — 같은 사용자의 CLI helper가 몇 초 안에 재시도하면 연속 발급과 폐기가 일어났습니다. 새 키가 다시 교체되어 첫 호출이 401이 되거나, SSO·정책 만료보다 오래된 키를 단순 재사용하는 문제가 생길 수 있었습니다.
- **해결** — 사람용 키는 5초 이내 같은 사용자·발급 종류의 ACTIVE 키를, 이번 요청의 유효 만료를 넘지 않을 때만 재사용합니다. Redis 매핑이 빠졌으면 키 상태를 잠금 아래 재검사한 뒤 복구 가능한 경우 되살립니다. 명시적인 Agents 장기키 회전은 중복 제거 대상에서 제외합니다. 발급 폭주 시 동일 사용자 재시도, 실제 신규 발급, 교체 후 인증 실패를 나눠 확인합니다.

변경 근거 `3f46295c` · `7367a4db` · [key service](../../../admin-api/src/app/services/key_service.py) · [VK tests](../../../admin-api/tests/unit/test_key_service.py)

## 교환 진입 제한, 동시 로그인과 readiness

- **기존** — 교환 라우트는 JWT 검증, DB 사용자·팀 매핑, 키 발급을 수행했습니다. 부하를 줄이기 위한 사전 조회 축소와 프로세스 readiness 일부는 이미 기준에 있었습니다.
- **문제점** — 짧은 시간에 같은 출발지에서 교환이 반복되면 고비용 작업이 누적됩니다. 의존성 probe와 로그인 트래픽이 같은 제한된 자원을 경쟁하면 DB·Redis 지연이 readiness 실패와 재시도로 전파됩니다.
- **해결** — 교환·웹 등록 진입에는 IP 기준 고정창 제한이 적용됩니다. 현재 코드 상한은 분당 10회이며, 카운터를 읽을 수 없을 때는 제한 판단을 건너뜁니다. 공유 egress 뒤에서는 429와 트래픽 분포를 함께 확인합니다. admin-api의 프로세스 probe를 확인하고, 프록시는 startup·readiness 상태와 의존성 진단을 구분합니다.

변경 근거 `b44e5daa` · `b73d917a` · [OIDC router](../../../admin-api/src/app/routers/auth_oidc.py) · [exchange limit tests](../../../admin-api/tests/unit/test_exchange_rate_limit.py) · [admin readiness](../../../admin-api/src/app/routers/internal.py)

## 폐기 일관성, 서비스 계정과 에이전트 VK

- **기존** — 기준은 직원 단기 키를 SSO 세션과 연결하고 키를 교체·폐기했습니다.
- **문제점** — 발급과 계정 전환 또는 폐기가 경합하면 이전 자격이 Redis에 남을 수 있었습니다. 자동화도 사람 세션 갱신에 의존하면 배치가 중단됩니다.
- **해결** — 키 해시와 폐기 내구성을 확보하고 활성 상태를 잠금 아래 검사합니다. 서비스 계정은 사람용 OIDC·STS 발급을 제한하고, 기능 opt-in 환경에서 Agents의 장기 VK만 발급합니다. 키 prefix로 키별 사용량을 식별하며 폐기 알림과 선택 만료 키 정리도 지원합니다. 운영자는 장기 키 기능 플래그, 교체 후 이전 키 상태, 감사·사용 기록을 함께 확인합니다.

변경 근거 `3f46295c` · `e2ba905f` · `a1d528fd` · `ad189d43` · `227bd3ea` · [agent account router](../../../admin-api/src/app/routers/service_accounts.py)

## 웹 사용자 등록, 팀·역할 동기화

- **기존** — 기준에는 Cognito OIDC exchange와 관리 도구가 있었습니다. 웹 로그인과 게이트웨이 DB에서의 신규 사용자 등록은 별도 문제가 될 수 있었습니다.
- **문제점** — IdP 로그인은 성공했는데 로컬 사용자·팀이 없어 프로필 조회가 막혔습니다. 풀 그룹 목록만 순회하면 페더레이션 사용자가 누락되고, 자동 동기화가 수동 팀 배정이나 보호할 관리자를 덮을 수 있었습니다.
- **해결** — 웹 콜백은 `POST /v1/auth/provision`으로 먼저 등록한 뒤 프로필과 역할을 읽습니다. 이 경로는 VK를 발급하지 않습니다. CLI는 `/v1/auth/exchange`를 사용합니다. 전체·개별 Cognito 동기화에서 풀 멤버십과 설정된 그룹 클레임을 처리하고, 팀 배정 출처·필수 그룹·관리자 보호 규칙을 적용합니다. 팀 미배정·정책 미설정은 로그인 성공과 별도로 확인합니다.

변경 근거 `033d0632` · `1ab19b29` · `de9609ee` · [group mapping (KO)](../guides/identity/ad-sync.md) · [group mapping (EN)](../guides/identity/ad-sync.en.md)

## ADFS SAML과 Cognito 그룹 전달

- **기존** — 기준의 로그인은 Cognito OIDC를 사용했고, 그룹 권한도 Cognito 클레임에서 해석했습니다.
- **문제점** — ADFS 연동에는 별도의 RP Identifier·HTTPS ACS와 속성 매핑이 필요합니다. assertion에 그룹이 있어도 Cognito 앱 클라이언트 쓰기 권한과 게이트웨이에서 읽는 클레임이 일치하지 않으면 등록·권한 매핑이 어긋납니다.
- **해결** — `infra.cognito_saml`이 SAML IdP, 메타데이터, 매핑과 provider details를 관리합니다. RP는 `urn:amazon:cognito:sp:<pool-id>`이고 ACS는 HTTPS의 `/saml2/idpresponse`입니다. `custom:groups` 매핑을 쓰는 환경은 앱 클라이언트 쓰기 권한을 확인해야 합니다. 종료점의 Terraform은 `custom:groups`를 읽기 목록에 두고 쓰기 목록에는 추가하지 않았습니다. 실제 assertion부터 게이트웨이 역할까지, 그룹 제거 후 재로그인과 비상 네이티브 관리자까지 확인합니다.

변경 근거 `85f608a9` · `6d382cd4` · [Cognito Terraform](../../../deployment/terraform/modules/cognito/main.tf) · [ADFS runbook (KO)](../guides/identity/adfs-sso.md) · [ADFS runbook (EN)](../guides/identity/adfs-sso.en.md)

## AICM 단계 활성화와 비상 경로

- **기존** — Cognito 단독 로그인과 ADFS SAML 연동을 순서대로 도입할 수 있게 구성했습니다. 초기 미러에는 별도 활성 플래그가 있었습니다.
- **문제점** — 플래그만으로 미러가 열리면 실제 SAML 제공자·JWT 그룹 권한·Cognito 풀 설정이 준비되기 전에 통합 관리 경로가 노출될 수 있었습니다.
- **해결** — Cognito 단독, Cognito를 통한 ADFS, ADFS가 준비된 AICM의 세 단계로 운영합니다. AICM은 명시 활성화, 이름 있는 SAML provider, 검증된 Cognito HTTPS issuer, 일치하는 pool/region, audience 설정, `cognito:groups`를 요구합니다. `dev`/`development`는 차단합니다. 게이트는 로컬 구성 판단이고 실제 ADFS 로그인과 내부 ingress, 비상 계정은 배포 검증 대상입니다.

변경 근거 `cf4b8c1e` · `6e8d2417` · `d447664e` · [AICM activation](../../../admin-api/src/app/core/aicm_activation.py) · [Admin API comparison (KO)](admin-api.md) · [Admin API comparison (EN)](admin-api.en.md)
