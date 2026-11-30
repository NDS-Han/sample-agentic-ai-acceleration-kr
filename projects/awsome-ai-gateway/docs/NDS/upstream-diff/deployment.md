# 배포·AWS 인프라·환경 수명주기

**한국어** · [English](deployment.en.md) · [비교 목차](README.md)

변경 범위는 기존 Terraform·Helm·Compose 위에 추가된 선언적 운영과 AWS 배포 안전장치입니다. 실제 계정·호스트·비밀 값은 각 환경의 관리 기록을 사용합니다.

## 선언형 설치와 기존 환경 편입

- **기존** — 기준에는 Terraform, Helm, Compose와 개별 설치 스크립트가 있었습니다.
- **문제점** — 동일한 설정이 여러 파일과 수동 콘솔 조작에 분산됐고, 기존 환경을 편입할 때 어떤 값과 리소스를 유지할지 알기 어려웠습니다.
- **해결** — `gateway.yaml`을 입력으로 `./deploy`의 init/configure, validate/render, bootstrap, apply와 plan, doctor, teardown을 사용합니다. `doctor --capture`로 기존 상태의 선언 초안을 만들고 미확인·보존 항목과 소유권을 검토합니다. Compose는 env·Caddy, ECS는 tfvars·Fargate, EKS는 Helm values·관리형 Terraform overlay를 생성합니다.

변경 근거 `5faffc30` · `9664a2c3` · [deploy CLI](../deploy/cli.py) · [schema (KO)](../install/gateway-yaml.md) · [schema (EN)](../install/gateway-yaml.en.md)

## 업데이트·롤백·teardown 범위

- **기존** — 기준 스크립트가 초기 설치와 릴리스 변경을 실행했습니다.
- **문제점** — 노드 플랫폼과 애플리케이션을 함께 바꾸면 장애의 변경 단위를 좁히기 어렵습니다. 기존 VPC·클러스터·볼륨에 손대는 teardown은 소유권에 따라 영향이 달라집니다.
- **해결** — EKS `upgrade eks`는 한 minor씩 계획하며 context, plan 범위, add-on, 워크로드를 검증합니다. 앱 변경은 이미지 태그와 Helm·ECS 배포를 확인하고 롤백 전 DB 호환성을 봅니다. Compose 백업은 호스트 밖에 두고 볼륨 삭제 옵션을 검토합니다. AWS 관리형 리소스는 state·소유권·보존 범위를 계획 단계에서 확인합니다.

변경 근거 `81f8d8c6` · `7149956d` · [upgrade (KO)](../op-guide/runbooks/upgrade-eks-cluster.md) · [upgrade (EN)](../op-guide/runbooks/upgrade-eks-cluster.en.md)

## 인입·DNS·ACM과 사설 경로 smoke

- **기존** — 기준의 환경별 인입과 TLS 설정을 사용했습니다.
- **문제점** — 도메인, 인증서, Cognito callback을 따로 수정하면 불일치할 수 있습니다. Bedrock DNS 응답이 사설 주소라도 다른 네트워크의 주소일 수 있어 private 대역 판정만으로는 연결성을 입증할 수 없었습니다.
- **해결** — Route 53·ACM 연결이 인증서 검증·호스트·callback을 구성합니다. 내부 admin ingress의 annotation 우선순위를 보강했습니다. Bedrock DNS smoke는 응답 IPv4가 실제 VPC의 기본·보조 CIDR에 속하는지 검사하며 CIDR 증거가 없으면 불확실로 표시합니다. 개발자는 혼합·다른 사설 대역의 fixtures를 사용합니다.

변경 근거 `535684f6` · `6e8d2417` · `384b0a42` · [smoke script](../../../deployment/scripts/smoke-test.sh) · [smoke tests](../../../deployment/scripts/tests/test_smoke_test.py)

## Cognito Managed Login, ADFS 선언과 drift

- **기존** — 기준 Cognito 로그인은 user pool과 앱 클라이언트를 사용했습니다.
- **문제점** — Hosted UI 브랜딩, SAML metadata와 provider details를 수동 조작하면 다음 Terraform과 차이가 반복될 수 있습니다. callback 변경도 진행 중인 로그인에 영향을 줍니다.
- **해결** — Managed Login 브랜딩과 ADFS provider를 환경 선언에 넣고, capture와 plan에서 기존 설정과 선언의 차이를 점검합니다. SAML provider details를 Terraform에서 관리하고 IdP 추가 전 audience·ACS·속성 쓰기와 비상 로그인 경로를 검증합니다.

변경 근거 `963e536b` · `399c0458` · `85f608a9` · `6d382cd4` · [Cognito module](../../../deployment/terraform/modules/cognito) · [identity (KO)](identity.md) · [identity (EN)](identity.en.md)

## 용량 밴드, DB pool과 HPA

- **기존** — 기준에는 EKS·ECS 배포와 DB·Redis 자원이 있었습니다.
- **문제점** — 모든 서비스가 동일한 pool 크기를 상속하거나 pod 수만 늘면 Aurora 연결, Redis 접속과 Bedrock executor가 병목이 될 수 있습니다.
- **해결** — 사용자 규모별 초기 pod·task 밴드와 `deploy.sizing`의 서비스별 pool 설정을 배선합니다. 게이트웨이·admin-api·스케줄러·비용·알림 워커의 연결 상한과 replica 수를 함께 산정합니다. EKS는 Bedrock executor inflight 선택 지표를 HPA에 연결할 수 있습니다. 실측 지연·포화·pool 오류로 밴드를 조정합니다.

변경 근거 `a23e3932` · `92d64e0a` · `d340c221` · `3627db0b` · `b531f47e` · [sizing code](../deploy/tiers.py) · [load-test runbook (KO)](../op-guide/loadtest.md) · [load-test runbook (EN)](../op-guide/loadtest.en.md)

## 선택 기능과 릴리스 검증

- **기존** — 기준의 옵션 기능은 환경마다 수동 입력과 별도 리소스가 필요했습니다.
- **문제점** — UI 플래그만 켜면 AgentCore·Firehose·Slack·Lambda가 준비되지 않은 상태를 운영자가 오판할 수 있습니다. AWS 호출이나 인증에 기대는 테스트는 오프라인에서 같은 결과를 재현하기 어려웠습니다.
- **해결** — 웹 검색, BI Insight, 가격 Lambda, 본문 로깅, 인프라·비즈니스 알림을 각각 선언·배선합니다. render/doctor에서 전제와 실제 리소스를 확인하고, 배포 테스트는 격리된 fixtures에서 렌더·종료·검증을 재현합니다. Helm 오프라인 렌더의 테스트 예외는 실제 프로비저닝의 플랫폼 가드와 분리됩니다.

변경 근거 `01b4b8d3` · `3e036db6` · `0d2ecad7` · `85032653` · `da535d42` · [deploy fixtures](../deploy/tests) · [AWS operations (KO)](../op-guide/aws-infrastructure-operations.md) · [AWS operations (EN)](../op-guide/aws-infrastructure-operations.en.md)

## AWS 사설 연결과 워크로드 IAM

- **기존** — 기준은 VPC, 데이터 스토어와 컨테이너 배포의 기본 네트워크·IAM을 구성했습니다.
- **문제점** — Bedrock·STS 호출이 인터넷 egress 경로에 의존하거나 한 권한을 여러 워크로드에서 공유하면 리전별 장애·권한 원인을 좁히기 어렵습니다. 인입의 public/private 구분만으로 공급자 호출 경로가 확인되지는 않습니다.
- **해결** — VPC endpoint와 사설 DNS 구성을 추가하고 AWS 역할을 호출 계정·워크로드에 연결합니다. 운영자는 endpoint 정책, security group, workload role과 리전별 서비스 가용성을 확인합니다. 인입, Aurora/Valkey 연결과 provider egress는 각각 다른 점검 항목입니다.

변경 근거 `0514911c` · `17cb9f80` · [VPC module](../../../deployment/terraform/modules/vpc) · [IRSA module](../../../deployment/terraform/modules/irsa)

## Aurora 버전과 환경 소유권

- **기존** — 기준의 Terraform Aurora 모듈이 엔진과 파라미터 그룹을 관리했습니다.
- **문제점** — AWS 자동 마이너 패치 뒤에 선언의 고정 버전과 실제 상태가 달라져 반복 drift가 생길 수 있었습니다. 신규 설치가 쓰는 기본 major와 기존 배포용 파라미터 그룹 family도 다를 수 있습니다.
- **해결** — AWS의 엔진 관리와 필요한 경우의 명시 버전 선언을 모두 지원합니다. 새 환경의 parameter group family 도출과 기존 환경의 고정값 경로를 구분합니다. 업데이트 시 실제 엔진과 family, 계획의 교체 여부와 스냅샷을 확인합니다.

변경 근거 `60e0c35d` · `880936cc` · `0a53d5af` · `27e8e4f6` · [Aurora module](../../../deployment/terraform/modules/aurora-postgresql)
