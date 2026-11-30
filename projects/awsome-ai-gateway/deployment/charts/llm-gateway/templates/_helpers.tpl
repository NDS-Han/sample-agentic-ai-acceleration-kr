{{/* Copyright 2026 © Amazon.com and Affiliates: This deliverable is considered Developed Content as defined in the AWS Service Terms. */}}

{{/*
==============================================================================
LLM Gateway — Helm chart 공통 헬퍼
------------------------------------------------------------------------------
모든 서비스 템플릿에서 재사용하는 매크로를 정의합니다. DRY 원칙 준수.
==============================================================================
*/}}

{{/* ------------------------------------------------------------------------
  기본 이름 / Fullname
-------------------------------------------------------------------------- */}}
{{- define "llm-gateway.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{- define "llm-gateway.fullname" -}}
{{- if .Values.fullnameOverride -}}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- $name := default .Chart.Name .Values.nameOverride -}}
{{- if contains $name .Release.Name -}}
{{- .Release.Name | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- printf "%s-%s" .Release.Name $name | trunc 63 | trimSuffix "-" -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{- define "llm-gateway.chart" -}}
{{- printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{/* ------------------------------------------------------------------------
  공통 라벨 (metadata.labels 에 붙음)
-------------------------------------------------------------------------- */}}
{{- define "llm-gateway.labels" -}}
helm.sh/chart: {{ include "llm-gateway.chart" . }}
app.kubernetes.io/name: {{ include "llm-gateway.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
app.kubernetes.io/part-of: llm-gateway
{{- with .Values.global.commonLabels }}
{{ toYaml . }}
{{- end }}
{{- end -}}

{{/* ------------------------------------------------------------------------
  서비스별 컴포넌트 라벨 (기본 라벨 + component=<svc>)
  호출: {{ include "llm-gateway.componentLabels" (dict "root" . "component" "gateway-proxy") }}
-------------------------------------------------------------------------- */}}
{{- define "llm-gateway.componentLabels" -}}
{{ include "llm-gateway.labels" .root }}
app.kubernetes.io/component: {{ .component }}
{{- end -}}

{{/* ------------------------------------------------------------------------
  Selector 라벨 (Deployment selector.matchLabels / Service selector)
  immutable 해야 하므로 version 제외
-------------------------------------------------------------------------- */}}
{{- define "llm-gateway.selectorLabels" -}}
app.kubernetes.io/name: {{ include "llm-gateway.name" .root }}
app.kubernetes.io/instance: {{ .root.Release.Name }}
app.kubernetes.io/component: {{ .component }}
{{- end -}}

{{/* ------------------------------------------------------------------------
  이미지 레퍼런스 생성
  호출: {{ include "llm-gateway.image" (dict "root" . "image" .Values.gatewayProxy.image) }}
-------------------------------------------------------------------------- */}}
{{- define "llm-gateway.image" -}}
{{- $registry := .root.Values.global.imageRegistry -}}
{{- $repository := .image.repository -}}
{{- $tag := .image.tag | default .root.Chart.AppVersion -}}
{{- if $registry -}}
{{- printf "%s/%s:%s" $registry $repository $tag -}}
{{- else -}}
{{- printf "%s:%s" $repository $tag -}}
{{- end -}}
{{- end -}}

{{/* ------------------------------------------------------------------------
  ImagePullSecrets
-------------------------------------------------------------------------- */}}
{{- define "llm-gateway.imagePullSecrets" -}}
{{- with .Values.global.imagePullSecrets }}
imagePullSecrets:
  {{- toYaml . | nindent 2 }}
{{- end }}
{{- end -}}

{{/* ------------------------------------------------------------------------
  공통 어노테이션 (metadata.annotations)
-------------------------------------------------------------------------- */}}
{{- define "llm-gateway.commonAnnotations" -}}
{{- with .Values.global.commonAnnotations }}
{{- toYaml . }}
{{- end }}
{{- end -}}

{{/* ------------------------------------------------------------------------
  ServiceAccount 이름 (서비스별)
  호출: {{ include "llm-gateway.serviceAccountName" (dict "root" . "svc" .Values.gatewayProxy "default" "gateway-proxy") }}
-------------------------------------------------------------------------- */}}
{{- define "llm-gateway.serviceAccountName" -}}
{{- if .svc.serviceAccount.create -}}
{{- default (printf "%s-%s" (include "llm-gateway.fullname" .root) .default) .svc.serviceAccount.name -}}
{{- else -}}
{{- default "default" .svc.serviceAccount.name -}}
{{- end -}}
{{- end -}}

{{/* ------------------------------------------------------------------------
  DB URL 생성 (asyncpg URI 형식)
  admin-api는 "DATABASE_URL", 그 외는 "DB_URL" 사용 — 호출부에서 키 이름만 결정
-------------------------------------------------------------------------- */}}
{{- define "llm-gateway.dbUrl" -}}
{{- $db := .Values.database.external -}}
{{- printf "postgresql+asyncpg://%s:$(DB_PASSWORD)@%s:%d/%s?ssl=%s" $db.user $db.host (int $db.port) $db.name $db.sslMode -}}
{{- end -}}

{{- define "llm-gateway.dbUrlNotificationWorker" -}}
{{- $db := .Values.database.external -}}
{{- printf "postgresql+asyncpg://%s:$(DB_PASSWORD)@%s:%d/%s?ssl=%s" $db.notificationWorkerUser $db.host (int $db.port) $db.name $db.sslMode -}}
{{- end -}}

{{/* ------------------------------------------------------------------------
  DB_MASTER_URL — migration Job 이 init SQL 실행 + application user 생성/GRANT 용.
  libpq URL 형식 (psql 이 직접 읽으므로 asyncpg 드라이버 이름 불필요).
  password 는 컨테이너 env 의 $(DB_MASTER_PASSWORD) 로 치환됨.
-------------------------------------------------------------------------- */}}
{{- define "llm-gateway.dbMasterUrl" -}}
{{- $db := .Values.database.external -}}
{{- printf "postgresql://%s:$(DB_MASTER_PASSWORD)@%s:%d/%s?sslmode=%s" $db.masterUser $db.host (int $db.port) $db.name $db.sslMode -}}
{{- end -}}

{{/* ------------------------------------------------------------------------
  Redis URL 생성
-------------------------------------------------------------------------- */}}
{{- define "llm-gateway.redisUrl" -}}
{{- $r := .Values.redis.external -}}
{{- $scheme := "redis" -}}
{{- if $r.tls -}}
{{- $scheme = "rediss" -}}
{{- end -}}
{{- if $r.passwordSecretName -}}
{{- printf "%s://:$(REDIS_PASSWORD)@%s:%d/%d" $scheme $r.host (int $r.port) (int $r.db) -}}
{{- else -}}
{{- printf "%s://%s:%d/%d" $scheme $r.host (int $r.port) (int $r.db) -}}
{{- end -}}
{{- end -}}

{{/* ------------------------------------------------------------------------
  공통 env: DB_URL + DB_PASSWORD (Secret ref) + REDIS_URL + REDIS_PASSWORD
  호출:
    env:
      {{- include "llm-gateway.commonEnv" . | nindent 6 }}
-------------------------------------------------------------------------- */}}
{{- define "llm-gateway.commonEnv" -}}
- name: APP_ENV
  value: {{ .Values.global.environment | quote }}
- name: DB_PASSWORD
  valueFrom:
    secretKeyRef:
      name: {{ .Values.database.external.passwordSecretName | quote }}
      key: {{ .Values.database.external.passwordSecretKey | quote }}
- name: DB_URL
  value: {{ include "llm-gateway.dbUrl" . | quote }}
- name: DATABASE_URL
  value: {{ include "llm-gateway.dbUrl" . | quote }}
{{- if .Values.redis.external.passwordSecretName }}
- name: REDIS_PASSWORD
  valueFrom:
    secretKeyRef:
      name: {{ .Values.redis.external.passwordSecretName | quote }}
      key: {{ .Values.redis.external.passwordSecretKey | quote }}
{{- end }}
- name: REDIS_URL
  value: {{ include "llm-gateway.redisUrl" . | quote }}
- name: REDIS_CLUSTER_MODE
  value: {{ .Values.redis.external.clusterMode | default false | quote }}
- name: AWS_REGION
  value: {{ .Values.aws.region | quote }}
- name: AWS_DEFAULT_REGION
  value: {{ .Values.aws.region | quote }}
- name: OTEL_EXPORTER_OTLP_ENDPOINT
  value: {{ .Values.observability.otel.endpoint | quote }}
- name: OTEL_EXPORTER_OTLP_PROTOCOL
  value: {{ .Values.observability.otel.protocol | quote }}
{{- end -}}

{{/* ------------------------------------------------------------------------
  서비스별 DB pool override env. 값이 없으면(키 부재·null) 아무것도 렌더하지 않아
  공통 ConfigMap(database.external.*)의 기존 동작을 그대로 유지한다.
  env 이름은 서비스가 실제로 읽는 이름으로 넘긴다:
    - cost/notification worker: overflowEnv=DB_POOL_OVERFLOW,
      timeoutEnv/recycleEnv=WORKER_DB_POOL_TIMEOUT/WORKER_DB_POOL_RECYCLE
      (워커는 공통 DB_POOL_TIMEOUT/RECYCLE 을 읽지 않는다 — 미설정 시 SQLAlchemy 기본)
  검증(렌더 실패로 막는다 — pod 의 int("") CrashLoop 대신):
    - 정수(또는 숫자 문자열)만. poolSize ≥ 1(0 은 SQLAlchemy 무제한), 나머지 ≥ 0
      (maxOverflow 0 은 유효한 하드캡이며 "0" 으로 렌더된다), poolTimeout/poolRecycle ≥ 1.
    - 같은 이름이 <svc>.env 에도 있으면 실패 — env 항목이 2개 생긴다.
  호출: include "llm-gateway.dbPoolEnv" (dict "db" .Values.gatewayProxy.db
          "env" .Values.gatewayProxy.env "svc" "gatewayProxy")
-------------------------------------------------------------------------- */}}
{{- define "llm-gateway.dbPoolEnv" -}}
{{- $db := .db | default dict }}
{{- $env := .env | default dict }}
{{- $svc := .svc | default "?" }}
{{- $names := dict "poolSize" "DB_POOL_SIZE" "maxOverflow" (.overflowEnv | default "DB_MAX_OVERFLOW") "poolTimeout" (.timeoutEnv | default "DB_POOL_TIMEOUT") "poolRecycle" (.recycleEnv | default "DB_POOL_RECYCLE") }}
{{- $min := dict "poolSize" 1 "maxOverflow" 0 "poolTimeout" 1 "poolRecycle" 1 }}
{{- range $key := list "poolSize" "maxOverflow" "poolTimeout" "poolRecycle" }}
{{- $v := get $db $key }}
{{- if and (hasKey $db $key) (not (kindIs "invalid" $v)) }}
{{- $name := get $names $key }}
{{- $s := toString $v }}
{{- if not (regexMatch "^[0-9]+$" $s) }}
{{- fail (printf "%s.db.%s 는 0 이상의 정수여야 합니다: %q" $svc $key $s) }}
{{- end }}
{{- if lt (atoi $s) (int (get $min $key)) }}
{{- fail (printf "%s.db.%s 는 %v 이상이어야 합니다: %s" $svc $key (get $min $key) $s) }}
{{- end }}
{{- if hasKey $env $name }}
{{- fail (printf "%s.env.%s 와 %s.db.%s 가 같은 env 를 중복 선언합니다 — 한쪽만 두세요" $svc $name $svc $key) }}
{{- end }}
- name: {{ $name }}
  value: {{ $s | quote }}
{{- end }}
{{- end }}
{{- end -}}

{{/* ------------------------------------------------------------------------
  VK 복호화가 필요한 컴포넌트 전용: DEK + (로테이션 시) 구버전 키맵.
  extraKeysEnabled=true 면 SM `/app` JSON 의 virtual_key_encryption_extra_keys
  속성이 ExternalSecret 을 통해 같은 Secret 에 동기화돼 있어야 한다 —
  없으면 remoteRef 실패로 ExternalSecret sync 전체가 깨진다(secret.yaml 주석 참조).
-------------------------------------------------------------------------- */}}
{{- define "llm-gateway.vkEncryptionEnv" -}}
{{- $secretName := default (printf "%s-app" (include "llm-gateway.fullname" .)) .Values.auth.virtualKey.encryptionKeySecretName -}}
- name: VIRTUAL_KEY_ENCRYPTION_KEY
  valueFrom:
    secretKeyRef:
      name: {{ $secretName | quote }}
      key: {{ .Values.auth.virtualKey.encryptionKeySecretKey | quote }}
- name: VIRTUAL_KEY_ENCRYPTION_KEY_VERSION
  value: {{ .Values.auth.virtualKey.keyVersion | quote }}
{{- if .Values.auth.virtualKey.extraKeysEnabled }}
- name: VIRTUAL_KEY_ENCRYPTION_EXTRA_KEYS
  valueFrom:
    secretKeyRef:
      name: {{ $secretName | quote }}
      key: virtual_key_encryption_extra_keys
{{- end }}
{{- end -}}

{{/* ------------------------------------------------------------------------
  Admin-api/Gateway-proxy 전용 env: JWT / STS 등.
  ⚠️ VIRTUAL_KEY_ENCRYPTION_KEY 는 여기 넣지 않는다 — DEK 를 쓰는 컴포넌트는
  admin-api(발급/폐기/복호화)와 scheduler(repair) 뿐이고, gateway-proxy 는
  sha256→Redis 조회만 한다. 인터넷-facing 데이터평면 파드에 DEK 를 심어두면
  침해/env-read 한 번으로 모든 VK 평문 복호화 키가 유출된다 (vkEncryptionEnv 를
  각 Deployment 에 개별 주입).
-------------------------------------------------------------------------- */}}
{{- define "llm-gateway.authEnv" -}}
- name: JWT_ALGORITHM
  value: {{ .Values.auth.jwt.algorithm | quote }}
- name: JWT_ISSUER
  value: {{ .Values.auth.jwt.issuer | quote }}
- name: JWT_AUDIENCE
  value: {{ .Values.auth.jwt.audience | quote }}
- name: JWT_JWKS_URI
  value: {{ .Values.auth.jwt.jwksUri | quote }}
- name: ALLOWED_STS_REGIONS
  value: {{ join "," .Values.aws.allowedStsRegions | quote }}
- name: ALLOWED_IAM_ROLES
  value: {{ join "," .Values.aws.allowedIamRoles | quote }}
- name: ALLOWED_AWS_ACCOUNTS
  value: {{ join "," .Values.aws.allowedAwsAccounts | quote }}
{{- end -}}

{{/* ---------------------------------------------------------------------------
  llm-gateway.adminUiIdpEnv

  admin-ui 가 IdP id_token 을 해석하는 데 필요한 **두 값만** 주입한다.

  왜 별도 헬퍼인가: `llm-gateway.oidcEnv` 는 admin-api 전용 설정(issuer/audience/
  jwks TTL/팀 매핑 prefix 등)까지 담고 있어 admin-ui 컨테이너에 넣을 이유가 없다.
  하지만 이 둘은 **양쪽이 같은 값이어야** 한다:

    OIDC_GROUPS_CLAIM  — groups 클레임 이름(Cognito 면 `cognito:groups`)
    ADMIN_GROUPS       — ADMIN 을 부여할 그룹 목록

  ⚠️ 어긋나면 관리자 잠김이 난다. admin-api 는 그룹을 보고 ADMIN 을 인가하는데
     admin-ui 는 역할을 못 정해 checkPagePermission 이 모든 페이지를 /403 으로
     보낸다 — "API 는 되는데 화면은 안 되는" 상태다. 예전엔 admin-ui 가 그룹 이름을
     소스에 하드코딩해서, admin-api 쪽 값만 바꾸면 그대로 재현됐다.

     그래서 두 컨테이너가 **같은 values 키**(adminApi.oidc.groupsClaim /
     adminApi.adminBootstrap.groups)에서 값을 받는다. 운영자가 맞춰야 할 곳은 없다.

  `adminApi.oidc.enabled` 로 게이트하는 이유: OIDC 를 안 쓰면 IdP id_token 자체가
  없고, admin-ui 는 `role` 클레임(내부 JWT / dev 토큰)만 보게 된다 — 오늘 동작 그대로.

  이 블록은 adminUi.env 의 자유형 map **앞에** 놓는다. 쿠버네티스는 같은 이름의 env
  가 여러 번 오면 마지막 것을 쓰므로, 운영자의 명시적 override 가 이긴다.
--------------------------------------------------------------------------- */}}
{{- define "llm-gateway.adminUiIdpEnv" -}}
{{- if .Values.adminApi.oidc.enabled -}}
- name: OIDC_GROUPS_CLAIM
  value: {{ .Values.adminApi.oidc.groupsClaim | quote }}
- name: ADMIN_GROUPS
  value: {{ join "," .Values.adminApi.adminBootstrap.groups | quote }}
{{- end -}}
{{- end -}}

{{/* ------------------------------------------------------------------------
  OIDC env (admin-api 전용) — Cognito / Keycloak / Okta / Azure AD 호환.
  adminApi.oidc.enabled=true 일 때만 주입.
-------------------------------------------------------------------------- */}}
{{- define "llm-gateway.oidcEnv" -}}
{{- if .Values.adminApi.oidc.enabled -}}
- name: OIDC_ISSUER_URL
  value: {{ .Values.adminApi.oidc.issuerUrl | quote }}
- name: OIDC_AUDIENCE
  value: {{ .Values.adminApi.oidc.audience | default "" | quote }}
- name: OIDC_PROVIDER_NAME
  value: {{ .Values.adminApi.oidc.providerName | quote }}
- name: OIDC_DISCOVERY_URL_OVERRIDE
  value: {{ .Values.adminApi.oidc.discoveryUrlOverride | default "" | quote }}
- name: OIDC_JWKS_CACHE_TTL_SECONDS
  value: {{ .Values.adminApi.oidc.jwksCacheTtlSeconds | quote }}
- name: OIDC_USER_ID_CLAIM
  value: {{ .Values.adminApi.oidc.userIdClaim | quote }}
- name: OIDC_EMAIL_CLAIM
  value: {{ .Values.adminApi.oidc.emailClaim | quote }}
- name: OIDC_NAME_CLAIM
  value: {{ .Values.adminApi.oidc.nameClaim | quote }}
- name: OIDC_GROUPS_CLAIM
  value: {{ .Values.adminApi.oidc.groupsClaim | quote }}
- name: OIDC_GROUP_PREFIX
  value: {{ .Values.adminApi.oidc.groupPrefix | default "Claude_" | quote }}
{{- with .Values.adminApi.oidc.teamGroupAliases }}
- name: OIDC_TEAM_GROUP_ALIASES
  value: {{ . | toJson | quote }}
{{- end }}
- name: OIDC_REJECT_UNMATCHED_GROUPS
  value: {{ .Values.adminApi.oidc.rejectUnmatchedGroups | quote }}
- name: OIDC_REQUIRED_GROUP
  value: {{ .Values.adminApi.oidc.requiredGroup | default "" | quote }}
- name: OIDC_VK_TTL_HOURS
  value: {{ .Values.adminApi.oidc.vkTtlHours | quote }}
- name: ADMIN_EMAILS
  value: {{ join "," .Values.adminApi.adminBootstrap.emails | quote }}
- name: ADMIN_GROUPS
  value: {{ join "," .Values.adminApi.adminBootstrap.groups | quote }}
- name: DEFAULT_TEAM_ID
  value: {{ .Values.adminApi.autoProvisioning.defaultTeamId | quote }}
- name: DEFAULT_DEPT_ID
  value: {{ .Values.adminApi.autoProvisioning.defaultDeptId | quote }}
- name: SYSTEM_USER_ID
  value: {{ .Values.adminApi.autoProvisioning.systemUserId | quote }}
{{- end -}}
{{- end -}}

{{/* ------------------------------------------------------------------------
  Downward API env (Pod 이름 → consumer name 등에 활용)
-------------------------------------------------------------------------- */}}
{{- define "llm-gateway.downwardApiEnv" -}}
- name: POD_NAME
  valueFrom:
    fieldRef:
      fieldPath: metadata.name
- name: POD_NAMESPACE
  valueFrom:
    fieldRef:
      fieldPath: metadata.namespace
- name: POD_IP
  valueFrom:
    fieldRef:
      fieldPath: status.podIP
{{- end -}}

{{/* ------------------------------------------------------------------------
  서비스별 Service URL (클러스터 내부 DNS)
-------------------------------------------------------------------------- */}}
{{- define "llm-gateway.adminApiUrl" -}}
{{- printf "http://%s-admin-api.%s.svc.cluster.local:%d" (include "llm-gateway.fullname" .) .Release.Namespace (int .Values.adminApi.service.port) -}}
{{- end -}}

{{- define "llm-gateway.gatewayProxyUrl" -}}
{{- printf "http://%s-gateway-proxy.%s.svc.cluster.local:%d" (include "llm-gateway.fullname" .) .Release.Namespace (int .Values.gatewayProxy.service.port) -}}
{{- end -}}

{{/* ------------------------------------------------------------------------
  admin-ui Ingress 의 유효 HTTPS 여부 — SECURE_COOKIES 와 NEXTAUTH_URL scheme 이
  공통으로 쓴다 (R24-S3r2). ingress.yaml 의 adminUi 블록과 **동일한 merge 순서**
  (adminUi.annotations > healthcheck 기본값 > 공통 annotations) 를 유지해야 한다 —
  어긋나면 HTTP 전용 override 인데 Secure 쿠키가 나가 로그인이 깨진다.
-------------------------------------------------------------------------- */}}
{{- define "llm-gateway.adminUiHttps" -}}
{{- $defaults := dict "alb.ingress.kubernetes.io/healthcheck-path" "/api/health" "alb.ingress.kubernetes.io/success-codes" "200" -}}
{{- $ann := merge (deepCopy (.Values.ingress.adminUi.annotations | default dict)) $defaults (.Values.ingress.annotations | default dict) -}}
{{- if or .Values.ingress.adminUi.tls.enabled (contains "HTTPS" (index $ann "alb.ingress.kubernetes.io/listen-ports" | default "")) -}}
true
{{- else -}}
false
{{- end -}}
{{- end -}}

{{/* ------------------------------------------------------------------------
  보안 컨텍스트 — 서비스별 override 병합
  호출: {{ include "llm-gateway.containerSecurityContext" (dict "root" . "override" .Values.adminUi.securityContextOverride) }}
-------------------------------------------------------------------------- */}}
{{- define "llm-gateway.containerSecurityContext" -}}
{{- $merged := deepCopy .root.Values.containerSecurityContext -}}
{{- if .override -}}
{{- $merged = merge .override $merged -}}
{{- end -}}
{{- toYaml $merged -}}
{{- end -}}
