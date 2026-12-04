# AICM 통합 가이드

**한국어** · [English](README.en.md) · [NDS 문서](../README.md)

[AICM OpenAPI 계약](aicm-v1-openapi.json)과 [클라이언트 계약](aicm-client-contract.json)이 실제 요청 및 응답 스키마의 기준입니다. API는 `AICM_API_ENABLED=true`이고 stage-3 활성 조건이 모두 유효한 환경에만 마운트됩니다. 내부 prod에서 통합을 검증하며, 공개 dev는 기능이 꺼진 상태를 확인하는 환경입니다.

## Stage-3 활성 조건과 운영 증명

### 테스트 브릿지 — `aicm_test_attribute_groups` (임시)

SAML attribute 모드(`groups_claim: custom:groups`) 환경에서 AICM 클라이언트의 API 테스트만 필요한 경우, `features.aicm_test_attribute_groups: true` 를 `aicm_adfs_provider` 와 함께 선언하면 stage-3 게이트의 `cognito:groups` 정본 검사만 완화된다. provider/issuer/pool/audience 검사는 그대로 강제되며 로그인 팀·역할 해석에는 영향이 없다. 이 모드에서는 AICM 의 권한 쓰기가 게이트웨이 권한 정본과 일관되지 않으므로 **읽기·예산 계약 테스트까지만** 유효하다. 정식 전환(pool 그룹 정본) 시 이 노브와 `AICM_TEST_ATTRIBUTE_GROUPS` env 는 제거 대상이다.


정식 활성 경로는 `gateway.yaml` 의 `features.aicm_adfs_provider: <provider-key>` 입니다. 값은 `infra.cognito_saml` 에 선언된 기존 ADFS/SAML provider 키와 정확히 일치해야 하며, native Cognito 단독 환경에서는 AICM을 켤 수 없습니다. 이번 첫 구현은 EKS 전용이고 내부 admin ingress가 필요하며, 공개 `dev` 환경은 정책상 off입니다. stage-3에서는 `cognito:groups` pool 그룹이 권한 정본입니다.

render는 admin-api env로 `AICM_API_ENABLED` 와 `COGNITO_FEDERATED_PROVIDER_NAME` 을 파생하고, 검증된 Cognito issuer 의 pool/region을 `COGNITO_USER_POOL_ID`/`COGNITO_REGION` 에 고정해 내립니다. off에서는 `false`/빈 문자열을 명시해 stale 값을 지웁니다. 런타임도 같은 조건을 한곳에서 판정합니다: provider 이름이 비어 있거나 native `COGNITO` 이거나, issuer가 두 공식 Cognito user-pool issuer 형식(`cognito-idp.<region>...` 또는 `issuer-cognito-idp.<region>...`)이 아니거나, endpoint region과 pool ID prefix가 다르거나, `COGNITO_USER_POOL_ID`/`COGNITO_REGION` 이 issuer와 다르거나, `OIDC_AUDIENCE` 가 비어 있거나, `OIDC_GROUPS_CLAIM` 이 `cognito:groups` 가 아니거나, `APP_ENV` 가 dev/development이면 미러 라우트·scoped 발급·integration 인증이 모두 fail-closed로 닫힙니다. 잘못 켠 flag는 나머지 admin-api를 내리지 않고 startup diagnostic 한 건을 남깁니다.

이 값들은 실제 로그인 증명이 아니며 provider 선택은 계정 linking을 수행하지 않습니다. 운영 게이트는 선택한 provider가 의도한 Cognito pool/client에 활성화됐는지, 실제 ADFS 세션이 성공하는지, break-glass native 관리자와 기존 Virtual Key/CLI 자격 증명이 유지되는지 별도로 확인해야 합니다. 동일인의 native/federated 계정 중복은 자동 병합 없이 운영자가 처리합니다. 요청 경로에는 AWS 조회가 추가되지 않습니다.

## 연결

- 기본 주소는 `https://<gateway-host>/aicm/v1`입니다. 계약에 포함된 기존 `/admin/...` 경로를 그 아래에서 사용합니다.
- 관리자는 [AICM 서비스 토큰 발급 절차](#aicm-서비스-토큰-발급)를 따릅니다. AICM은 미러 호출에 `Authorization: Bearer svc-...` 헤더를 사용합니다.
- 지원 scope는 `users:read`, `users:write`, `users:sync`, `budgets:read`, `budgets:write`, `models:read`, `tokens:read`, `tokens:rotate`입니다. 발급할 때 CIDR 및 요청 한도를 지정할 수 있습니다.
- AICM 토큰은 계약의 미러 경로에서 사용합니다. 일반 관리자 JWT와 범용 서비스 토큰은 각 인증 흐름에 맞는 별도의 주소를 사용합니다.
- 기능이 꺼져 있는 동안 기존 AICM-scoped 토큰은 계속 거부됩니다. 기능을 다시 켜면 만료·폐기되지 않은 토큰은 다시 유효해질 수 있으므로, rollback이 영구 무효화여야 하면 사람 관리자가 `DELETE /admin/service-tokens/{token_id}` 로 필요한 계보를 폐기하고 재활성화 전에 남은 scope/CIDR을 검토합니다.

### 네트워크 경로와 VPN 라우팅 — 수동 관리 (terraform 대상 아님)

AICM 서버(DSK Private Cloud VM, 예: `10.166.227.29`)는 DSK 프록시를 경유하지 않고 AWS와 **직접** 통신합니다. 이 경로가 성립하려면 AWS 측에 서버 대역으로의 리턴 라우트가 필요한데, 대상 리소스인 VPN 연결(`SSIR-PaloAlto-VPN`, `vpn-0127d5317079256ec`)과 VGW propagation은 **terraform 관리 범위 밖의 수동 운영 인프라**입니다. 따라서 라우팅은 terraform이 아니라 AWS CLI/콘솔로 수동 작업해야 하며, `./deploy apply`는 이 라우팅을 생성하지도 변경하지도 않습니다.

```bash
# static VPN 연결에 서버 prefix 라우트 추가 (수동, 1회)
aws ec2 create-vpn-connection-route \
  --vpn-connection-id vpn-0127d5317079256ec \
  --destination-cidr-block <aicm-server-ip>/32 --region ap-south-1
```

- 추가된 라우트는 VGW propagation으로 VPC 라우트 테이블에 자동 전파됩니다(`active` 확인 수 분 소요).
- 2026-12-02에 `10.166.227.29/32`를 이 방법으로 추가했습니다(DSK Security S/W팀 요청). VPN 연결이 재생성되면 이 라우트는 소실되므로 **재수동 추가가 필요**합니다.
- Palo Alto는 policy-based VPN이므로, AWS 측 라우팅과 별개로 DSK 측 터널의 encryption domain(proxy ID/traffic selector)에 해당 prefix가 포함돼 있어야 트래픽이 터널을 통과합니다 — DSK 측 책임 영역입니다.
- 라우팅과 별개로 ALB 보안 그룹 ingress(`gateway.yaml`의 `allowed_cidrs` — terraform/helm 관리)와 서비스 토큰의 `allowed_cidrs`(발급 시 지정)에도 서버 IP가 포함돼 있어야 합니다. 세 가지가 모두 맞아야 연결이 성립합니다.

## AICM 서비스 토큰 발급

AICM 활성 조건을 충족한 내부 환경에서 진행합니다. `ADMIN_API_URL`에는 해당 환경의 Admin API 기본 주소를, `ADMIN_JWT`에는 로그인한 사람 관리자의 JWT를 설정합니다. 발급 요청은 `POST /admin/service-tokens`로 보냅니다.

### ADMIN_JWT 획득

**브라우저 추출 — 모든 관리자(SAML 포함)에 유일하게 되는 경로입니다.** Admin UI에 로그인한 뒤 개발자 도구(F12) → Application → Cookies에서 `admin_jwt` 쿠키 값을 복사해 셸 변수에 넣습니다.

```bash
export ADMIN_JWT='<복사한 쿠키 값>'
```

SAML 페더레이션 관리자는 Cognito 비밀번호가 없어 API로 토큰을 받을 수 없으므로 이 경로만 가능합니다.

**Cognito CLI — 네이티브 Cognito 계정(비밀번호를 직접 설정한 계정)만 가능합니다.**

```bash
aws cognito-idp initiate-auth \
  --auth-flow USER_PASSWORD_AUTH \
  --client-id <app-client-id> \
  --auth-parameters USERNAME=<이메일>,PASSWORD=<암호> \
  --query 'AuthenticationResult.IdToken' --output text
```

주의:

- JWT는 **12시간**이면 만료됩니다(이 배포의 Cognito id_token_validity). 발급 직전에 획득하고, 만료되면 재로그인 후 다시 복사합니다. 서비스 토큰 자체는 장기 자격증명이라 JWT는 발급 순간에만 필요합니다.
- JWT는 관리자 세션 그 자체이므로 파일·셸 히스토리에 남기지 않습니다. 작업 후 브라우저에서 로그아웃하면 세션과 함께 무력화됩니다.

아래 예시는 모델 조회 전용 토큰을 30일 동안 발급합니다. `scopes`에는 AICM이 호출할 API에 필요한 권한을 하나 이상 지정합니다. `192.0.2.10/32`는 문서용 예시이므로 Admin API가 확인하는 AICM 호출 출발지 CIDR로 바꿉니다. `allowed_cidrs`를 생략하거나 빈 배열로 두면 이 토큰에 IP 제한이 적용되지 않습니다. `expiry_days`는 1~365일로 지정할 수 있으며 기본값은 90일입니다. 쓰기 요청 한도를 조정할 때는 `rate_limit_per_min`을 추가합니다.

```bash
response_file="$(mktemp)"
curl --fail --silent --show-error --request POST \
  --header "Authorization: Bearer ${ADMIN_JWT}" \
  --header 'Content-Type: application/json' \
  --output "$response_file" \
  --data-binary @- "${ADMIN_API_URL%/}/admin/service-tokens" <<'JSON'
{
  "name": "aicm-model-read",
  "expiry_days": 30,
  "scopes": ["models:read"],
  "allowed_cidrs": ["192.0.2.10/32"]
}
JSON
```

1. 응답에서 `integration`이 `aicm`인지 확인하고 `scopes`, `allowed_cidrs`, `expires_at`을 검토합니다. `id`는 토큰을 식별하거나 폐기할 때 사용합니다.
2. 응답의 `token`에 한 번 표시되는 `svc-` 원문을 승인된 비밀 저장소에 저장한 뒤 임시 응답 파일을 삭제합니다.
3. 허용한 출발지에서 비밀 저장소의 토큰을 `AICM_SERVICE_TOKEN`으로 읽어 아래 조회를 실행합니다. 성공하면 HTTP `200`과 모델 목록이 반환됩니다.

```bash
curl --fail --silent --show-error \
  --header "Authorization: Bearer ${AICM_SERVICE_TOKEN}" \
  "${ADMIN_API_URL%/}/aicm/v1/admin/models"
```

발급에서 `403`이 반환되면 사람 관리자 권한과 AICM 활성 상태를 확인합니다. 조회에서 `403`이 반환되면 토큰에 `models:read`가 있는지와 출발지 IP가 발급 시 지정한 CIDR에 포함되는지 확인합니다.

## 정책과 예산

- 앱·모델 허용 목록의 빈 배열은 전체 허용입니다. 금액은 소수점 네 자리까지 지원합니다.
- 팀 예산을 `unlimited`로 선언하면 계약에 정의된 최대 금액을 저장합니다. 일반 한도는 팀의 실제 예산값을 지정합니다.
- `PUT /admin/budgets/spent`는 누적 사용액을 절대값으로 설정합니다. App-group은 `claude-code`와 `cowork`에 1:1로 적용되며 앱별 한도와 그룹 한도 중 작은 값이 유효합니다. 0은 해당 앱 차단이며, 삭제하면 독립적인 앱별 한도가 다시 적용됩니다.
- 관리자·서비스 계정·시스템 사용자는 통합 주체의 변경으로부터 보호됩니다. 보호 대상이 포함된 사용자 예산 배치는 전체가 거부되며 감사 기록에 남습니다.

## 사용자 등록과 팀 배정 순서

사용자 예산 쓰기는 팀에 속한 사용자를 대상으로 합니다. 사용자 총액, 앱별 예산, app-group 예산의 `PUT`을 호출하기 전에 사용자를 gateway에 등록하고 팀 배정이 완료됐는지 확인하십시오.

1. 사용자를 올바른 Cognito 팀 그룹에 넣거나, SAML/ADFS 그룹 클레임이 매핑된 팀 그룹을 전달하는지 확인합니다.
2. `POST /admin/users/sync-cognito/user/{username}`을 호출해 gateway 사용자를 등록하거나 갱신합니다. 여러 사용자를 맞출 때는 그룹/전체 동기화를 사용합니다.
3. 응답 또는 사용자 조회의 gateway `user_id`를 사용하고, 첫 예산 쓰기 전에 `GET /admin/users?email=<gateway-email>`에서 `team_id`가 null이 아닌지 확인합니다.

팀이 없는 사용자에게 app-group `PUT`을 보내면 403 `user_not_in_team`으로 거부되고 group-budget 행은 저장되지 않으며 예산 캐시 무효화도 예약되지 않습니다. 그룹/팀 매핑을 고친 뒤 동기화를 다시 실행하고 나서 예산 쓰기를 재시도하십시오.

## Rollback — stage 3 → 2

AICM을 끄는 순서가 먼저입니다. `features.aicm_adfs_provider` 를 비우고 배포해 scoped access가 닫혔는지 확인한 뒤에만 ADFS provider 제거나 그룹 권한 정본 변경을 진행합니다. 선택된 provider는 AICM이 켜져 있는 동안 teardown helper가 파일 변경 없이 거부합니다. stage-2로 되돌리면 복원된 `custom:groups` 매핑과 실제 테스트 로그인을 다시 확인합니다.

## 오류, 재시도와 운영

- `401`은 자격 증명 상태를 점검한 뒤 한 번 재시도합니다.
- `408`, `429`, `5xx`는 지수 백오프를 사용해 최대 세 번 시도합니다. `429`에서는 `Retry-After`도 확인합니다.
- `POST /admin/service-tokens/rotate`는 자동 재시도를 하지 않습니다. 발급·회전 후에는 토큰 원문을 승인된 비밀 저장소에서 관리합니다.
- 요청에 `x-request-id`를 전달합니다. 전체 Cognito 동기화는 오래 걸릴 수 있으며 백엔드에서 동시 실행을 제한합니다. 현재 오류 형식과 사례는 [영문 계약 안내](README.en.md)를 참고합니다.
