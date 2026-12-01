# ADFS SAML SSO 연동 가이드

**한국어** · [English](adfs-sso.en.md)

Cognito User Pool 에 SAML IdP(ADFS)를 선언적으로 연동하는 절차.
NDS 배포 방식을 따른다 — 설치자가 `gateway.yaml` 을 갱신하면 수렴은 `./deploy apply` 의 표준 경로.

## 배경 — 왜 코드화가 필요한가

콘솔에서 수동으로 SAML IdP 를 등록하고 클라이언트에서 활성화해도,
`supported_identity_providers` 가 terraform 에 `["COGNITO"]` 로 고정돼 있으면
다음 apply 때 되돌아가 hosted UI 의 SAML 버튼이 사라진다. IdP 엔티티는
살아있지만 **로그인 경로가 비활성화**되는 것이다. 이 모듈은 IdP 선언과
클라이언트 활성화를 함께 코드화해 이 drift-revert 를 구조적으로 막는다.

## 사전 준비 (고객사 ADFS 관리자와 협의)

1. ADFS federation metadata URL 또는 XML 파일
2. 게이트웨이용 AD 그룹명 — 파싱 규칙: `<prefix>` 제거 후 나머지를 `_` 로 분해
   - 1세그먼트 → `(Default Department, team)` / 2세그먼트 → `(dept, team)`
   - 예: prefix `ssir_` + 그룹 `ssir_claude_users` → dept `claude`, team `users`
   - **대소문자 구분** — AD assertion 값 · prefix · admin_groups 전부 일치 필요
3. admin 부트스트랩 그룹명 (예: `ssir_claude_admin`)
4. ADFS Relying Party Trust 값. **RP Identifier**는 `urn:amazon:cognito:sp:<user-pool-id>`이며,
   **ACS URL**은 `https://<hosted-ui-host>/saml2/idpresponse`입니다. 설치 도구가 환경별 값을 출력합니다.

## 설치

```bash
python3 deployment/scripts/setup-adfs-sso.py setup \
    --provider-name ssir-adfs \
    --metadata-url https://adfs.example.com/federationmetadata/2007-06/federationmetadata.xml \
    --group-prefix ssir_ --admin-group ssir_claude_admin
```

설치자가 하는 일:
1. 메타데이터 fetch + SAML 메타데이터 유효성 검증
2. 풀에 동명 수동 IdP 가 있으면 감지 — adopt(import) 절차 출력 (`--execute-import` 로 직접 실행 가능)
3. `gateway.yaml` 정합 세트 갱신:
   - `infra.cognito_saml.<name>` — IdP 정의 (terraform 리소스)
   - `oidc.groups_claim: custom:groups` — **attribute-mode 필수 연계**
   - `oidc.group_prefix` / `oidc.admin_groups`
4. 고객사 ADFS 관리자용 relying party trust 설정값 출력 (identifier/ACS URL/claim rules)

이후 출력되는 순서대로: `./deploy render` → (수동 IdP 있으면 import) → `./deploy apply` → `./deploy doctor` (saml-idp 점검).

### SSIR의 SAML 이메일 자동 검증

AD FS가 디렉터리에서 관리하는 `Mail`을 이메일 검증 근거로 사용하려면 EKS 배포 설정에 기존 SAML IdP 이름을 지정합니다.

```yaml
infra:
  cognito_saml_trusted_email_provider: SSIR-SAML
```

`./deploy apply`는 선언된 `email` 매핑을 사용하고 Cognito Inbound Federation Lambda를 연결합니다. 신규 사용자와 기존 사용자가 SAML로 로그인할 때 모두 동작합니다. 확인 시 Cognito 프로필과 새 ID 토큰의 `email_verified`가 `true`인지, `custom:groups`와 Gateway 역할이 예상과 일치하는지 확인합니다.

같은 이메일이 여러 Cognito 프로필에 등록돼 있으면 배포 시 해당 주소를 자동 검증 대상에서 제외합니다. 프로필 중복을 해결한 뒤 다시 배포하면 제외 목록이 갱신됩니다.

연결을 해제하려면 설정값을 `""`로 바꾸고 `./deploy apply`를 실행합니다. 이미 검증된 프로필의 저장값을 변경하려면 개별 계정에서 그 상태를 별도로 조정해야 합니다.

## 고객사 ADFS 측 설정 — 반드시 확인할 함정

설치자가 출력하는 relying party trust 값 외에, claim issuance rule 의 **형식**이
성패를 가른다:

| LDAP attribute | outgoing claim type | 비고 |
|---|---|---|
| `E-Mail-Addresses` | `E-Mail Address` | |
| `Display-Name` | `Name` | |
| **`Token-Groups - Unqualified Names`** | `Group` | ⚠ 아래 함정 참조 |

- ⚠ **SID 함정** — LDAP attribute 를 `Token-Groups`(또는 `as SIDs`)로 선택하면
  그룹명이 아니라 `S-1-5-21-...` 형태의 SID 가 실려 그룹 파싱이 전부 실패한다.
  반드시 `Token-Groups - Unqualified Names` 여야 순수 그룹명(`ssir_claude_users`)이 온다.
  `Qualified by Domain Name` 계열은 `DOMAIN\group` 형태라 prefix 매칭이 깨진다.
- ⚠ **claim URI 정합** — outgoing `Group` 의 URI 는 `http://schemas.xmlsoap.org/claims/Group`
  이다. 이것이 설치자 기본값(`--groups-claim`)과 일치해야 하며, 고객사가 다른 URI
  (예: `http://schemas.microsoft.com/ws/2008/06/identity/claims/groups`)를 쓰면
  설치 시 `--groups-claim` 으로 맞춰야 한다 — attribute mapping 의 값이 이 URI 이다.
- **형식과 길이**. Cognito가 다중 값을 대괄호로 감싸면 현재 그룹 파서는 양 끝의
  대괄호와 인코딩을 보존합니다. 여러 그룹을 게이트웨이에 전달해야 하는 환경에서는
  필요한 그룹만 골라 `;`로 연결한 문자열을 사용할 수 있습니다. Cognito 매핑 속성은
  2,048자 이내여야 합니다. 아래 SSIR 운영안은 한 개의 그룹 값으로 팀과 역할을 결정합니다.
  [AWS 속성 매핑 문서](https://docs.aws.amazon.com/cognito/latest/developerguide/cognito-user-pools-specifying-attribute-mapping.html)

## SSIR 단일 그룹으로 팀과 역할 매핑

AD FS와 Cognito의 SAML 로그인은 성공했습니다. 두 그룹에 속한 계정으로 확인한
SAML 응답에서 `temp`에는 `SSIR_Claude_Admin`과 `SSIR_Claude_Users`가 모두
있었지만, 게이트웨이에 매핑하는 `http://schemas.sec.com/2018/05/identity/claims/DM`에는
`SSIR_Claude_Admin`만 있었습니다. Cognito의 `custom:groups`에도 Admin 값 하나가
저장됐습니다. SSIR은 이 상태에서 그룹 하나로 팀과 역할을 결정하는 방식을 채택했습니다.

| Cognito에 저장된 SAML 그룹 | 게이트웨이 소속 팀 | 그룹 기준 역할 |
|---|---|---|
| `SSIR_Claude_Admin` | `Claude / Users` | `ADMIN` |
| `SSIR_Claude_Users` | `Claude / Users` | `DEVELOPER` |

NDS EKS 배포의 `gateway.yaml`에 다음 값을 지정하고, 기존 `oidc.admin_groups` 목록에
`SSIR_Claude_Admin`을 포함합니다. 별칭은 로그인과 Cognito 동기화에서 팀을 선택할 때만
적용합니다. 역할은 원래 SAML 그룹으로 판정합니다.

```yaml
oidc:
  groups_claim: custom:groups
  group_prefix: SSIR_
  team_group_aliases:
    SSIR_Claude_Admin: SSIR_Claude_Users
```

팀이 추가되면 `SSIR_Claude_Platform`은 `Claude / Platform`으로,
`SSIR_Claude_Data`는 `Claude / Data`로 직접 매핑됩니다. 게이트웨이 계정에는 소속 팀
하나가 지정됩니다. 관리자를 팀별로 배정하려면 팀을 구분할 정보가 필요하고, 팀 내부 관리
권한은 게이트웨이의 `TEAM_LEADER` 역할로 부여할 수 있습니다.

dev 배포 후 Admin 전용 계정과 Users 전용 계정으로 각각 `gateway-cli login`을 실행해
Virtual Key 발급을 확인합니다. 이어서 Claude CLI에서 Users 팀이 허용한 모델로 짧은 요청을
보내 응답을 확인합니다. 대시보드에서는 두 계정의 소속 팀과 역할도 확인합니다.

## 핵심 정합성 — groups_claim

SAML attribute 경로에서 그룹은 토큰의 **`custom:groups`** 클레임에 실린다.
`groups_claim` 이 기본값(`cognito:groups`)이면 로그인 시점에 읽히는 그룹이
없어 `reject_unmatched_groups` 하에서 **전원 403** 이 된다. schema 가 이
조합을 경고하며, 설치자는 항상 정합성 있게 함께 쓴다.

Cognito에서 SAML 값을 저장하려면 mutable `custom:groups`와, 로그인에 사용하는 앱
클라이언트의 `WriteAttributes`에 `custom:groups`가 필요합니다. 토큰에서 읽으려면
`ReadAttributes`에도 포함되어야 합니다. 현재 저장소의 Terraform 모듈은
`custom:groups`를 읽기 목록에만 선언합니다. `saml-idp` 점검이 통과해도 실제
클레임 저장과 사용자 등록을 확인해야 합니다. 그룹 값은 권한 결정에 쓰이므로,
쓰기 권한을 변경하기 전에 사용자가 자기 그룹 속성을 수정할 수 없는지 함께 검토합니다.
[AWS 속성 매핑 문서](https://docs.aws.amazon.com/cognito/latest/developerguide/cognito-user-pools-specifying-attribute-mapping.html) ·
[AWS 사용자 속성 변경 API](https://docs.aws.amazon.com/cognito-user-identity-pools/latest/APIReference/API_UpdateUserAttributes.html)

## 동작 구조

- 로그인 화면: hosted UI 에 네이티브 폼 + "Sign in with <IdP>" 버튼 공존 (혼합 기본 지원)
- JIT 프로비저닝: SAML 첫 로그인 시 풀에 federated 사용자 자동 생성, 매 로그인마다 attribute 갱신
- 팀/역할 해석: stage-2 attribute mode 에서는 `custom:groups` attribute → 기존 그룹 파싱 규칙. sync 는 같은 claim 을 우선 읽고 풀멤버십을 backstop 으로 본다. stage-3 에서는 `cognito:groups` pool 그룹이 정본이다
- 웹 로그인: 로그인 콜백이 게이트웨이의 팀과 역할을 등록하고 세션을 발급합니다. VK는 `gateway-cli login`에서 발급합니다.

## 혼합 운영 — 네이티브 + federated 사용자 공존

hosted UI 는 네이티브 폼과 SAML 버튼이 공존한다. 그런데 `groups_claim` 은
하나뿐이라 두 종류 사용자의 그룹 경로를 동시에 읽지 못한다:

| 사용자 종류 | 그룹 소스 | 토큰 클레임 |
|---|---|---|
| federated (ADFS) | SAML assertion → attribute | `custom:groups` |
| 네이티브 (풀 직접 생성) | 풀 그룹 멤버십 | `cognito:groups` |

`custom:groups` 모드에서 네이티브 사용자는 로그인 시점에 풀 멤버십을 못
읽는다 (sync 가 이중 경로로 교정하는 backstop 이지만 첫 로그인 판정은 먼저다).

### break-glass 네이티브 계정 절차 (현재 — 코드 변경 없음)

운영 사용자가 federated 인증을 사용하는 환경에서는 초기 부트스트랩과 비상 복구에
네이티브 계정을 사용합니다. stage-2 attribute 모드에서는 이 계정의 ADFS 모드
호환성을 다음과 같이 확인합니다.

1. 풀에서 해당 네이티브 사용자의 속성에 `custom:groups` 를 수동 설정
   (예: `ssir_claude_admin`) — attribute 는 사용자 종류와 무관하게 읽힌다
2. 해당 계정이 사용하는 앱 클라이언트와 인증 흐름에서 사용자가 그룹 속성을 직접
   변경할 수 없는지 확인합니다.
3. 전환 전에 네이티브 로그인으로 팀과 관리자 역할이 정상인지 확인합니다.

stage 3 에서는 `custom:groups` 가 권한 정본이 아니므로 이 방법만으로는
비상 계정을 복구할 수 없습니다. 비상 native 사용자를 필요한 Cognito pool
그룹(예: admin/team 그룹)에 직접 넣고, 전환 전후에 실제 로그인과 기존
Virtual Key/CLI 접근을 각각 확인합니다.

### 혼합 운영 원칙 — 권한 정본은 단계당 하나

현재 구현은 로그인 시 `oidc.groups_claim` 하나만 읽는다. attribute 그룹과
pool 그룹을 **항상 union 으로 합치는 규칙은 채택하지 않는다**. union 은 한쪽
소스에서 권한을 제거해도 다른 쪽의 stale 값이 권한을 유지시켜 회수 시점을
늦추고, 어느 소스가 권한을 부여했는지 감사·재현을 어렵게 한다.

- stage 2 — SAML attribute 모드를 쓰면 `custom:groups` 가 정본이다.
- stage 3 — AICM opt-in 과 함께 `cognito:groups` pool 그룹이 정본이다.
- 전환 중에는 실제 테스트 로그인과 sync 결과로 두 정본을 섞지 않았는지 확인한다.
  동일인의 native/federated 계정이 중복돼 있으면 운영자가 식별해 정리한다.

`features.aicm_adfs_provider` 와 `COGNITO_FEDERATED_PROVIDER_NAME` 은 사용할
SAML provider 를 선택하는 구성일 뿐이다. Cognito 계정 linking, 별도 사용자
프로필 병합, 기존 native/federated 계정의 자동 이관을 수행하지 않는다.

## AICM 전환 시 cutover

AICM opt-in 전에 stage-2 SAML 경로가 실제로 동작함을 증명한다:

1. 실제 ADFS 테스트 사용자로 hosted UI 로그인이 성공하고, 토큰 claim·팀·역할이
   기대와 같은지 확인한다.
2. break-glass native 관리자 계정과 기존 `gateway-cli login`/Virtual Key 가
   계속 동작하는지 확인한다. 동일인의 native/federated 계정 중복 여부도 미리
   기록한다 — 자동 계정 linking 은 없다.
3. AICM 이 관리할 Cognito pool 그룹 멤버십을 준비하고 sync 로 팀·역할을 확인한다.
4. `features.aicm_adfs_provider` 를 선언해 stage 3 로 전환한다. schema/render 는
   정적 조합만 검증하므로, 배포 후에도 선택한 provider 가 의도한 pool/client 에
   활성화돼 있는지와 실제 ADFS 로그인을 다시 확인한다.
5. pool 그룹 추가·제거가 권한 부여와 회수에 반영되는지 확인한 뒤에만 stage-2
   attribute 경로를 정리한다.

`custom:groups` 정리는 blanket deletion 이 아니다. stage 3 의 로그인/sync 는
`cognito:groups` 를 읽으므로 stale `custom:groups` 값이 권한을 다시 부여하지는
않지만, 갱신이 멈춘 역할 부여 속성을 운영 상황 없이 남기지 않는 것이 좋다.
`infra.cognito_saml.<name>.attribute_mapping` 의 `"custom:groups"` 제거와 해당
속성값 정리는 영향을 검토한 별도 변경으로 수행한다. email/name 같은 다른
속성이나 다른 애플리케이션이 쓰는 custom attribute 까지 전부 지우지 않는다.

## 단계별 롤아웃 — Cognito native → ADFS → AICM

Cognito 는 모든 단계에서 토큰 issuer 로 남습니다. 단계는 인증과 그룹 권한의 정본이 무엇인지로 구분합니다.

| 단계 | 인증 | 그룹/역할 정본 | AICM |
|---|---|---|---|
| 1 | Cognito native | Cognito pool 그룹(`cognito:groups`) | off |
| 2 | ADFS SAML through Cognito | 필요 시 SAML attribute(`custom:groups`) 사용 가능 | off |
| 3 | ADFS SAML through Cognito | Cognito pool 그룹(`cognito:groups`) | 선택적 on |

`infra.cognito_saml` 선언과 doctor의 `saml-idp` OK는 **프로비전된 구성 증거**입니다. 실제 사용자가 hosted UI에서 ADFS 로그인에 성공하고 토큰 claim과 팀/역할이 맞는지 확인하는 것은 별도의 운영 검증입니다.

### Stage 2 → 3 전제조건

1. EKS 대상이고 admin 콘솔이 내부망입니다(`network.admin_internal: true` 또는 `network.mode: private`). 이번 구현은 EKS 전용이며 공개 `dev` 환경은 정책상 off입니다.
2. 선택한 provider 이름이 `infra.cognito_saml` 의 키와 정확히 일치하고, 운영자가 그 provider가 의도한 pool/client에 연결됐는지 확인했습니다. doctor는 terraform output 의 기본 client 기준 수렴을 보고하며 실제 로그인 증명을 대신하지 않습니다.
3. 실제 테스트 사용자와 break-glass native 관리자 계정이 있고, 동일인의 기존 native/federated 계정 중복 여부를 확인했습니다. 자동 계정 linking이나 프로필 이관은 없습니다.
4. AICM이 관리할 pool 그룹 동기화가 완료됐고, 더 이상 사용하지 않는 SAML attribute 그룹 매핑과 stale `custom:groups` 값을 어떻게 정리할지 검토했습니다. stage-3 로그인/sync 는 `cognito:groups` 만 읽으므로 stale `custom:groups` 가 권한을 다시 부여하지는 않지만, 갱신이 멈춘 역할 부여 속성은 영향을 확인한 뒤 정리합니다.
5. 기존 Virtual Key, AICM 토큰 scope/CIDR/rate limit, scoped 토큰 회전 절차를 검토했습니다.

위 조건이 맞으면 `features.aicm_adfs_provider: <provider-key>` 를 선언합니다. render는 `AICM_API_ENABLED=true` 와 `COGNITO_FEDERATED_PROVIDER_NAME=<provider-key>` 를 admin-api에 내리고, off에서는 두 값을 `false`/빈 문자열로 명시해 stale env를 제거합니다. 런타임은 요청마다 AWS를 조회하지 않고 같은 조합을 다시 검증해, flag만 수동으로 켠 stale 설정이면 AICM만 fail-closed로 닫고 나머지 admin-api는 띄웁니다.

### Stage 3 → 2 rollback

1. 먼저 `features.aicm_adfs_provider` 를 비워 AICM을 끄고 배포한 뒤 scoped 토큰이 `/aicm/v1/admin/*`에서 닫혔는지 확인합니다.
2. ADFS provider 제거나 그룹 권한 정본 변경은 그 다음입니다. 선택된 provider는 AICM이 켜져 있는 동안 setup helper의 teardown이 파일 변경 없이 거부합니다.
3. stage-2 attribute-mode를 복원한다면 setup helper의 정합 세트(`groups_claim=custom:groups`, prefix/admin group)를 사용하고, 복원된 그룹 매핑을 실제 테스트 로그인으로 확인합니다.

기존 AICM-scoped `svc-` 토큰은 기능이 꺼져 있는 동안 `/aicm/v1/admin/*`에서 계속 거부됩니다. 기능을 다시 켜면 만료·폐기되지 않은 토큰은 다시 유효해질 수 있습니다. rollback 이 영구적인 자격 증명 무효화를 의미해야 하면 사람 관리자가 `DELETE /admin/service-tokens/{token_id}` 로 필요한 계보를 폐기하고, 재활성화 전에 남은 scoped 토큰 목록·scope·CIDR을 확인합니다.

`setup-adfs-sso.py setup`은 stage-2 attribute-mode용입니다. `features.aicm_adfs_provider`가 설정된 활성 구성에서는 `cognito:groups`를 `custom:groups`로 바꾸거나 권한 부트스트랩을 이관하지 않도록 파일 변경 없이 중단합니다.

### Capture 주의

`deploy capture`는 중첩한 `infra.cognito_saml` 맵을 자동 역변환하지 않으며, AICM env만 보고 `features.aicm_adfs_provider`를 추론하지 않습니다. 캡처 노트가 뜨면 SAML 선언을 수동 이관한 뒤 같은 provider 이름으로 selector를 복원하세요. 복원하지 않으면 채택 apply가 AICM을 끕니다.

## 제거

```bash
python3 deployment/scripts/setup-adfs-sso.py teardown --provider-name ssir-adfs
```

yaml 정리 후 안내되는 env terraform destroy 절차 실행 (managed overlay 는
'켜기'만 소유 — 삭제는 수동 terraform 절차라는 기존 계약과 동일).

## 검증 체크리스트

- [ ] `./deploy doctor` 의 `saml-idp` OK — IdP 등록 + 클라이언트 활성화 수렴
- [ ] hosted UI 에 SAML 버튼 표시 (admin-ui / gateway-cli 동일 화면)
- [ ] 테스트 사용자가 처음 웹 로그인한 뒤 Cognito 사용자 속성과 ID 토큰의 `custom:groups` 확인
- [ ] Sync Cognito 실행 전에 **Users/Teams**에서 팀과 역할 확인, 관리자 계정과 일반 계정을 각각 검증
- [ ] ADFS 그룹 변경 또는 제거 후 재로그인하여 갱신 및 권한 회수 확인
- [ ] `gateway-cli login`에서 별도로 VK 발급 확인
- [ ] 네이티브 비상 계정의 접근 확인
- [ ] stage 3 전환 후 기존 Virtual Key/CLI 로그인과 break-glass 관리자 접근 확인
- [ ] rollback/재활성화 계획에서 AICM-scoped 토큰의 폐기 또는 재사용 여부 결정
