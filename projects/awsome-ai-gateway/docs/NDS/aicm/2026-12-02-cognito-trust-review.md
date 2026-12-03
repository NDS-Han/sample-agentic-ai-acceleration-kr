# 인증 단계 전환과 Cognito 그룹 신뢰 설계

| 항목 | 내용 |
| --- | --- |
| 기준일 | 2026년 12월 2일 KST |
| 확인 범위 | SSIR 운영 AWS 계정 `796378120371`, 리전 `ap-south-1`, EKS `llm-gateway-prod`, Cognito 풀 `ap-south-1_htFYPGP0m` |
| 작성 근거 | Claude 검토 초안, 운영 API와 CloudTrail 조회, Gateway DB 읽기 전용 조회, 배포 이미지와 저장소 코드 대조 |

## 요약

운영 Gateway는 Cognito 로컬 계정과 AD FS SAML 계정을 함께 지원합니다. 두 계정 유형이 같은 앱 클라이언트를 공유하며, Gateway는 `custom:groups`를 팀과 관리자 판정에 사용합니다. 로컬 계정이 직접 쓸 수 있는 속성이 권한과 비용 귀속을 결정하므로, **AICM 전환에 앞서 로컬 계정의 관리자 권한과 팀 배정을 모두 운영자가 통제하는 출처로 옮겨야 합니다.**

읽기 전용 대조에서 **`custom:groups`만으로 ADMIN이 되는 로컬 계정 1개**를 확인했습니다. 해당 계정의 관리자 부여 근거와 현재 팀 배정을 검토한 뒤 정책을 바꿔야 합니다. 운영에서는 AICM 테스트 브리지도 이미 활성화돼 있으므로, 테스트에 허용할 쓰기 범위를 별도로 확인해야 합니다.

## 인증 단계와 계정 분류

| 단계 | 인증 및 그룹 관리 |
| --- | --- |
| 1단계 | Cognito가 로컬 계정의 비밀번호 인증을 처리합니다. 기존 Gateway 운영은 `custom:groups`로 팀과 관리자 여부를 관리했습니다. |
| 1.5·2단계 | 12월 1일 연결한 AD FS SAML을 로컬 인증과 병행합니다. SAML 사용자는 AD FS에서 인증하고, Cognito가 SAML 속성을 프로필에 매핑한 뒤 토큰을 발급합니다. |
| 3단계 목표 | AICM이 Cognito 사용자와 업무용 풀 그룹을 관리합니다. 로컬 계정 생성 및 비밀번호 초기화도 AICM 운영 범위에 포함하는 것이 초안의 계획입니다. |

**비밀번호 사용자**는 Cognito가 자체적으로 인증하는 로컬 계정을 뜻합니다. **SAML 사용자**도 같은 Cognito 풀에 프로필을 가지며, 인증은 AD FS에서 처리합니다. 이번 집계의 로컬 계정 41개는 프로필 수입니다. 실제 비밀번호 로그인 이용자는 별도의 로그인 지표로 집계해야 합니다. [AWS Cognito SAML 사용자 풀 문서](https://docs.aws.amazon.com/cognito/latest/developerguide/cognito-user-pools-saml-idp.html)

## 최초 운영 점검에서 확인한 사실

| 항목 | 확인 결과 |
| --- | --- |
| Cognito 프로필 | 전체 **48개**. 로컬 **41개**, SSIR-SAML **7개** |
| 로컬 계정 상태 | `CONFIRMED` 36개, `FORCE_CHANGE_PASSWORD` 4개, `RESET_REQUIRED` 1개. 전원 `custom:groups` 보유 |
| SAML 계정 상태 | 7개 모두 `EXTERNAL_PROVIDER` 상태와 `SSIR-SAML_` 사용자 이름으로 식별. 6개는 `custom:groups` 보유 |
| 앱 클라이언트 | `llm-gateway-prod-cli` 1개. `COGNITO`와 `SSIR-SAML` 사용. 비밀번호와 SRP 인증 허용, `custom:groups` 쓰기 가능, 풀 MFA 꺼짐, 리프레시 토큰 유효 기간 7일 |
| Gateway 그룹 설정 | `OIDC_GROUPS_CLAIM=custom:groups`. 팀 그룹 접두사는 `SSIR_`, 관리자 그룹은 `SSIR_Claude_Admin` |
| 로컬 ADMIN | Gateway DB에 2개. 운영 설정과 Cognito 프로필 대조 결과, 1개는 그룹만으로 ADMIN, 1개는 검증된 이메일이 `ADMIN_EMAILS`에 등록돼 ADMIN |
| SAML·로컬 이메일 중복 | 0건 |
| 업무용 풀 그룹 | 로컬 계정의 일반 풀 그룹 소속은 39/41개. `Claude_*` 그룹 소속은 1/41개. SAML 계정 7개 모두 자동 IdP 그룹 소속이며, 일반 풀 그룹 소속은 0개 |
| 운영 이미지 | Admin API `cdadedb3`, Admin UI `6577b7b7`, Gateway Proxy `2c144474`. Claude 초안의 `6577b7b7`은 재확인 시점의 Admin UI 태그 |
| AICM 테스트 브리지 | `APP_ENV=prod`, `AICM_API_ENABLED=true`, `AICM_TEST_ATTRIBUTE_GROUPS=true`, `COGNITO_FEDERATED_PROVIDER_NAME=SSIR-SAML`. 운영 Admin API에서 AICM 활성 상태 확인 |
| SAML 이메일 검증 | 12월 1일 23:17 KST에 Inbound Federation 트리거 연결. 검증 매핑과 함수 배포 상태 확인. 12월 2일 조회 시 SAML 7개 모두 `email_verified=false` |
| CloudTrail 최근 90일 | 사용자 직접 `UpdateUserAttributes` 기록 0건. 운영 풀의 성공한 `AdminUpdateUserAttributes` 40건은 모두 `llm-gateway-deployer` 역할에서 요청. 변경 속성 필드는 40건 모두 가려져 있음 |

이메일 자동 검증 트리거 연결 이후의 운영 SAML 콜백과 프로필 갱신은 조회 범위에서 관측되지 않았습니다. 이메일 자동 검증의 실사용 판정은 새로운 AD FS 로그인에서 Cognito 프로필과 새 ID 토큰의 `email_verified`를 함께 확인한 뒤 내립니다. 기존 두 중복 이메일은 이전 NameID 프로필을 정리했고, 확인된 Gateway 호출 이력은 남긴 최신 프로필에 연결돼 있습니다. [AWS Inbound Federation 문서](https://docs.aws.amazon.com/cognito/latest/developerguide/user-pool-lambda-inbound-federation.html) · [AWS Cognito CloudTrail 이벤트](https://docs.aws.amazon.com/cognito/latest/developerguide/logging-using-cloudtrail.html)

## 발견 A. 사용자 쓰기 속성이 Gateway 권한을 결정

운영 앱 클라이언트에는 로컬 계정의 SDK 인증과 `custom:groups` 쓰기 권한이 함께 설정돼 있습니다. Cognito의 SDK 인증에서 발급되는 사용자 액세스 토큰은 앱 클라이언트가 허용한 자기 속성을 수정할 수 있습니다. Gateway는 해당 속성을 팀 선택과 ADMIN 판정에 그대로 사용합니다. 영향을 받는 범위는 관리자 API 권한, 팀에 연결된 예산·한도·모델 정책, 호출 비용의 팀 귀속입니다. 운영 설정과 코드를 대조해 이 경로를 확인했습니다. [AWS 토큰 권한](https://docs.aws.amazon.com/cognito/latest/developerguide/amazon-cognito-user-pools-using-the-access-token.html) · [Cognito 배포 설정](../../../deployment/terraform/modules/cognito/main.tf#L233) · [Gateway 로그인과 팀 판정](../../../admin-api/src/app/services/oidc_service.py#L131) · [관리자 판정](../../../admin-api/src/app/core/oidc_identity.py#L155)

### 즉시 보완안

1. **로컬 계정의 관리자 권한과 팀을 함께 보호합니다.** 이미 승인된 역할·팀·한도를 먼저 대조하고, 로그인이나 자동 동기화로 들어오는 자기 쓰기 그룹 변경이 이를 바꾸지 못하게 합니다. 기존 사용자 수동 팀 고정 정책인 `team_source=manual`을 활용할 수 있습니다. 팀 이동은 권한과 비용에 영향을 주므로 승인된 운영 변경으로 처리합니다.
2. **그룹만으로 ADMIN을 받는 로컬 계정 1개를 확인합니다.** 운영자가 정당한 부여를 확인하면 검증된 관리자 이메일 또는 출처와 승인 이력이 명확한 수동 권한으로 옮깁니다. 현재 배포는 관리자 이메일·그룹 매핑이 설정된 상태에서 토큰이 ADMIN으로 판정되지 않으면 DB ADMIN을 강등할 수 있습니다. 수동 관리자 권한을 사용하려면 의도적으로 부여한 권한과 과거 토큰에서 계산해 저장한 역할을 정책에서 구분해야 합니다. [관리 API 역할 정책](../../../admin-api/src/app/core/auth.py#L445) · [동기화 역할 정책](../../../admin-api/src/app/services/cognito_sync_service.py#L76)
3. **제품 전 경로에서 같은 판정을 사용합니다.** Admin API 요청, 웹 프로비저닝, Claude CLI 키 교환, Cognito 전체·단건·그룹 동기화에 공통 정책을 적용합니다. Admin UI는 같은 권한을 메뉴에 반영해야 합니다. 현재 전체·단건 동기화는 속성과 풀 그룹을 합쳐서 보고, 로그인은 설정된 한 클레임을 읽습니다. [전체 동기화](../../../admin-api/src/app/services/cognito_sync_service.py#L656) · [단건 동기화](../../../admin-api/src/app/services/cognito_sync_service.py#L1375) · [Admin UI 역할 표시](../../../admin-ui/src/lib/auth.ts#L59)
4. **감사와 알림을 추가합니다.** 기존 `TRANSFER_USER` 감사 기록을 활용해 변경을 제안한 출처와 승인 여부를 구분합니다. 운영자가 승인하지 않은 그룹 변경은 팀 이동을 보류하고 원인 조사에 필요한 정보만 기록합니다. CloudTrail 이벤트를 Slack 연계 탐지에 활용하고, 사용자 직접 변경과 관리자 변경을 각각 추적합니다. [팀 이동 감사 구현](../../../admin-api/src/app/services/user_team_service.py#L608) · [AWS EventBridge Cognito 이벤트](https://docs.aws.amazon.com/eventbridge/latest/ref/events-ref-cognito-idp.html)
5. **기존 로그인 호환성을 검증합니다.** 로컬 계정과 AD FS 사용자 모두의 로그인, 기존 세션, CLI 재인증, 이미 발급된 키를 점검합니다. SAML 매핑에는 앱 클라이언트의 해당 속성 쓰기 권한이 필요합니다. 클라이언트를 분리할 경우 SDK 인증 범위와 토큰 대상, 기존 리프레시 토큰 이행을 함께 확인합니다. [AWS 앱 클라이언트 속성·인증 설정](https://docs.aws.amazon.com/cognito-user-identity-pools/latest/APIReference/API_UserPoolClientType.html) · [AWS 토큰 폐기 동작](https://docs.aws.amazon.com/cognito/latest/developerguide/token-revocation.html)

## 발견 B. 이메일 검증과 계정 재연결이 한 정책으로 묶여 있음

로그인과 Cognito 동기화는 먼저 Cognito `sub`로 Gateway 사용자를 조회합니다. 같은 `sub`가 없고 검증된 이메일이 기존 계정과 일치하면 그 계정의 `sso_subject`를 새 값으로 바꿀 수 있습니다. 배포 시 계산되는 SAML 이메일 중복 제외 목록은 그 시점의 프로필을 기준으로 합니다. 운영의 현재 이메일 중복은 0건이며, AD FS `Mail`의 사용자 수정 권한은 AD 관리자 확인이 필요합니다. [로그인 재연결 경로](../../../admin-api/src/app/services/oidc_service.py#L541) · [동기화 재연결 경로](../../../admin-api/src/app/services/cognito_sync_service.py#L1018) · [배포 시 중복 집계](../deploy/saml_email.py#L138)

### 보완안

- **이메일 검증을 연락처 신뢰 근거로 사용하고, 계정 연결은 별도 승인으로 처리합니다.** 새 `sub`가 같은 이메일의 기존 계정을 만나면 로그인과 동기화 모두 재연결을 보류합니다. 운영자가 기존 사용자 ID, 로그인 출처, 승인 기록을 확인하고 연결을 실행하도록 합니다.
- **충돌 점검은 로그인·동기화 단계에 둡니다.** 기존 계정 소유권을 확인하는 DB 검사와 재연결 방지를 같은 정책으로 처리합니다. 프록시 모델 호출 경로는 추가 Cognito 조회 없이 유지합니다.
- **`identities`와 이름 접두사는 프로필 연결 정보로 해석합니다.** 연결된 IdP 정보와 현재 세션이 어느 경로에서 인증됐는지는 별도로 판단해야 합니다. SAML에서 들어온 그룹을 권한에 사용하려면 검증된 풀·앱 클라이언트와 함께, 해당 세션 또는 속성의 발급 출처를 확인할 근거가 필요합니다. [AWS ID 토큰 클레임 문서](https://docs.aws.amazon.com/cognito/latest/developerguide/amazon-cognito-user-pools-using-the-id-token.html)
- **`ADMIN_EMAILS`는 승인된 운영자에 한정합니다.** AD 관리자가 `Mail`을 누가 수정할 수 있는지 확인할 때까지 이메일 자동 재연결 문제를 별도 차단 과제로 관리합니다.

## 발견 C. 운영 AICM 테스트 브리지의 실제 쓰기 범위

현재 브리지는 AICM 활성화 조건 중 풀 그룹 기준 검사를 완화합니다. 활성화된 라우터에는 스코프 검사를 받는 사용자 동기화, 허용 모델·클라이언트 수정, 예산 변경 경로가 포함됩니다. 따라서 테스트 범위는 문서와 함께 발급 토큰의 스코프 또는 라우트 제약으로 적용해야 합니다. 읽기나 예산 계약 검증에 필요한 권한을 구체적으로 정하고 정식 사용자·모델 권한 변경과 별도로 관리합니다. [활성화 조건](../../../admin-api/src/app/core/aicm_activation.py#L78) · [AICM 라우트 스코프](../../../admin-api/src/app/routers/aicm_admin.py#L45) · [AICM 테스트 브리지 운영 문서](README.md)

## 권장 신뢰 모델

| 사용자 유형 | 과도기 ADMIN 출처 | 과도기 팀 출처 | 3단계 권한 출처 |
| --- | --- | --- | --- |
| Cognito 로컬 계정 | 검증된 운영자 이메일 또는 승인 이력이 있는 수동 관리자 권한 | 운영자가 확인한 기존 팀을 유지하고 승인된 변경만 반영 | AICM이 관리하는 승인된 업무용 풀 그룹 |
| AD FS SAML 계정 | 출처를 확인한 AD FS 관리자 그룹 | 출처를 확인한 AD FS 업무 그룹 | AICM이 관리하는 승인된 업무용 풀 그룹 |

3단계 전환에서 `pool_first`와 최종 풀 그룹 단일 기준을 구분합니다. 마이그레이션 도중 SAML 속성을 사용하는 경우 대상과 종료 시점을 명시하고, 이전 완료 여부를 사용자 단위로 관리합니다. 이전 완료 사용자의 업무용 풀 그룹이 제거되면 팀·권한 회수로 처리합니다. Cognito가 자동으로 만드는 IdP 그룹은 가입 증거로만 분류하며 업무 그룹 선택에서 제외합니다. 비상 관리자 권한은 운영 승인과 감사 이력을 가진 별도 정책으로 정합니다. [AWS 자동 IdP 그룹 문서](https://docs.aws.amazon.com/cognito/latest/developerguide/cognito-user-pools-user-groups.html)

현재 그룹 이름은 `SSIR_*`이고 AICM이 계획하는 이름은 `Claude_*`입니다. 두 명칭을 같은 팀에 연결할 때는 기존 `oidc.team_group_aliases` 설정을 사용할 수 있습니다. 현재 별칭은 NDS 배포 설정에서 반영됩니다. 관리 화면에서 변경하려면 별도 기능으로 범위와 권한을 정해야 합니다. [그룹 별칭 해석](../../../admin-api/src/app/core/oidc_identity.py#L118) · [NDS 렌더링](../deploy/render/eks.py#L267)

### AICM 개발진과 합의할 인터페이스

- 팀과 관리자 역할을 판정하는 풀 그룹 목록, 이름 규칙, 팀 대응표를 합의합니다.
- 계정 프로비저닝은 초안의 현재 명세에 따라 이메일 속성과 풀 그룹 인터페이스를 사용합니다. `custom:groups`의 사용 범위를 바꾸는 경우 Gateway 운영과 배포 순서를 먼저 합의합니다.
- 기존 로컬 사용자의 그룹 이관은 AICM 팀과 주체·일정·기준을 확정한 뒤 진행합니다. 그룹 추가·삭제·이름 변경 시 운영 통지와 이전 순서를 정합니다.

## 검증과 배포 순서

1. **운영자 확인**을 먼저 진행합니다. 로컬 그룹 전용 ADMIN 1명의 부여 근거, 41개 로컬 프로필의 팀·한도·모델 정책, 운영에서 허용할 AICM 테스트 권한을 확인합니다.
2. **운영 스냅샷과 후보 정책을 읽기 전용으로 비교**합니다. 두 계정 유형별로 역할·팀·한도·모델 허용 목록을 비교하고, 차이가 나는 항목마다 의도와 승인 근거를 남깁니다.
3. **격리 환경에서 회귀 검증**을 진행합니다. 초안의 개발 환경 검증은 정책 함수와 API 테스트에 적용하고, AICM 활성화까지 포함하는 검증은 내부 스테이징에서 진행합니다. 현재 활성화 코드는 `APP_ENV=dev/development`를 차단합니다. [AICM 환경 조건](../../../admin-api/src/app/core/aicm_activation.py#L92)
4. **NDS 방식으로 권한 보완을 먼저 배포**합니다. 배포 전후 웹 로그인, Claude CLI 모델 호출, 팀별 사용량과 예산 귀속을 비교합니다. 전환 전에 발급한 토큰·키에 대해서도 권한 회수가 반영되는지 확인합니다.
5. **AICM이 운영 업무 그룹을 채우고 정합성을 검증한 뒤 3단계를 전환**합니다. 이관 기간에는 로컬 사용자와 SAML 사용자의 전환 상태, 그룹 제거, 롤백 시 권한과 팀을 검증합니다. 롤백 대상 정책은 로컬 사용자 쓰기 그룹이 권한을 바꾸지 못하도록 이미 보완된 과도기 정책으로 설정합니다.

| 테스트 | 통과 기준 |
| --- | --- |
| 로컬 계정의 그룹과 역할 | 사용자 쓰기 속성 변경으로 ADMIN 승격이나 팀 이동이 발생하지 않는다. 승인된 운영 변경만 반영되고 감사 기록이 남는다. |
| SAML 역할과 팀 | 정상 AD FS 사용자와 관리자가 의도한 팀에 배정되고 모델 호출과 관리 접근이 정책에 맞게 작동한다. |
| 이메일 충돌 및 검증 | 서로 다른 `sub`의 프로필이 같은 이메일을 가지면 로그인·동기화에서 자동 연결되지 않는다. 실제 AD FS 로그인으로 Cognito 프로필과 새 ID 토큰의 검증 상태를 확인한다. |
| 풀 그룹 전환 | 플래그 양쪽에서 로컬·SAML 사용자를 검증한다. 자동 IdP 그룹, 업무 그룹 없음, 업무 그룹 제거, 양쪽 그룹이 충돌하는 경우를 포함한다. |
| AICM 브리지 | 발급된 스코프에 따라 테스트에 허용한 작업만 가능하고, 사용자·권한 쓰기 제한이 실제 요청에서 적용된다. |

## 운영 조치와 미결 사항

| 질문 또는 조치 | 담당 | 확인 상태 |
| --- | --- | --- |
| 그룹 이름을 `Claude_*`로 통일할지, `SSIR_*`와 병행할지 | AICM 개발진 및 Gateway 운영 | 그룹 목록, 관리자 그룹, 팀 대응표를 확정해야 함 |
| 비밀번호 계정의 `custom:groups`를 누가 넣고 변경하는지 | Gateway 운영 | CloudTrail 40건의 IAM 역할 확인 완료. 실제 실행자와 변경 필드 확인 필요 |
| AD FS 사용자가 자신의 `Mail`을 수정할 수 있는지 | AD FS 관리자 | 권한 근거 확인 필요 |
| `custom:groups` 전용 로컬 ADMIN을 어떤 승인 출처로 옮길지 | Gateway 운영 | 1개 확인. 정당한 부여 확인 및 이전 필요 |
| 기존 로컬 계정 41개의 풀 그룹 이관 주체와 일정 | AICM 개발진 및 Gateway 운영 | 기존 팀·한도 대응표와 전환 순서 합의 필요 |
| 운영 AICM 브리지의 허용 토큰 스코프와 사용 기간 | AICM 개발진 및 Gateway 운영 | 브리지 활성 확인. 테스트 작업 범위 확정 필요 |
| 이메일이 포함된 운영 EC2 임시 사용자 목록 처리 | Gateway 운영 | `/tmp/claude-1000/` 하위 `scratchpad/users.json` 후보 1개 경로 확인. 보존 필요성과 삭제 권한 확인 후 처리 |

**적용 우선순위는 로컬 계정의 관리자·팀 변경 차단, AICM 테스트 쓰기 범위 통제, 이메일과 계정 연결의 분리, 3단계 풀 그룹 전환 순서입니다.** 12월 2일 검토는 운영 조회와 코드 대조로 진행했습니다.

## Devin 인수인계 후속 확인

12월 2일 추가 커밋과 운영 데이터를 대조했습니다. 운영 Helm은 **리비전 32 `deployed`**, Admin API와 Scheduler는 `ceaf4db2`, Admin UI는 `6577b7b7`입니다. `cdadedb3`에서 활성화한 AICM 테스트 브리지는 운영에서 켜져 있고, 로그인 그룹 출처는 `custom:groups`입니다.

| 항목 | 후속 확인 결과 |
| --- | --- |
| 복수 SAML 그룹 파싱 | `ceaf4db2`가 Cognito의 대괄호 직렬화와 요소의 따옴표를 해석하도록 공통 파서를 수정했습니다. 저장소에서 파서·웹 프로비저닝·Cognito 단건 동기화 테스트 82개와 서브테스트 2개가 통과했고, 모의 객체 경고 1건이 있었습니다. [공통 그룹 파서](../../../admin-api/src/app/core/oidc_identity.py#L91) · [AWS Cognito 다중값 매핑](https://docs.aws.amazon.com/cognito/latest/developerguide/cognito-user-pools-specifying-attribute-mapping.html) |
| 사용자 역할·팀 | Venkata와 Tapankar의 운영 DB 역할은 `ADMIN`, 팀은 `Users`로 확인했습니다. 두 Cognito 프로필에 복수 그룹 값이 있습니다. |
| SAML 이메일 표시·집계 | SAML 7명 모두 Gateway의 표시명이 Cognito 이메일과 일치합니다. **전용 `saml_email`은 0/7명**, 정규 이메일 일치도 0/7명입니다. 표시명에 이메일이 보일 수 있으며, 사용자 이메일 검색·집계에 쓰이는 전용 필드의 검증은 별도입니다. `ceaf4db2` 기준 `saml_email` 저장은 웹 프로비저닝·키 교환 경로에서 수행됩니다. [이메일 저장 경로](../../../admin-api/src/app/services/oidc_service.py#L201) |
| 이전 NameID 프로필 | 운영 Cognito에서 도메인 접두사가 붙은 SAML 프로필과 중복 이메일은 각각 0건입니다. Gateway에는 현재 Cognito `sub`와 일치하지 않는 이전 계정 후보 2개가 활성 상태이고, 연결된 호출과 유효 키는 각각 0건입니다. |
| Venkata CLI | 현재 프로필에 성공한 Claude Code 호출 2건이 있습니다. 최신 기록은 12월 1일 16:09:14 KST입니다. 리비전 32 이후 신규 모델 호출은 별도 실측이 필요합니다. |
| Rajesh 온보딩 | Cognito에서 `custom:groups`가 비어 있고 Gateway DB는 `DEVELOPER`, `Default Team`으로 확인했습니다. AD 그룹 가입 상태와 실제 SAML 클레임 발급·매핑 상태를 AD 팀에서 확인해야 합니다. |
| Cognito 이메일 검증 | SAML 7명 모두 `email_verified=false`입니다. 새 AD FS 로그인에서 Cognito 프로필과 새 ID 토큰을 함께 확인해야 합니다. |
| AICM 서비스 토큰 | 인수인계에 명시된 토큰의 메타데이터를 확인했습니다. 활성 상태, 스코프 8개, CIDR 제한 0개, 만료 2027년 1월 1일 09:49 KST입니다. 스코프에 `users:write`, `users:sync`, `budgets:write`, `tokens:rotate`가 포함됩니다. |

### 운영 영향과 남은 확인

- **온보딩 파서 수정과 권한 출처 보완은 별도 작업입니다.** 파서가 정상화됐고 운영 그룹 출처는 여전히 `custom:groups`입니다. 로컬 사용자 속성의 관리자·팀 판정 영향과 운영 AICM 테스트 토큰의 최소 권한 적용은 계속 우선순위입니다. 내부 ALB의 네트워크 경계와 토큰의 CIDR 제한은 각각 확인해야 합니다. [AICM CIDR·스코프 검사](../../../admin-api/src/app/core/integration_auth.py#L239)
- **직접 DB 팀 삭제는 일반 운영 절차로 사용하기 전에 참조 관계를 확인해야 합니다.** 운영 PostgreSQL에서 `auth.teams`를 참조하는 외래 키를 실제로 확인했습니다. 참조 테이블은 `auth.users`, `auth.team_allowed_clients`, `model.team_allowed_models`, `usage.daily_aggregates`, `usage.productivity_events`, `usage.usage_logs`입니다. 현재 멤버 수 외에 과거 호출·집계·정책 참조와 비용 보존을 확인합니다.
- **3단계에서 토큰의 그룹 클레임과 실제 풀 그룹을 구분합니다.** Pre Token Generation Lambda의 그룹 덮어쓰기는 토큰 표시를 바꿉니다. Gateway 로그인과 풀 멤버십을 읽는 동기화가 같은 권한을 내리려면 관리되는 풀 그룹을 기준으로 설계해야 합니다. 사용자 쓰기가 가능한 속성을 신뢰된 그룹으로 직접 복사하는 설계는 기존 위험을 그대로 전달합니다. AD FS에서 그룹 클레임이 빠졌을 때 Cognito에 이전 매핑 값이 남을 수 있으므로 그룹 회수 테스트에도 이 경우를 포함합니다. [AWS Pre Token Generation 문서](https://docs.aws.amazon.com/cognito/latest/developerguide/user-pool-lambda-pre-token-generation.html) · [AWS Cognito 매핑 값 유지 동작](https://docs.aws.amazon.com/cognito/latest/developerguide/cognito-user-pools-specifying-attribute-mapping.html)
- **운영 EC2의 테스트 비밀번호 파일은 권한 `0664`로 확인했습니다.** 다른 로컬 계정에 읽기 권한이 있는 상태입니다. 운영자가 파일 권한을 제한하고 테스트 비밀번호의 유효 여부와 회전 필요성을 확인해야 합니다. 후속 점검에서는 파일 권한과 토큰 메타데이터만 확인했습니다.
- **Edge 보안 DNS와 CLI 타임아웃의 인과관계는 인수인계의 추정입니다.** 브라우저에서 관리 화면을 열 수 있는지와 Gateway CLI에서 운영 Admin API 및 모델 엔드포인트에 도달하는지는 별도로 검증합니다.
