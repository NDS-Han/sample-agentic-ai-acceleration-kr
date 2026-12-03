# SSIR Gateway 로그인과 AICM 연동 검토 자료

2026년 12월 2일 KST 운영 확인 기준입니다. AWSome AI Gateway의 Cognito 로컬 로그인, AD FS SAML 온보딩, Claude Code 키 발급, AICM 연동을 검토하기 위한 자료입니다. 구현된 상태, 실측 결과, 전환안을 구분했습니다.

## 검토 목적

현재 운영은 Cognito 비밀번호 인증과 AD FS SAML을 병행합니다. 기존 사용자의 로그인·팀·한도를 유지하면서 관리자 권한과 팀 배정의 신뢰 출처를 보완하고, 이후 AICM이 관리하는 Cognito 풀 그룹으로 전환하는 것이 목표입니다. 권한 판정과 변경은 로그인·관리 API·동기화에서 처리하고, 모델 호출에 추가 Cognito 조회가 생기지 않도록 설계합니다.

## 배경과 지금까지의 결정

| 단계 | 사용자 인증 | 팀·권한 출처 |
| --- | --- | --- |
| 1단계 | Cognito 로컬 계정의 비밀번호 인증 | 운영자가 입력한 `custom:groups`를 Gateway가 사용. 같은 앱 클라이언트의 사용자 쓰기 권한과의 충돌이 후속 리뷰에서 확인됨 |
| 1.5·2단계 운영 | 기존 로컬 계정을 유지하고 AD FS SAML 로그인 추가 | SAML 그룹을 Cognito `custom:groups`에 매핑. Gateway 런타임은 두 계정 유형에 같은 그룹 클레임 설정 사용 |
| 3단계 목표 | 로컬 로그인과 AD FS 연동을 지원하면서 AICM이 사용자 수명주기를 관리 | 운영자와 AICM이 관리하는 업무용 Cognito 풀 그룹을 팀·권한 기준으로 사용. 그룹 이름, 기존 사용자 이관, 비상 관리자 권한은 합의 대상 |

로컬 계정은 Cognito가 비밀번호 인증을 처리합니다. AD FS 사용자는 AD FS에서 인증하고, Cognito가 서명된 SAML 응답을 검증해 같은 풀에 외부 연동 프로필을 두고 토큰을 발급합니다. 집계된 로컬 계정 수는 프로필 수이며 실제 이용자 수를 판단하는 별도의 로그인 지표가 필요합니다. [AWS Cognito의 SAML 연동](https://docs.aws.amazon.com/cognito/latest/developerguide/cognito-user-pools-saml-idp.html)

## 실제 로그인과 호출 경로

| 경로 | 구현된 동작 |
| --- | --- |
| Admin UI | 브라우저가 Cognito Managed Login으로 이동합니다. AD FS를 선택하면 SAML 인증을 거쳐 Authorization Code를 받고, 백엔드 콜백이 state·nonce와 PKCE를 처리합니다. Admin API의 `/v1/auth/provision`이 토큰을 검증하고 Gateway 사용자를 등록·갱신합니다. 웹 프로비저닝은 CLI 키 발급과 분리돼 있습니다. 화면의 역할은 API 조회 결과를 우선하고, 조회 실패 시 토큰에서 해석한 역할을 사용합니다. |
| Gateway CLI 브라우저 로그인 | `gateway-cli login`의 브라우저 흐름에서 Cognito Managed Login과 AD FS SAML을 이용합니다. CLI는 받은 **ID 토큰**으로 `/v1/auth/exchange`에 사용자 등록·갱신과 단기 Virtual Key 발급을 요청합니다. SSIR의 `custom:groups` 판정에는 ID 토큰의 사용자 속성이 필요합니다. |
| Gateway CLI 비밀번호 로그인 | 설치형 CLI의 `--no-browser`는 Cognito 로컬 계정의 비밀번호 인증 경로입니다. AD FS 페더레이션 사용자의 운영 로그인 경로는 브라우저 SSO입니다. |
| Claude Code 모델 호출 | 로그인에서 발급된 Gateway Virtual Key로 Gateway Proxy를 호출합니다. 로그인 성공, 키 발급 성공, 실제 모델 호출 성공은 각각 확인합니다. |
| AICM API | AICM 클라이언트는 별도로 발급받은 스코프형 서비스 토큰으로 내부 `/aicm/v1/admin/*` 미러를 호출합니다. 사람의 SAML 세션과 Claude Code용 Virtual Key도 각각 별도의 인증 흐름에 사용됩니다. |

Admin UI에 접속할 수 있어도 CLI가 접근하는 Admin API와 모델 엔드포인트까지 도달하는지는 별도 확인이 필요합니다. 과거에는 세션 state 오류, Gateway 사용자 등록의 그룹 오류, PC에서 내부 엔드포인트로의 접속 타임아웃이 각각 관측됐습니다. 브라우저 보안 DNS가 타임아웃의 원인이었는지는 검증 대상입니다. [웹 콜백과 프로비저닝](../../../admin-ui/src/app/api/auth/callback/route.ts#L441) · [설치형 CLI 로그인](../../../installer/packaging/entrypoints/gateway-cli-v2/src/cli/login.py) · [Gateway 인증 API](../../../admin-api/src/app/routers/auth_oidc.py)

## 개발한 사항과 운영 반영

| 변경 | 구현과 검증 상태 |
| --- | --- |
| AD FS 이메일·그룹 매핑 | 최초에는 합의한 이메일 속성명과 실제 SAML 응답의 속성명이 달라 Cognito에서 필수 이메일 누락 오류가 났습니다. 실제 응답에 맞춰 매핑을 조정했고, 현재 운영은 AD FS `Mail`을 Cognito `email`, `DM`을 `custom:groups`로 매핑합니다. |
| 팀과 ADMIN 역할 분리 | `7a0334fc`의 팀 그룹 별칭으로 `SSIR_Claude_Admin`과 `SSIR_Claude_Users`가 같은 `Users` 팀에 배정되도록 했습니다. ADMIN 역할은 원래 관리자 그룹 이름을 기준으로 계산합니다. 운영 DB에서 복수 그룹 사용자 2명이 `Users` 팀과 `ADMIN` 역할을 가진 것을 확인했습니다. |
| 그룹 속성 쓰기 권한 | `2963dd6d`에서 SAML 그룹 매핑을 위해 공유 앱 클라이언트의 `WriteAttributes`에 `custom:groups`를 반영했습니다. 현재 이 앱 클라이언트는 Cognito 로컬 비밀번호·SRP도 허용합니다. 이 두 기능을 공유한 결과가 권한 검토의 핵심입니다. |
| 복수 그룹 파싱 | `ceaf4db2`는 Cognito가 다중값을 대괄호와 쉼표로 직렬화한 경우를 공통 그룹 파서에서 처리합니다. 예를 들어 `[SSIR_Claude_Users, SSIR_Claude_Admin]`을 각각의 그룹으로 해석합니다. 이전에는 대괄호가 그룹명에 붙어 일부 사용자의 팀 매칭이 실패했습니다. 이 커밋은 운영 리비전 32에 적용됐습니다. |
| Gateway 이메일 표시 | `d3d9b855`와 마이그레이션 `0072`로 SAML 이메일을 표시·검색·집계용 `saml_email`에 저장할 수 있게 했습니다. 검증된 ID 토큰으로 웹 프로비저닝 또는 키 교환할 때 저장합니다. 후속 운영 DB 조회에서 표시명이 실제 이메일과 일치한 SAML 사용자는 7명이고, 전용 `saml_email`이 채워진 사용자는 0명입니다. 단건 Cognito 동기화로 해당 필드가 채워졌다는 인수인계 내용은 운영 DB와 현재 코드에서 확인되지 않았습니다. |
| Cognito 이메일 자동 검증 | `8e087825`로 Cognito Inbound Federation Lambda를 구현하고, `2c57ab14`에서 NDS 운영 점검을 보강했습니다. Lambda는 선택된 SAML 제공자의 `Mail`에 검증용 속성을 추가하며 기존 그룹 속성을 함께 전달합니다. 운영 풀 연결과 배포 함수의 가상 이벤트 응답을 확인했습니다. 실제 AD FS 재인증으로 `email_verified=true`가 저장되는지는 확인 중이며, 운영 조회 시 SAML 7명 모두 `false`입니다. |
| SAML NameID 중복 정리 | 초기에는 도메인 접두사가 있는 NameID와 없는 NameID가 같은 사람의 별도 프로필을 만들었습니다. 운영 Cognito에서 이전 프로필 2개를 정리했고 같은 이메일의 중복은 0건입니다. Gateway DB에는 이전 프로필 후보 2개가 활성 상태로 남아 있고, 연결된 호출·유효 키는 각각 0건입니다. |

AD FS 그룹을 제거했을 때 새 응답에서 속성이 빠지면 Cognito에 기존 매핑 값이 남을 수 있습니다. 계정 또는 그룹 권한 회수를 검증할 때 이 경우와 Cognito의 자동 IdP 그룹을 따로 봐야 합니다. [AWS Cognito 속성 매핑·다중값·기존 값 동작](https://docs.aws.amazon.com/cognito/latest/developerguide/cognito-user-pools-specifying-attribute-mapping.html) · [공통 그룹 파서](../../../admin-api/src/app/core/oidc_identity.py#L91) · [Gateway 이메일 저장](../../../admin-api/src/app/services/oidc_service.py#L201)

## AICM 통합의 현재 범위

AICM은 AI Cost Management 연동입니다. 외부 클라이언트가 사용자 조회·동기화, 허용 모델·앱 정책, 예산, 모델 목록과 서비스 토큰 API를 호출하는 계약을 갖습니다. 장기 목표는 AICM이 사용자와 풀 그룹을 관리하고 Gateway가 이를 로그인과 동기화의 권한 기준으로 쓰는 것입니다. 기존 로컬 사용자 이관과 SAML 사용자 연결 방식을 AICM 개발진과 합의해야 합니다. [AICM OpenAPI](aicm-v1-openapi.json) · [클라이언트 계약](aicm-client-contract.json) · [AICM 운영 가이드](README.md)

| 항목 | 현재 운영 | 정식 전환 조건 |
| --- | --- | --- |
| 브리지 | `cdadedb3`로 임시 브리지 추가. `AICM_API_ENABLED=true`, `AICM_TEST_ATTRIBUTE_GROUPS=true`, `COGNITO_FEDERATED_PROVIDER_NAME=SSIR-SAML` | 풀 그룹 정본으로 전환하고 테스트 브리지 설정을 종료 |
| 활성 조건 | 테스트 브리지가 `cognito:groups` 기준 검사만 완화합니다. provider·issuer·pool·region·audience·환경 검증은 적용됩니다. 운영 로그인은 `custom:groups` 사용 | 검증된 Cognito 설정, 보호된 내부 접근, 실제 SAML 로그인, 운영자 비상 접근 및 기존 CLI 검증 |
| 토큰 | 내부 미러의 경로별 스코프와 CIDR 검사를 사용합니다. 운영에서 확인한 테스트 토큰은 스코프 8개로 활성 상태이고, CIDR 제한은 없습니다. 사용자 쓰기·동기화, 예산 쓰기, 토큰 회전 스코프를 포함합니다. | 계약 테스트용 스코프와 운영 쓰기 스코프를 분리하고, 승인된 출발지와 짧은 유효기간을 정합니다. 전환과 롤백에서 기존 권한의 폐기·재사용 여부를 검증합니다. |
| 실제 쓰기 경로 | 브리지가 켜지면 권한 있는 토큰에 사용자 동기화, 정책 및 예산 변경 등의 라우트가 마운트됩니다. | 테스트 기간과 허용 범위를 발급 스코프 또는 라우트 정책으로 강제합니다. |
| 사용자·팀 연동 | SAML 7명 모두 자동 IdP 그룹에 속하며 업무용 풀 그룹 소속은 0명입니다. `Claude_*` 업무 그룹에 속한 로컬 계정은 41명 중 1명입니다. | 업무 그룹 목록·역할·팀 대응표, 로컬 사용자 이관 담당과 일정, SAML·로컬 계정 충돌 정책을 합의합니다. |

인수인계에는 미러에서 인증 없는 조회 401, 스코프형 토큰을 사용한 모델·사용자 등 조회 200이 보고됐습니다. 독립 확인은 운영 라우트 활성 조건, 배포 이미지, DB에 저장된 토큰 스코프와 CIDR을 읽기 전용으로 대조한 범위입니다. 공개 dev에서의 정책 테스트와 AICM API가 활성화된 환경의 계약 검증은 나눠 진행합니다. 현재 활성화 코드는 `APP_ENV=dev/development`에서 AICM을 차단합니다. [활성화 조건](../../../admin-api/src/app/core/aicm_activation.py#L78) · [미러 라우트와 스코프](../../../admin-api/src/app/routers/aicm_admin.py#L45) · [토큰 CIDR·스코프 검사](../../../admin-api/src/app/core/integration_auth.py#L239)

## 운영에서 확인한 사실

| 항목 | 확인 결과 |
| --- | --- |
| 코드와 이미지 | `nds/dev`의 `ceaf4db2`. 운영 Helm 리비전 **32**, Admin API·Scheduler **`ceaf4db2`**, Admin UI **`6577b7b7`**, Gateway Proxy **`2c144474`** |
| 사용자 | 전체 48명. Cognito 로컬 41명 중 전원이 `custom:groups` 보유. AD FS SAML 7명 중 6명이 그룹 속성 보유 |
| 로컬 관리자 | 운영 Gateway DB의 로컬 ADMIN 2명 중 1명은 `custom:groups`로만 ADMIN이 되고, 1명은 검증된 관리자 이메일이 일치합니다. |
| AWS 이벤트 | 최근 90일 조회에서 사용자 직접 `UpdateUserAttributes` 기록은 0건입니다. 성공한 `AdminUpdateUserAttributes` 40건은 같은 배포 IAM 역할에서 호출됐고, 변경한 속성은 CloudTrail에서 가려져 있습니다. |
| 구현 회귀 테스트 | 현재 코드 기준 파서·웹 프로비저닝·Cognito 단건 동기화 테스트 82개와 서브테스트 2개를 통과했습니다. 모의 객체 경고 1건이 있었습니다. |
| 실사용 검증 범위 | SAML 사용자의 과거 Claude Code 모델 호출 성공 기록이 있습니다. 리비전 32 이후 새 SAML 로그인에서 프로필·ID 토큰의 검증 값, 새 CLI 키 발급, 실제 모델 호출을 이어서 확인해야 합니다. |

## 보안과 설계 검토 요청

1. **로컬 사용자 권한 출처의 분리.** 공유 앱 클라이언트의 쓰기 가능한 `custom:groups`가 현재 ADMIN과 팀 두 곳에 반영됩니다. 사용자 데이터의 역할·팀·한도를 유지하면서 운영자가 승인한 출처로 갈아타는 최소 변경을 검토해 주세요. DB에 기록된 자가 유도 ADMIN과 수동 승인 ADMIN의 구분, 수동 팀 고정, Admin API·UI·CLI·동기화의 결과 일치가 포함됩니다. [Cognito 앱 클라이언트 속성 권한](https://docs.aws.amazon.com/cognito-user-identity-pools/latest/APIReference/API_UserPoolClientType.html) · [ADMIN 판정](../../../admin-api/src/app/core/oidc_identity.py#L155) · [Admin API 역할 해석](../../../admin-api/src/app/core/auth.py#L445)
2. **SAML 인증 출처와 회수.** Cognito `identities`는 연결된 IdP 프로필 정보입니다. 현재 세션과 그룹 속성의 실제 발급 출처를 앱에서 어떻게 판정할지 검토해 주세요. 동일 프로필의 재로그인, 연결된 로컬 프로필, 토큰 갱신, AD FS가 그룹 클레임을 누락하거나 마지막 그룹이 제거된 경우를 포함합니다. [Cognito ID 토큰](https://docs.aws.amazon.com/cognito/latest/developerguide/amazon-cognito-user-pools-using-the-id-token.html)
3. **이메일 검증과 연결 정책.** 현재 로그인과 동기화가 검증된 이메일을 근거로 기존 Gateway 행을 다른 `sub`에 재연결할 수 있습니다. Inbound Federation의 중복 제외 목록은 배포 시점에 계산됩니다. 이메일 표시·검증, 관리자 이메일 허용 목록, 계정 소유권 변경의 판단 근거를 분리하는 수정 범위를 검토해 주세요. AD FS `Mail`을 사용자가 수정할 수 있는지도 AD 관리자 확인 대상입니다. [로그인 재연결](../../../admin-api/src/app/services/oidc_service.py#L541) · [Cognito 동기화 재연결](../../../admin-api/src/app/services/cognito_sync_service.py#L1018) · [배포 시 중복 검사](../deploy/saml_email.py#L138)
4. **AICM 임시 쓰기 범위와 정식 3단계.** 쓰기 가능한 토큰을 현재 인증 모델로 운영하는 영향, 읽기·예산 테스트로 필요한 스코프, 내부 출발지 제한을 검토해 주세요. 정식 전환 시 `cognito:groups`가 없다는 이유로 권한 회수를 되돌리는 fallback을 피하고, 자동 IdP 그룹과 관리된 업무 그룹을 구분해야 합니다. Pre Token Generation의 토큰 그룹 덮어쓰기와 실제 풀 멤버십은 각각 로그인과 동기화에 어떤 결과를 주는지 검토해 주세요. [AWS 자동 IdP 그룹](https://docs.aws.amazon.com/cognito/latest/developerguide/cognito-user-pools-user-groups.html) · [Pre Token Generation](https://docs.aws.amazon.com/cognito/latest/developerguide/user-pool-lambda-pre-token-generation.html)
5. **배포·검증 순서.** 과도기 보완만 먼저 적용하는 경우와 정식 풀 그룹 전환을 하는 경우를 나눠 영향과 롤백 기준을 검토해 주세요. 로그인·키 발급과 실제 모델 호출을 따로 확인하고, 운영 배포 전후 사용자별 역할·팀·한도·모델 허용 목록을 읽기 전용으로 비교합니다. 기존 토큰과 Virtual Key, 수동 배정 및 그룹 권한 회수도 회귀 범위입니다.

검토 결과에는 각 항목의 영향도, 근거 코드, 기존 사용자에 미치는 영향, 필요한 확인 자료, 최소 수정 범위와 검증 조건을 적어 주세요. 구현 상태와 운영에서 관측한 결과, 설계 가정을 구분해 주세요.

## 함께 볼 자료

- [12월 2일 운영 인증 신뢰 상세 보고서](2026-12-02-cognito-trust-review.md)
- [AD FS SAML 연동 및 운영 가이드](../guides/identity/adfs-sso.md)
- [AICM 통합 가이드](README.md)와 [계약 파일](aicm-v1-openapi.json)
