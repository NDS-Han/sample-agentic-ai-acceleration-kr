# SAML 이메일 자동 검증 (Inbound Federation)

EKS 배포에서 신뢰하는 SAML IdP로 로그인한 사용자의 이메일을 Cognito가
검증된 것으로 자동 처리하는 기능입니다. AD FS 측 작업은 전혀 필요 없고,
전부 AWS 내부에서 동작합니다.

## 왜 필요한가

Cognito는 SAML federation으로 들어온 사용자의 `email_verified`를 기본적으로
`false`로 둡니다. 심지어 `email` 매핑만 있고 `email_verified` 매핑이 없으면
**로그인할 때마다 false로 리셋**되므로, 콘솔/API로 수동 수정해도 다음 로그인에
풀려버립니다.

검증 상태가 필요한 이유:

- admin-ui가 미인증 이메일 배지를 표시하지 않음
- `oidc.admin_emails` 기반 역할 매칭은 검증된 이메일만 신뢰한다는 전제를 충족
- 디렉터리(AD)가 관리하는 이메일이라는 신뢰를 시스템상으로 표현

### 왜 Lambda인가 — 다른 방법 검토 결과

| 방법 | 가능 여부 |
|---|---|
| Cognito 속성 매핑만으로 | **불가** — 매핑은 assertion 클레임 값을 복사할 뿐 상수 `"true"`를 만들 수 없음 |
| Cognito 설정/콘솔/API 수동 변경 | **무의미** — 다음 SAML 로그인에 false로 리셋됨 |
| AD FS 정적 클레임(`=> issue(Value="true")`) | 가능하지만 AD 팀 변경 작업 필요 |
| `identities` 의 `primary:"true"` 활용 | 불가 — Cognito가 federation 후에 생성하는 내부 값이라 매핑 소스가 될 수 없음 |
| **Inbound Federation Lambda** | **가능 — AD FS 작업 0, AWS 내부에서 완결** |

## 동작 구조

```
사용자 SAML 로그인
  → AD FS assertion 검증 (Cognito)
  → InboundFederation Lambda 트리거 호출
      · 신뢰하는 IdP·풀·리전 일치 확인 (아니면 원본 그대로 반환)
      · 디렉터리 Mail 클레임의 이메일 형식 검증
      · 중복 이메일 제외 목록 확인
      · 유효하면 합성 클레임 주입: urn:awsome-ai-gateway:cognito:email-verified = "true"
  → Cognito 속성 매핑 적용: email_verified ← 합성 클레임
  → 프로필의 email_verified = true 저장, 이후 로그인에서도 유지
```

원본 assertion 속성은 그대로 통과시키므로 `custom:groups` 등 기존 매핑은
영향을 받지 않습니다.

### 중복 이메일 제외

같은 이메일 주소가 여러 Cognito 프로필(예: 네이티브 계정 + 페더레이션 계정)에
있으면, 계정 혼동을 막기 위해 그 주소는 자동 검증 대상에서 제외합니다.
제외 목록은 **배포 시점에** 풀을 스캔해 갱신되며 apply 출력에 개수가 표시됩니다
(`중복 주소 N개 제외`). 중복을 정리한 뒤 다시 배포하면 제외가 해제됩니다.

## 설정

`deployment/gateway.yaml`:

```yaml
infra:
  cognito_saml_trusted_email_provider: SSIR-SAML   # infra.cognito_saml 에 선언된 IdP 이름
```

- `./deploy apply` 시 자동으로: tfvars 에 `email_verified` 매핑 주입 →
  CloudFormation 스택으로 Lambda 생성 → User Pool 에 트리거 연결
- **해제**: 값을 `""`로 바꾸고 apply — 트리거 연결만 제거됩니다
  (이미 검증된 프로필의 저장값은 바뀌지 않습니다)
- 값이 없으면 아무것도 생성하지 않습니다 (기본 비활성)

## 리소스 위치

| 항목 | 위치 |
|---|---|
| Lambda 함수 | `gateway-saml-email-<user-pool-id>` (유저풀과 같은 리전, python3.12, 타임아웃 3s) |
| CloudFormation 스택 | 함수와 같은 이름 — 함수·IAM role·invoke 권한 관리 |
| 핸들러 소스 원본 | `docs/NDS/deploy/saml_email_handler.py` — apply 시 템플릿에 인라인 임베딩 |
| 배포 로직 | `docs/NDS/deploy/saml_email.py` (`eks_apply` 의 `saml_email.reconcile`) |

코드를 수정하면 `./deploy apply`로만 반영됩니다. 콘솔에서 수동 수정하면
다음 apply 시 덮어씌워집니다.

## 운영

### 점검

- `./deploy doctor` 의 `saml-email-verify` 항목이 트리거 연결과
  `email_verified` 매핑 수렴을 읽기 전용으로 확인합니다
- `./deploy doctor --capture` 는 이 키를 자동 역변환하지 못합니다 — 캡처본을
  `gateway.yaml` 에 채택하기 전 **수동으로 선언을 복원**해야 합니다. 빠진 채
  채택하면 다음 apply 가 `email_verified` 매핑을 벗겨 검증이 풀립니다
  (capture 가 경고 노트를 출력합니다)

### 실패 영향 — 크리티컬 패스

이 Lambda는 **모든 SAML 로그인의 경로** 위에 있습니다. Lambda 자체가 실패하면
(예: 삭제·권한 제거) SAML 로그인 전체가 실패합니다. 네이티브 Cognito 사용자
로그인에는 영향이 없습니다. 핸들러는 의존성·AWS API 호출이 없는 단순 로직이라
실패 지점은 사실상 Lambda 플랫폼 자체뿐입니다.

### 알려진 제한

- 현재 IAM role 에 CloudWatch Logs 권한이 없어 함수 로그가 남지 않습니다.
  문제 발생 시 `email_verified` 결과값과 doctor 체크로 상태를 판단하세요
- 검증 주입은 로그인 시점에만 동작합니다 — 이미 로그인한 사용자의 세션에는
  다음 로그인까지 반영되지 않습니다

### 검증 절차 (배포/변경 후)

1. SAML로 로그인 (신규·기존 사용자 모두 트리거가 동작)
2. Cognito 프로필 확인:
   `aws cognito-idp admin-get-user --user-pool-id <pool> --username <user>` —
   `email_verified = true` 여부
3. admin-ui 사용자 상세에서 미인증 배지가 없는지 확인
