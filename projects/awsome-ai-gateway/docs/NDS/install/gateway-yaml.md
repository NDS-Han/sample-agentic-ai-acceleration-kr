# gateway.yaml 설정 설명서

**한국어** · [English](gateway-yaml.en.md)

`deployment/gateway.yaml` 은 배포의 **유일한 설정 원본**입니다. 이 파일을 고치고
`./deploy apply`(plan 미리보기 → 확인 → 적용)를 실행하는 것이 모든 변경의
표준 경로입니다. 직접 편집 대신 `./deploy configure` 로 현재 값을 기본값으로
항목을 하나씩 확인하며 바꿀 수도 있습니다.

스키마는 **엄격**합니다 — 목록에 없는 키(오타 포함)는 오류이며, bool 플래그는
`true`/`false` 만 받습니다(인용된 `"false"` 문자열은 거부). 오타가 기본값으로
조용히 적용되는 사고(예: `allowed_cidrs` 오타로 방화벽이 열림)를 막기 위해서입니다.

## 전체 구조

```yaml
version: 1                    # 스키마 버전 — 1 고정
env: my-gw                    # 환경 이름 (소문자·숫자·하이픈)

aws:
  region: ap-northeast-2      # Bedrock·배포 리전
  account_id: "123456789012"  # ecs/eks 에서 필요할 수 있음
  # allowed_roles: []         # CLI(STS 경로) VK 발급의 IAM role 허용 목록 —
                              # helm 의 aws.allowedIamRoles 와 같은 의미.
                              # 비우면 compose 에서 CLI 로그인이 전량 403.

deploy:
  target: compose             # compose | ecs | eks
  size_tier: t0               # t0 | t1 | t2 | t3 — compose 는 t0 고정
  capacity_tier: ""           # ecs/eks 전용 — 사용자 수 밴드:
                              # "500" | "1000" | "3000" | "6000" | "6000+"
                              # (문자열 — 따옴표 필수)
  sizing: {}                  # 밴드/프리셋 위의 개별 키 override (선택)
  tfstate_bucket: ""          # ecs/eks: terraform state S3 bucket
  tfstate_table: ""           # ecs/eks: lock DynamoDB table (권장)
  release: llm-gateway        # eks 전용 — helm release 이름
  namespace: llm-gateway      # eks 전용 — k8s namespace
  tf_env_dir: ""              # eks 전용 — 이 배포의 인프라를 소유한 terraform env
                              # 디렉토리 (비우면 deployment/terraform/environments/
                              # llm-gateway-<env>)

network:
  mode: public                # public | private
  allowed_cidrs: ["1.2.3.0/24"]
  admin_internal: false       # eks 전용 — admin(admin-ui/api) Ingress만 internal ALB로
  ports:                      # compose 전용 — caddy 바인드 호스트 포트(유일 인입점)
    gateway: 8000             # domain 없을 때 gateway-proxy (기본 8000)
    admin_api: 8080           # domain 없을 때 admin-api (기본 8080)
    admin_ui: 3000            # domain 없을 때 admin-ui (기본 3000)
    # http: 80 / https: 443   # domain 부착 시 바인드 포트

domain:
  mode: none                  # none | route53-acm | selfsigned-temp(eks) | cloudfront-temp(미구현)
  name: example.com           # route53-acm 일 때 필수
  zone_id: Z123...            # Route53 hosted zone — 있으면 인증서 발급·DNS 검증·
                              # host 레코드·Cognito 콜백까지 자동 (eks/ecs 공통).
                              # 비우면 인증서·레코드는 수동 ([domain.md](domain.md) §2-1)
  # hosts:                    # eks 전용 — 파생 네이밍 대신 쓸 실제 호스트.
  #   gateway: gateway-dev.example.com   # capture 가 기존 호스트 보존용으로 기록.
  #   admin_ui: admin-dev.example.com    # 일부만 선언하면 나머지는 파생값 —
  #   admin_api: admin-api-dev.example.com  # 의도가 아니면 세 키 모두 명시.

features:
  notifications:
    provider: mock            # mock | smtp | ses | internal_api
    smtp_host: ""
    smtp_port: 587
    smtp_from: ""
    ses_from: ""
    sender_name: ""           # 발신자 표시명 — 비우면 "LLM Gateway"
    internal_api_url: ""      # provider=internal_api 일 때 필수 — 사내 메일 API URL
    internal_api_from: ""     # internal_api 발신 주소 — 비우면 차트 기본
    smtp_credentials_secret: ""  # eks 전용 — SMTP 인증 Secret 이름(credentialsSecretName)
  alerting:                 # 인프라 헬스 알림 — eks/ecs 전용 (상세: observability.md)
    enabled: false          # SNS topic + Aurora/ElastiCache CloudWatch alarms + RDS event sub
    emails: []              # SNS email 구독 — apply 후 수신자 confirm 필요(자동화 불가). enabled 필수
    log_shipping: false     # eks 전용 — Fargate stdout/stderr → CloudWatch Logs 라우터
  business_alerts:         # notification-worker 비용 정확성 알림 — eks/ecs/compose
    enabled: false
    reconciliation_mismatch: false
    dead_letter_growth: false
    pricing_missing: false
    slack: false
  bi_insight: false
  pricing_lambda: false
  web_search: false
  body_logging: false
  observability: false        # OTel/Prometheus/Grafana (compose 전용 스위치)
  dev_login: false            # oidc 와 공존하는 개발자 로그인 — true 면 adminUi/adminApi 양쪽에 DEV_LOGIN_ENABLED=true 유지
  service_keys: false         # 서비스 계정(에이전트) 장기키 발급 — 기본 꺼짐. true 로 켜야 표지·발급 허용
  aicm_adfs_provider: ""      # AICM stage-3 opt-in — 비우면 off. nonblank 면 infra.cognito_saml 의 기존 SAML provider 키와 정확히 일치해야 함

observability:                # eks 전용 — 클러스터 내 Alertmanager (상세: observability.md §10)
  alerting:
    enabled: false            # 기본 꺼짐 — 파드·전달 리소스 없음(게이트웨이 PrometheusRule 만 설치)
    slack_secret_name: ""     # 비우면 alertmanager-slack-<env> (ns observability, key api_url)
images:
  registry: ""                # 외부 레지스트리 — 비우면 ecs 가 ECR repo 자동 생성 (eks 는 필수)
  tag: ""                     # 기본 이미지 태그 — ecs/eks 는 tag 또는 tags 중 하나 필수 (명시적 핀)
  # tags:                     # eks 전용 — 서비스별 핀 (tag 위에 개별 키를 덮는다)
  #   gatewayProxy: "1.0.87-us19"   # 허용 키: gatewayProxy adminApi adminUi scheduler
  #   adminApi: "1.0.71-us19"       #            notificationWorker costRecorderWorker migration
  #   migration: "1.0.54-us19"      # migration 은 단일 tag 로는 안 바뀜 — 여기서만 핀

branding:
  name: "농심 AI Gateway"     # admin-ui 사이드바·탭 제목 (생략 시 AWSome AI Gateway)
  managed_login: false        # Cognito Managed Login 로그인 화면 (ecs/eks, Essentials 요금제)

clients:
  models_profile: global      # global (권장) | regional

oidc:                          # 비워두면 OIDC 비활성(dev-login)
  issuer_url: ""
  audience: ""
  client_id: ""
  authorize_url: ""
  token_url: ""
  provider_name: oidc:cognito
  required_group: ""
  client_secret: ""           # Cognito confidential client — 있으면 HTTP Basic 토큰 교환
  vk_ttl_hours: 0            # VK 수명(시간) — 0이면 기본 1시간
  # ── AD/SAML 연동 시에만 쓰는 키 — 상세는 [ad-sync.md](../guides/identity/ad-sync.md)
  # groups_claim: custom:groups      # 그룹을 담은 JWT 클레임 — 비우면 provider_name 에서 유추
  # group_prefix: SSIR_              # '<prefix><dept>_<team>' 파싱 — 비우면 차트 기본 Claude_
  # reject_unmatched_groups: true    # prefix 매칭 실패 시 로그인 거부 (false면 기본 팀)
  # admin_groups: [SSIR_Admins]      # ADMIN 역할 정확일치 그룹
  # admin_emails: [boss@corp.com]    # ADMIN 역할 이메일 경로

infra:                         # 신규 설치 인프라 입력 — `deploy bootstrap` wizard 가 기록
                               # (ecs/eks 전용, compose 무시, 기존 배포 온보딩엔 미사용)
  azs: []                      # 배포할 가용영역 — 2개 이상 (DB/Cache subnet group 요건)
  vpc_cidr: ""                 # 비우면 backend 기본 (eks 10.30/16, ecs 10.40/16)
  cognito_domain_suffix: ""    # 비우면 <region-code>-auth-<account> (예: apne2-auth-123…)
  cognito_groups: []           # 'Claude_<team>' / 'Claude_<dept>_<team>' — ClaudeAdmin 자동 포함
  cognito_saml: {}             # ecs/eks Cognito SAML IdP 선언 (adfs-sso.md)
  bedrock_allowed_model_arns: []  # 비우면 backend 기본 — 명시 시 models_profile 매핑을 덮어씀
  db: {}                       # ecs 전용 — Aurora override (아래 'infra.*' 표)
  cache: {}                    # ecs 전용 — ElastiCache override (아래 'infra.*' 표)
```

## 항목별 상세

### `aws`

| 키 | 의미 |
|---|---|
| `region` | Bedrock·배포 리전 |
| `account_id` | tfstate 추론·ECR 레지스트리 추론에 사용 |
| `allowed_roles` | CLI(STS 경로) Virtual Key 발급의 **IAM role 허용 목록** — helm 의 `aws.allowedIamRoles`와 같은 의미. gateway-cli 가 자격증명으로 AssumeRole 할 수 있는 role ARN 리스트. **비우면 compose 배포에서 CLI 로그인이 fail-closed 로 전량 403** — compose 에서는 명시하세요. eks/ecs 는 env values·task role 이 공급 |

### `deploy.target` / `deploy.size_tier`

허용 조합만 됩니다:

| target | 가능한 tier | 비고 |
|---|---|---|
| compose | t0 만 (단일 호스트) | **최저 티어로만 배포 가능** — 테스트·평가용. `capacity_tier`/`sizing` 선언 시 에러 |
| ecs | t1, t2 | |
| eks | t2, t3 | size_tier 는 eks 에서 **문서용** — 실제 크기는 아래 capacity_tier/sizing |

### 용량 결정 — 세 층 우선순위

```
size_tier 프리셋  <  deploy.capacity_tier(사용자 수 밴드)  <  deploy.sizing(개별 키)
        가장 구체적인 선언이 이깁니다 — sizing 의 명시 키가 항상 최종 승자
```

### `deploy.capacity_tier` — 사용자 수 밴드 (ecs·eks)

예상 사용자 수 하나로 게이트웨이 복제본 수를 정합니다 — 직접 replica 수를
계산할 필요가 없습니다:

```yaml
deploy:
  target: eks
  size_tier: t3
  capacity_tier: "3000"     # 문자열 — 따옴표 필수
```

| 밴드 | 대상 사용자 | eks → pod min/max | ecs → task desired/max | redis.poolSize(eks) |
|---|---|---|---|---|
| `"500"` | ~500명 | 1 / 3 | 1 / 3 | 150 |
| `"1000"` | ~1,000명 | 2 / 5 | 2 / 5 | 150 |
| `"3000"` | ~3,000명 | 3 / 6 | 3 / 6 | 150 |
| `"6000"` | ~6,000명 | 4 / 8 | 4 / 8 | 150 |
| `"6000+"` | ~10,000명+ | 6 / 15 | 6 / 15 | 150 |

**밴드 산식** (Claude Code형 인터랙티브 기준 — `tiers.py` 주석 참조):

- 동시 스트림 ≈ 사용자 × 0.075 (활성률 25% × 스트림밀도 0.3/활성자)
- 필요 pods/tasks ≈ 스트림 ÷ 180 (256 슬롯/pod × 안전율 0.7 — 슬롯은
  `BEDROCK_THREAD_POOL_SIZE` 128 × WORKERS 2)
- RAG·배치 자동화 비중이 크면 밀도가 ~3배 → **한 밴드 위**로 잡으세요
- `"6000+"`부터는 ElastiCache 노드 타입도 함께 검토 (ops/CPU 한계)

주의:

- **eks**: 밴드가 `gatewayProxy.autoscaling.enabled=true`를 강제하고
  min/max 를 렌더합니다. 미선언 + sizing 도 없으면 autoscaling 키를 방출하지
  않아 env values 의 HPA 가 그대로 유지됩니다.
- **ecs**: 밴드는 gateway-proxy 의 `desired_count`/`max_count` 에만 전개됩니다
  (admin-api·워커는 tier 프리셋 유지). redis.pool_size 는 ecs 에 적용되지
  않습니다 — taskdef 가 module 기본값 150을 고정 사용.
- **compose**: 선언 자체가 에러 — 단일 호스트라 전사할 복제본 축이 없습니다.
- eks 의 Redis 커넥션 예산 검사(`pool_size × WORKERS 2 × max_replicas` >
  30,000 → 에러)와 ecs 의 Aurora 예산 검사 모두 **밴드 병합 실효값**으로
  계산됩니다.

### `deploy.sizing` — 개별 키 override

밴드/프리셋 위에 명시한 키만 덮어씁니다:

```yaml
# eks
deploy:
  sizing:
    gateway-proxy:
      min_replicas: 4          # → gatewayProxy.autoscaling.minReplicas
      max_replicas: 10         # → gatewayProxy.autoscaling.maxReplicas
      bedrock_thread_pool_size: 192   # → gatewayProxy.env.BEDROCK_THREAD_POOL_SIZE
      db_pool_size: 5          # → gatewayProxy.db.poolSize (프로세스당)
      db_max_overflow: 5       # → gatewayProxy.db.maxOverflow
      db_pool_recycle: 1500    # → gatewayProxy.db.poolRecycle (60..1799, RDS Proxy idle 1800s 미만)
      # db_pool_timeout        # → gatewayProxy.db.poolTimeout (1..10, 미선언 시 공통 ConfigMap 10s)
    admin-api:                 # db_* 키 지원 서비스: gateway-proxy, admin-api,
      db_pool_size: 5          #   cost-recorder-worker, notification-worker, scheduler
      db_max_overflow: 5
    scheduler: { db_pool_size: 2, db_max_overflow: 3 }
    cost-recorder-worker: { db_pool_size: 5, db_max_overflow: 0 }   # 0 = 하드캡
    redis:
      pool_size: 200           # → redis.poolSize (워커 프로세스당)
```

```yaml
# ecs
deploy:
  sizing:
    gateway-proxy: { cpu: 2048, memory: 4096, desired_count: 4, max_count: 16 }
```

지정한 키만 바뀌고 나머지는 밴드/티어 값이 유지됩니다.

- eks 의 `db_*` — **프로세스당** SQLAlchemy pool. 소유자는 gateway.yaml 하나다
  (tracked `values-eks-fargate-dev.yaml` 에는 `db:` 블록을 두지 않는다). 범위는
  `validate` 가 강제한다: `db_pool_size` 1..50 (0 은 SQLAlchemy 무제한),
  `db_max_overflow` 0..50 (0 = pool_size 가 정확한 상한, -1 은 무제한이라 거부),
  `db_pool_timeout` 1..10, `db_pool_recycle` 60..1799. null·문자열·float·bool 은
  거부됩니다. 미선언 키/서비스는 공통 ConfigMap(`database.external.*`) 값을 씁니다.
  - 워커(cost-recorder/notification)는 env 이름이 다릅니다: overflow 는
    `DB_POOL_OVERFLOW`(없으면 코드 기본 cost 5 / notification 3 — 공통
    `DB_MAX_OVERFLOW` 는 prod overflow 를 바꾸지 않으려고 의도적으로 읽지 않는다),
    timeout/recycle 은 `WORKER_DB_POOL_TIMEOUT`/`WORKER_DB_POOL_RECYCLE` 이고
    **선언했을 때만** 적용됩니다. 미선언이면 SQLAlchemy 기본(30s, recycle 없음) —
    공통 ConfigMap 의 `DB_POOL_TIMEOUT`/`DB_POOL_RECYCLE` 은 워커가 읽지 않습니다.
  - gateway-proxy 의 hot-path 풀(`HOT_DB_POOL_SIZE` 4 + `HOT_DB_MAX_OVERFLOW` 2,
    프로세스당 최대 6)은 `db_*`/`db:` 로 바꿀 수 없고 `gatewayProxy.env.HOT_DB_*`
    로만 바뀝니다 — 예산에는 항상 더해야 합니다.
  - **DB 커넥션 예산 (eks)**: render 가 chart → env overlay → gen 병합값으로
    worst-case = Σ (HPA max 또는 replicaCount + 롤아웃 surge) × 프로세스 ×
    (pool+overflow) + gateway hot pool + migration 1 을 계산하고, 기준 518 을
    넘으면 노트로 경고합니다. surge 는 gateway/admin `maxSurge 25%`(올림),
    워커 `maxSurge 1`, scheduler Recreate 0 입니다. 기준 518 = dev Aurora
    Serverless v2 max 4 ACU 의 `max_connections` 823 (AWS 표, 플랫폼 버전별
    823–844 의 하한) × RDS Proxy `MaxConnectionsPercent` 90% × 70%. eks 는
    인스턴스 크기를 모르므로 차단하지 않습니다 — 더 큰 클러스터(prod)는 그
    `max_connections` 로 다시 계산하세요. dev 현재 사이징의 worst-case 는 184 입니다.
- eks 의 `redis.pool_size` — **워커 프로세스당** 커넥션 수. 노드 총량 ≈
  pool × WORKERS(2) × max_replicas. `bedrock_thread_pool_size` 를 올리면
  pod 당 슬롯·메모리(conn당 ~3MB)도 함께 잡으세요.
- ecs `max_count` — service autoscaling 상한. 기본은 트래픽을 받는 두
  서비스만: `gateway-proxy` desired×4, `admin-api` desired×2 (CPU 60%·Mem 70%
  target-tracking). 나머지 서비스는 min=max=desired 로 핀됩니다.
  `desired_count` 만 override 하면 상한도 같은 배수로 재계산됩니다 —
  프리셋 기준의 stale 상한이 남지 않습니다.
- **ecs 함정**: `capacity_tier` 와 함께 `desired_count` 만 명시하면
  `max_count` 가 desired×배수로 **재계산**되어 밴드 상한이 사라집니다 —
  밴드 상한을 유지하려면 `max_count` 도 명시하세요.
- `min_count` — 오토스케일 하한(기본=desired_count). desired_count 변경은
  target 의 min/max 경계로 전파됩니다.
- `cost-recorder-worker` 는 스트림 consumer 이름 고정이라 desired_count 를
  늘리면 안 됩니다 (렌더러가 항상 1 로 고정).
- **DB 커넥션 예산**: `validate` 가 worst-case pool 수요
  (pool 10+overflow 20 × 프로세스 × max_count)가 Aurora `max_acu`의
  ~225conn/ACU 대비 80% 를 넘으면 에러로 막습니다 (225/ACU 는 근사치다 — 4 ACU 의
  실제 `max_connections` 는 823–844 로 ≈206–211/ACU 라 작은 클러스터에서는 약간 낙관적) — 스케일아웃이 DB 를
  고갈시키는 경로를 선언 단계에서 차단. 정상 수요(pool_size)가 `min_acu`
  바닥을 넘으면 경고(단 min=max 동률의 provisioned 는 에러). 더 큰 탄력이
  필요하면 RDS Proxy 도입을 검토하세요 (eks prod 가 이미 사용).

### `infra.*` — 신규 설치 인프라 입력

`deploy bootstrap` 실행 시 대화형 wizard 가 같은 질문을 묻고 답을 여기에 기록합니다
(파일로 직접 써도 됩니다 — CI/`--yes` 경로는 이 파일 값만 읽습니다).

| 키 | 의미 |
|---|---|
| `azs` | 배포할 가용영역 목록. **2개 이상 필수**(Aurora/ElastiCache subnet group 요건). 선언하면 private/public/database/elasticache 서브넷 CIDR 리스트가 개수에 맞춰 자동 생성됩니다 (`{a}.{b}.{i}/24`, `{100+i}`, `{200+i}`, `{210+i}` — 두 env 의 variables.tf 규약) |
| `vpc_cidr` | VPC 대역. 바꾸면 위 서브넷 CIDR 도 이 대역에서 생성됩니다 |
| `cognito_domain_suffix` | Hosted UI suffix. 비우면 `<region-code>-auth-<account>` 자동 (us-east-1→use1, ap-northeast-2→apne2) |
| `cognito_groups` | OIDC 팀 그룹. `Claude_` 접두 필수(없는 그룹은 로그인 거부 — 스키마 검증). `ClaudeAdmin`은 자동 포함 |
| `cognito_saml` | ECS/EKS Cognito SAML IdP의 메타데이터와 속성 매핑. [ADFS SAML 배포](../guides/identity/adfs-sso.md)에 따라 선언하고 앱 클라이언트 권한을 검증합니다. |
| `bedrock_allowed_model_arns` | IRSA 정책 허용 ARN 패턴. 비우면 backend 기본(eks=variables.tf 최신 목록, ecs=`clients.models_profile` 매핑) — 명시 시 그 목록을 덮어씁니다 |
| `mantle_regions` | **eks 전용** — in-account Bedrock Mantle 호출 허용 리전. 비우면 env variables.tf 기본값. 선언하면 managed overlay 가 module.irsa 정책을 소유합니다 |
| `eks_version` | **eks 전용** — EKS 컨트롤플레인 기대 버전 (`"1.34"` 처럼 **따옴표 필수** — 따옴표 없는 `1.30`은 yaml이 float `1.3`으로 읽어 minor가 왜곡됩니다). 실제 적용 선언은 env `terraform.tfvars`의 `eks_cluster_version`/`eks_addon_versions`이고, 이 키는 라이브와의 drift 감지용입니다 — capture가 `describe-cluster` 실측으로 채우고, apply가 라이브와 다르면 안내를 띄웁니다. `apply`는 클러스터 버전을 바꾸지 않습니다 |
| `db.engine_version` | **ecs 전용** — 기존 Aurora 클러스터의 실측 메이저 핀(예 `"16"`, `"16.13"`). parameter group family 를 그쪽에 맞춥니다. **기존 env 는 미선언 시 다음 plan 부터 family drift 가 뜨니 반드시 핀** — 신규 생성이면 비워 AWS 기본 버전을 씁니다 |
| `db.*` | **ecs 전용** — tier 프리셋 위에 얹는 DB 세부 override: `mode`(serverless\|provisioned), `min_acu`/`max_acu`(0.5 단위, 0=일시정지), `instance_class`(provisioned 시). 매 `apply`마다 tfvars로 내려가므로 **업데이트 경로에서도 동작** — `configure`의 고급 분기나 직접 편집 후 apply. mode 전환은 재생성급 변경(노트 출력) |
| `cache.*` | **ecs 전용** — ElastiCache override: `mode`(single\|replicated\|cluster), `node_type`(non-cluster·cluster 모두에 적용), `num_clusters`(non-cluster 노드 수 1~6 — replicated면 ≥2: primary+replica로 failover/Multi-AZ 자동), `num_node_groups`(cluster 샤드 수 1~90), `replicas_per_node_group`(cluster 샤드당 replica 1~5). `db.*`와 같은 override 관계. 토폴로지 키는 effective mode와 맞아야 하며 어긋나면 스키마가 거부합니다(terraform 무시 방지). node_type/mode 변경은 캐시 재기동·failover를 동반 |

`infra.*`는 bootstrap의 인프라 입력입니다. `infra.db`와 `infra.cache`의 ECS
설정은 매 apply의 tfvars에도 포함되며, `infra.cognito_saml`은 설치된 환경의 IdP
변경에도 사용합니다. `validate`는 DB 크기 오버라이드를 반영해 연결 예산을 계산합니다.

### `./deploy upgrade eks --to 1.<minor>` — EKS 버전 업그레이드

`apply`는 클러스터 버전을 건드리지 않습니다(`eks_cluster_version`은 managed
overlay 키가 아님) — 버전 변경은 순서가 있는 절차형 작업이라 전용 명령이 담당합니다:

```bash
./deploy upgrade eks --to 1.35        # 목표 명시
./deploy upgrade eks                  # gateway.yaml infra.eks_version 사용
./deploy upgrade eks --to 1.35 --plan # 홉 계획·애드온 기본 버전만 출력
```

동작 순서 — 라이브 버전을 `describe-cluster`로 읽은 뒤 **minor 한 칸씩** 홉을
나눠(다중 점프는 EKS가 거부, 다운그레이드는 차단) 각 홉마다:

1. env `terraform.tfvars`에 `eks_cluster_version` + `eks_addon_versions` 기록
   — 애드온은 `describe-addon-versions`의 해당 k8s 버전 `defaultVersion`
   조합이되 **현재 설치 버전이 목표 k8s와 호환이면 그대로 유지**합니다
   (불필요한 롤링 방지). 비호환 핀이 기본값보다 높으면 자동 다운그레이드를
   하지 않고 중단합니다. tfvars 파일이 없으면 access_entries 등이 기본값으로
   초기화되므로 시작하지 않습니다.
2. `terraform plan -out` → **범위 검사**(module.eks 밖 변경, destroy/replace,
   moved/import 발견 시 중단 — fargate profile 재생성 같은 파괴 변경은 절대
   자동 승인하지 않음) → `terraform apply <저장된 plan>`
3. 클러스터 `ACTIVE` + 버전 일치까지 대기(홉당 10~20분)
4. 전체 deployment/statefulset `rollout restart` 후 **워크로드별
   `rollout status` 대기** — Fargate kubelet은 파드 재생성 시에만
   갱신되므로 coredns/ESO/ALB controller를 포함해 전부 재기동합니다
   (짧은 재기동 시간이 홉마다 발생합니다)

시작 전 사전 점검: EKS upgrade insights의 ERROR 항목(제거 API 사용 등
`UpdateClusterVersion` 차단 사유)이 있으면 중단하고, kubectl context가
대상 클러스터와 다른 클러스터를 가리키면 파드 재생성을 차단합니다.

완료되면 `gateway.yaml`의 `infra.eks_version`도 최종 버전으로 갱신합니다
(선언=라이브 유지). 홉 중간에 실패하면 tfvars가 마지막 시도 버전을 남기고,
재실행 시 라이브 버전·애드온 실측을 함께 보고 남은 수렴(애드온 갱신/파드
재생성)부터 이어서 진행합니다 — 컨트롤플레인만 올라간 반쪽 홉도 복구됩니다.

범위는 **클러스터 + 매니지드 애드온 3종**(coredns, kube-proxy, vpc-cni)뿐입니다
— ALB controller·External Secrets 차트, Aurora 엔진은 별도 작업이며 이 명령이
바꾸지 않습니다.

### `deploy.tfstate_bucket` / `deploy.tfstate_table`

ecs/eks 경로의 terraform state 위치. 기본 추론은 경로마다 다릅니다 —
ecs 는 `llm-gateway-tfstate-<account_id>`, eks 는 bootstrap 관례를 따라
`llm-gateway-vanilla-tfstate-<account_id>` / `llm-gateway-vanilla-tflock`
입니다. account_id 도 없으면 placeholder 가 생성됩니다(그 경우 apply
전에 채워야 합니다).

⚠️ 기본 추론이 맞는 건 **bootstrap-tfstate.sh 로 만든 신규 state**뿐입니다.
기존 배포(다른 명명으로 bootstrap 된 state 포함)를 이 도구로 운영할 때는
실제 bucket/table 을 반드시 명시하세요 — 미선언 시 init 이 엉뚱한 버킷을
찾아 404 가 나고, `.terraform` 캐시가 살아 있는 머신에선 조용히 다른
state 를 읽어 stale 한 --set 값이 들어갈 수 있습니다. 캡처된 yaml
(`doctor --capture`)은 `.terraform` backend 를 읽어 이 키를 역생성합니다.

### `network`

- `mode: private` — eks는 3개 Ingress 전부 internal ALB로, ecs는 ALB를
  internal 로 전환합니다(전환 절차·사내망 전제는 [update.md](../op-guide/runbooks/update.md)
  'public → private 전환'). compose는 적용되지 않습니다(validate가 경고)
- `admin_internal` — eks 전용. `mode: public`을 유지하면서 **admin-ui·admin-api
  Ingress만** internal ALB로 분리합니다. `mode: private`이면 이미 전부 internal이라
  중복 선언입니다(스키마가 경고). compose/ecs에서는 무시됩니다(경고 출력)
- `allowed_cidrs` — 인입 허용 CIDR. **빈 리스트 `[]` 는 "차단"이 아니라
  미설정**입니다 — ecs 는 모듈 기본 `0.0.0.0/0`(전체 개방)이 적용되고,
  "아예 닫기" 는 `network.mode: private` 로 표현합니다. 운영 환경에서는
  반드시 채우세요 ([operations.md](../op-guide/runbooks/operations.md#2-직원-오픈-전-하드닝-체크리스트) §2)
- `ports` — **compose 전용**(eks/ecs 에서는 무시 경고). Caddy 가 바인드하는
  **호스트 포트**만 바꿉니다 — 컨테이너 리슨 포트와 Caddyfile 은 불변이라
  Caddyfile 을 손댈 필요가 없습니다. `domain.mode: none` 이면
  `gateway`/`admin_api`/`admin_ui`(기본 8000/8080/3000), 도메인 부착이면
  `http`/`https`(기본 80/443)가 적용됩니다. 같은 그룹 안 중복
  (`gateway`와 `admin_api`를 같은 값으로 등)은 스키마 오류입니다 —
  그룹 간 중복(`http`와 `gateway`)은 mode 에 따라 한쪽만 바인드돼 허용됩니다.

### `domain.mode`

| 값 | 의미 | TLS |
|---|---|---|
| `none` | 도메인 없음 — 포트별 접속(8000/8080/3000) | HTTP 만 |
| `cloudfront-temp` | CloudFront 기본 도메인 임시 https — **미구현 스텁** (스키마에만 존재, compose 거부) | — |
| `selfsigned-temp` | self-signed 인증서로 admin-ui만 임시 https — Cognito SSO용 (EKS 전용, 브라우저 경고) | 있음 |
| `route53-acm` | 실제 도메인 + 인증서 | 있음 |

도메인은 **나중에 바꿀 수 있습니다** — 다만 이미 설치된 클라이언트의 게이트웨이
주소가 바뀌므로 재안내가 필요합니다.

`route53-acm` + `name: example.com` 이면 `gateway.` `admin-api.` `admin.` 세
서브도메인이 자동으로 쓰입니다.

### `domain.hosts` — eks 전용 호스트 오버라이드

파생 네이밍(`gateway./admin./admin-api.<name>`) 대신 **실제 호스트를 명시**합니다 —
기존 배포 채택(`doctor --capture`)이 `gateway-dev.*` 같은 다른 규칙의 호스트를
보존할 때 기록하는 키입니다:

```yaml
domain:
  mode: route53-acm
  name: example.com
  hosts:
    gateway: gateway-dev.example.com
    admin_ui: admin-dev.example.com
    admin_api: admin-api-dev.example.com
```

- `domain.name` 없이 `hosts`만 선언하면 무시됩니다(validate 경고) — name 이
  파생 네이밍의 앵커입니다.
- **일부만 선언하면 나머지는 조용히 파생값으로 바뀝니다** — admin 파생 호스트가
  env 의 Cognito 콜백 목록과 어긋나 SSO 가 깨질 수 있으니, 의도가 아니면 세 키를
  모두 명시하세요.
- `route53-acm` 에서 `name` 범위를 벗어나는 호스트는 `*.<name>` 와일드카드
  인증서·레코드가 커버하지 못합니다 — validate 경고.

### `features`

| 키 | 켜면 생기는 것 | 주의 |
|---|---|---|
| `notifications.provider` | mock=발송안함, ses=SES 발송, smtp=외부 SMTP, internal_api=사내 메일 API | ses는 `ses_from`, smtp는 `smtp_host`, internal_api는 `internal_api_url` 필수(없으면 worker crashloop). eks의 smtp 자격증명은 `smtp_credentials_secret` |
| `alerting` | 인프라 헬스 알림 (SNS + CW alarms + Fargate 로그) | **eks/ecs 전용**. `enabled` 가 `module.alerting`(SNS topic + Aurora/ElastiCache alarms + RDS event subscription)을 managed overlay 로 만든다. `emails` 는 `enabled` 필요 — 구독은 수신자 confirm 전 pending. `log_shipping` 은 eks 전용(Fargate→CloudWatch, eks 단독 토글 가능). 상세: [observability.md](../op-guide/monitoring/observability.md) |
| `business_alerts` | 비용 대조 불일치, dead-letter 증가, 단가 누락 | **EKS/ECS/Compose**. `enabled`로 워커 점검을 켜고 개별 항목을 선택합니다. `slack`의 대상별 설정은 [비용 이상 알림](../op-guide/monitoring/observability.md#11-비용-이상-알림--notification-worker)을 참고합니다. |
| `bi_insight` | BI 어시스턴트 (AgentCore Runtime) | compose 미지원. 별도 이미지 배포 필요 |
| `pricing_lambda` | LiteLLM 단가 조회 Lambda | **ecs/eks는 apply가 자동 보장** (role+함수+env+invoke 권한, 멱등 — 코드 수정 후 apply만 돌리면 됨) — compose는 ops/NDS-01 수동. api.litellm.ai 종료로 cost-map 모드(LITELLM_COST_MAP_URL 자동 주입)로 동작. 단가 데이터는 DB 시드가 따로 필요 |
| `web_search` | AgentCore 기반 웹검색 | **us-east-1 전용 인프라**, apply가 자동 프로비저닝 (compose는 .env 주입) |
| `body_logging` | 요청 본문 S3 로깅 | 인프라 + 관리자 런타임 토글 이중 게이트. eks: `false`/미선언은 인프라를 부수지 않지만 apply 시 `BODY_LOG_*` env 주입이 멈춰 파드 배선이 끊기고, **env 가 없으면 런타임 토글도 켜기 403·UI 스위치 잠김** (GET 응답 `provisioned`) — 수동으로 env values 에 배선을 적은 경우는 토글 유지 |
| `observability` | OTel/Prometheus/Loki/Tempo/Grafana | **compose 전용** — ecs/eks에서는 무시(validate가 경고) |
| `dev_login` | 인증 없는 개발자 로그인 (oidc 와 공존) | 기본 false: oidc 설정 시 admin-ui `DEV_LOGIN_ENABLED` 를 끈다. true: adminUi+adminApi 양쪽에 켠다 — 인터넷 노출 시 `allowed_cidrs` 제한 필수 |
| `service_keys` | 서비스 계정(에이전트) 장기 VK 발급 | **기본 false(opt-in)**. 미선언·false: `POST /admin/keys`·서비스 계정 표지·발급 엔드포인트를 403 거부, UI 발급 버튼 숨김(목록 응답 `service_keys_enabled`). true 로 명시해야 발급이 열린다. **기존 키는 폐기·만료 전까지 유효** — 발급만 차단. 기본 꺼짐은 앱 기본(`SERVICE_KEYS_ENABLED=False`) + 세 backend 렌더 + 헬름 차트 기본값이 함께 보장 — env 가 없어도 fail-closed |
| `aicm_adfs_provider` | AICM stage-3 활성화 | **기본 빈 문자열(off)**. nonblank 값은 `infra.cognito_saml` 에 선언된 기존 ADFS/SAML provider 키와 **정확히** 일치해야 한다. 현재 EKS + 내부 admin ingress(`network.admin_internal` 또는 `network.mode=private`)만 지원하고, 공개 `dev`, 비정형 Cognito user-pool issuer(endpoint region 과 pool-ID prefix 불일치 포함), OIDC off, effective `oidc.groups_claim != cognito:groups` 조합은 render 전 검증에서 거부한다. provider 선택은 계정 linking/프로필 이관을 하지 않는다. 이 선언은 provider 존재의 **구성 증거**일 뿐 실제 SAML 로그인 성공 증명이 아니다. |

### `oidc`

admin-api(JWT 검증)와 admin-ui(브라우저 SSO)가 공유하는 설정입니다.

- 비워두면: OIDC 비활성 → admin-ui는 dev-login으로만 진입 (**운영 전환 시 반드시 설정**)
- 채우면: `DEV_LOGIN_ENABLED=false` 자동 적용
- `authorize_url`/`token_url` 은 issuer가 **아닙니다** — Cognito hosted-ui 도메인
  (`https://<domain>.auth.<region>.amazoncognito.com/oauth2/...`)입니다
- `client_secret` — Cognito **confidential** client를 쓸 때만. 있으면 토큰 교환을
  HTTP Basic으로 합니다. public client면 비워두세요
- `required_group` — 비우면 인증된 모든 사용자 통과. 특정 그룹 소속만 허용하려면 지정
- `vk_ttl_hours` — 발급된 Virtual Key의 수명. 세 backend 모두 반영됩니다
  (eks=차트 `adminApi.oidc.vkTtlHours`, ecs/compose=`OIDC_VK_TTL_HOURS`)

아래 키들은 **AD/SAML 페더레이션 등 사내 그룹 체계 연동**용입니다 — 전체 절차는
[ad-sync.md](../guides/identity/ad-sync.md)를 보세요. 세 backend 모두 렌더됩니다
(eks=차트 `adminApi.oidc.*` + `adminApi.adminBootstrap`, ecs=tfvars,
compose=env):

| 키 | 의미 |
|---|---|
| `groups_claim` | 그룹을 담은 JWT 클레임 이름. 비우면 `provider_name`에서 유추(cognito면 `cognito:groups`). SAML IdP는 보통 속성 매핑이 필요 — Cognito 경로라면 `custom:groups` (풀 그룹이 아니라 **속성**으로 오기 때문) |
| `group_prefix` | `<prefix><dept>_<team>` 파싱 접두사 — 그룹→부서/팀 자동 배정. 비우면 차트 기본 `Claude_`. AD 그룹명이 다르면 여기서 맞춥니다 |
| `reject_unmatched_groups` | prefix에 매칭되는 그룹이 없을 때. `true`(기본): 로그인 거부. `false`: 기본 팀으로 배정 |
| `admin_groups` | ADMIN 역할 부여 그룹(정확일치). eks는 `adminApi.adminBootstrap.groups`로 렌더 — **선언하면 env overlay의 그룹 목록을 교체**합니다(미선언 시 env 값 유지) |
| `admin_emails` | ADMIN 역할 부여 이메일 — `admin_groups`와 독립적으로 동작하며 둘 다 쓸 수 있습니다. eks는 `adminBootstrap.emails`로 렌더(미선언 시 env 값 유지) |

> ⚠️ `groups_claim`을 `custom:groups`로 전환하면 **풀 그룹(`ClaudeAdmin` 등)
> 멤버십을 더 이상 보지 않습니다** — 기존 네이티브 관리자는 전환 전에
> `custom:groups` 속성을 부여하거나 `admin_emails`에 넣어 잠김을 막으세요
> ([ad-sync.md](../guides/identity/ad-sync.md) '기존 관리자 계정 보존').

### `clients.models_profile`

- `global` (기본·권장): `global.anthropic.*` inference profile — 어느 리전에서든 동작
- `regional`: 리전별 프로필 — 특정 리전 정책이 필요한 경우만
- **ecs/compose 에서만 적용** — ecs는 IRSA 허용 ARN 매핑에, compose는 시드 안내에
  반영됩니다. eks는 env tfvars(`bedrock_allowed_model_arns`)와 차트 env values
  (`modelsProfile`)가 소유하므로 이 키는 무시됩니다(validate 경고)

### `branding.name`

- admin-ui 의 서비스 이름 — 사이드바 로고 옆, 사이드바 하단(`<이름> Admin`),
  브라우저 탭 제목(`<이름> Admin`)에 표시됩니다
- 생략하거나 비우면 `AWSome AI Gateway`. 앞뒤 공백은 정리되고, **40자 이하**,
  `$`·개행 같은 제어문자는 오류입니다(compose `${}` 치환·HCL 보간 방지)
- compose·ecs·eks 모두 admin-ui 런타임 env `ADMIN_BRAND_NAME` 으로 내려갑니다
  (compose: `docker-compose.yml` environment, ecs: tfvars `admin_brand_name` →
  task definition, eks: `adminUi.env`). **이미지 재빌드 없이** `./deploy apply`
  재배포만으로 바뀝니다
- Cognito 로그인 화면의 브랜딩은 이 키와 별개입니다 — 아래 `branding.managed_login`

### `branding.managed_login`

- `true` 면 Cognito 로그인 화면을 **Managed Login**(v2)으로 바꾸고 저장소의
  브랜딩(`deployment/terraform/modules/cognito/managed-login/`)을 적용합니다 —
  왼쪽 그래프 패널 + 오른쪽 폼 분할 레이아웃. 자세한 내용: [managed-login.md](../guides/identity/managed-login.md)
- **ecs/eks 전용**(compose 는 Cognito 를 만들지 않아 경고 후 무시). user pool 을
  **Essentials** 요금제로 고정합니다(Managed Login 이 Essentials 기능)
- `./deploy apply` 가 terraform `module.cognito` 를 수렴합니다 — 도메인 버전·
  요금제는 in-place 변경, 브랜딩 스타일은 생성. 이미지 재빌드는 필요 없습니다
- 기본 `false` — 기존 배포는 classic Hosted UI 그대로입니다. **끄기**(true→false)는
  브랜딩 스타일 삭제라 `./deploy` 의 파괴 변경 차단에 걸립니다 — env terraform
  수동 절차(managed-login.md)
- 폼 문구 언어는 admin-ui 의 KO/EN 선택을 따릅니다(authorize 요청의 `lang`).
  왼쪽 패널 문구는 이미지라 영어 고정입니다

## 변경 후 절차 — `./deploy apply` 가 표준 경로

```bash
vi deployment/gateway.yaml
./deploy validate          # 스키마 검증 (실수 조기 발견)
./deploy apply --plan      # 변경 미리보기 — 아무것도 안 바뀜
                           # (eks: helm server dry-run + 라이브 diff,
                           #  ecs: terraform plan, compose: 산출물 diff)
./deploy apply             # 확인 → 실제 적용
./deploy doctor            # 결과 확인
```

compose 는 apply 가 `docker compose up -d` 까지 수행합니다 —
`./deploy apply --build` 로 이미지 재빌드를 강제할 수 있습니다.
수동 `render` + `docker compose up` 경로도 여전히 동작하지만 apply 가
render 를 내장하므로 일상 경로에서는 불필요합니다.

## 수동으로 바꾸면 안 되는 것

`deployment/gen/<env>/` 안의 파일은 전부 생성물입니다 — 직접 고치면 다음
`render` 때 덮어씌워지고 `doctor` 가 drift로 보고합니다. 바꾸고 싶은 값이
gateway.yaml에 없으면 스키마에 노브를 추가하세요.

예외: `.env` 에 `AWS_ACCESS_KEY_ID` 같이 **스키마에 없는 키를 추가하는 것**은
허용됩니다 — render는 있는 키를 보존하고 없는 키만 채웁니다.
