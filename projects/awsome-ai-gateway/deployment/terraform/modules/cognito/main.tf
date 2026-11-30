# Copyright 2026 © Amazon.com and Affiliates: This deliverable is considered Developed Content as defined in the AWS Service Terms.

# ==============================================================================
# Cognito User Pool — OIDC IDP for LLM Gateway
# ------------------------------------------------------------------------------
# - User Pool 1개 (env 별)
# - Public App Client (PKCE 강제, refresh token rotation)
# - Hosted UI 도메인 (`{prefix}.auth.{region}.amazoncognito.com`)
# - 사용자 그룹:
#   - Claude_<team>             → Default Department 하위 <team> 팀 자동 매핑
#   - Claude_<department>_<team> → <department> 부서 자동 생성 + 그 아래 <team> 팀
#   - ClaudeAdmin               → admin role 부트스트랩 (팀 매핑 제외)
#   - "Claude_" prefix 없는 그룹은 OIDC 로그인 거부 (REJECT_UNMATCHED_GROUPS=true)
#   (admin 이 콘솔에서 사용자를 그룹에 직접 추가)
#   team_leader role 은 Cognito 그룹으로 부트스트랩하지 않는다 — Claude_<team> 으로
#   정상 배정된 팀원 중 한 명을 admin-ui 에서 관리자가 리더로 지정한다
#   (PUT /admin/teams/{id}/leader). 그룹 두 개를 맞춰야 하는 운영 부담이 없다.
#
# 토큰 형식 주의:
#   - Cognito access_token: 표준 OIDC `aud` claim 없음 (대신 client_id claim).
#     admin-api 의 OIDC_AUDIENCE 는 비워두고 audience 검증 skip 사용.
#   - issuer URL: https://cognito-idp.{region}.amazonaws.com/{user_pool_id}
# ==============================================================================

locals {
  user_pool_name = "${var.project}-${var.environment}-userpool"
}

# ------------------------------------------------------------------------------
# User Pool
# ------------------------------------------------------------------------------
resource "aws_cognito_user_pool" "this" {
  name = local.user_pool_name

  username_attributes      = ["email"]
  auto_verified_attributes = ["email"]

  # 풀 삭제는 admin 사용자 전부의 영구 유실 — prod 에서는 ACTIVE (R32-M6).
  # dev 재구축 편의로 env 별 변수로 둔다.
  deletion_protection = var.deletion_protection

  password_policy {
    minimum_length                   = 12
    require_lowercase                = true
    require_uppercase                = true
    require_numbers                  = true
    require_symbols                  = false
    temporary_password_validity_days = 7
  }

  # MFA off (MVP — v2 에서 검토)
  mfa_configuration = "OFF"

  # 사용자 self-signup 차단 — admin 이 콘솔에서 직접 생성
  admin_create_user_config {
    allow_admin_create_user_only = true
    invite_message_template {
      email_subject = "[LLM Gateway] 임시 자격증명"
      email_message = "안녕하세요, {username}.\n임시 패스워드: {####}\n\n첫 로그인 시 패스워드를 변경해주세요."
      sms_message   = "{username} 임시 패스워드: {####}"
    }
  }

  schema {
    name                = "email"
    attribute_data_type = "String"
    required            = true
    mutable             = true
    string_attribute_constraints {
      min_length = 1
      max_length = 320
    }
  }

  schema {
    name                = "name"
    attribute_data_type = "String"
    required            = false
    mutable             = true
    string_attribute_constraints {
      min_length = 0
      max_length = 255
    }
  }

  # SAML IdP 의 groups 속성을 받는 custom:groups — AD 그룹 → 역할/팀 매핑 소스
  schema {
    name                = "groups"
    attribute_data_type = "String"
    required            = false
    mutable             = true
    string_attribute_constraints {}
  }

  account_recovery_setting {
    recovery_mechanism {
      name     = "verified_email"
      priority = 1
    }
  }

  # Managed Login 은 Essentials 기능 — 켤 때만 명시한다(null = 현재 값 유지,
  # 끄더라도 요금제를 자동으로 내리지 않는다).
  user_pool_tier = var.managed_login ? "ESSENTIALS" : null

  tags = merge(var.tags, {
    Name        = local.user_pool_name
    Environment = var.environment
  })
}

# ------------------------------------------------------------------------------
# Hosted UI 도메인
# ------------------------------------------------------------------------------
resource "aws_cognito_user_pool_domain" "this" {
  domain       = "${var.project}-${var.environment}-${var.domain_suffix}"
  user_pool_id = aws_cognito_user_pool.this.id
  # 1 = classic Hosted UI, 2 = Managed Login. in-place 변경(도메인 재생성 없음).
  managed_login_version = var.managed_login ? 2 : 1
}

# ------------------------------------------------------------------------------
# Hosted UI 브랜딩 — 로고 + CSS (classic Hosted UI 가 허용하는 선택자만 유효)
# ------------------------------------------------------------------------------
resource "aws_cognito_user_pool_ui_customization" "this" {
  user_pool_id = aws_cognito_user_pool.this.id
  client_id    = aws_cognito_user_pool_client.cli.id
  image_file   = filebase64("${path.module}/logo.png")
  css          = file("${path.module}/hosted-ui.css")
}

# ------------------------------------------------------------------------------
# Managed Login 브랜딩 — 확정 시안 C(분할 레이아웃, 왼쪽 그래프 패널)
# ------------------------------------------------------------------------------
# classic 용 ui_customization 은 지우지 않는다 — Managed Login 도메인에서는
# 쓰이지 않고, managed_login=false 로 되돌리면 그대로 다시 쓰인다(삭제는
# ./deploy 의 파괴 변경 차단에도 걸린다).
# 자산: background.svg 는 generate_background.py 로 재생성, 문구는 영어 고정
# (이미지라 lang 전환을 따르지 않는다). 폼 문구 언어는 authorize 요청의 lang.
# 에셋·설정 내용 해시 — 바뀌면 아래 리소스를 교체한다. awscc 의 CloudControl
# UpdateResource 는 ClientId(createOnly)를 patch 에 넣어 in-place update 가
# NotUpdatableException 으로 실패하므로 destroy+create 가 유일한 변경 경로다.
resource "terraform_data" "managed_login_branding_rev" {
  count = var.managed_login ? 1 : 0
  input = sha256(join("|", [
    filebase64("${path.module}/managed-login/settings.json"),
    filebase64("${path.module}/managed-login/background.svg"),
    filebase64("${path.module}/managed-login/favicon.svg"),
  ]))
}

resource "awscc_cognito_managed_login_branding" "this" {
  count = var.managed_login ? 1 : 0

  lifecycle {
    replace_triggered_by = [terraform_data.managed_login_branding_rev]
  }

  user_pool_id = aws_cognito_user_pool.this.id
  client_id    = aws_cognito_user_pool_client.cli.id
  settings     = jsonencode(jsondecode(file("${path.module}/managed-login/settings.json")))

  # AWS 가 에셋을 카테고리 알파벳순으로 저장한다 — 그 순서로 선언하지 않으면
  # 매 plan 마다 순서 diff(영구 drift)가 생긴다.
  assets = [
    {
      category   = "FAVICON_SVG"
      color_mode = "DYNAMIC"
      extension  = "SVG"
      bytes      = filebase64("${path.module}/managed-login/favicon.svg")
    },
    {
      category   = "PAGE_BACKGROUND"
      color_mode = "LIGHT"
      extension  = "SVG"
      bytes      = filebase64("${path.module}/managed-login/background.svg")
    },
  ]

  # 브랜딩은 Managed Login 도메인·Essentials 요금제가 먼저 있어야 만들 수 있다
  depends_on = [aws_cognito_user_pool_domain.this]
}

# ------------------------------------------------------------------------------
# SAML Identity Providers (ADFS 연동)
# ------------------------------------------------------------------------------
# 수동 등록 IdP adopt: 콘솔에서 이미 만들어진 IdP 가 있으면 apply 가
# "already exists" 로 실패한다 — 먼저 state 로 편입한다:
#   terraform import 'module.cognito.aws_cognito_identity_provider.saml["<이름>"]' \
#     <user_pool_id>/<이름>
# attribute_mapping 의 custom:groups 는 AD 그룹 → 팀/역할 해석 소스다.
# ADFS 시기엔 이 경로로 그룹이 들어오고, AICM 이 배포되어 풀 그룹 멤버십이
# 권위가 되면 이 매핑 한 줄을 지워 cutover 한다 (docs/NDS/adfs-sso.md).
resource "aws_cognito_identity_provider" "saml" {
  for_each = var.saml_providers

  user_pool_id  = aws_cognito_user_pool.this.id
  provider_name = each.key
  provider_type = "SAML"

  provider_details = merge(
    each.value.metadata_url != null ? { MetadataURL = each.value.metadata_url } : {},
    each.value.metadata_xml != null ? { MetadataFile = each.value.metadata_xml } : {},
    # 완전 소유 키 — 미선언 시 cognito 파생값/수동 설정을 terraform 이 지우려는
    # 영구 drift 가 생긴다 (특히 IDPSignout 은 실제로 삭제된다 — variables.tf 주석).
    each.value.sso_redirect_binding_uri != null ? { SSORedirectBindingURI = each.value.sso_redirect_binding_uri } : {},
    each.value.slo_redirect_binding_uri != null ? { SLORedirectBindingURI = each.value.slo_redirect_binding_uri } : {},
    each.value.idp_signout != null ? { IDPSignout = tostring(each.value.idp_signout) } : {},
    each.value.active_encryption_certificate != null ? { ActiveEncryptionCertificate = each.value.active_encryption_certificate } : {},
  )

  attribute_mapping = each.value.attribute_mapping
  idp_identifiers   = length(each.value.idp_identifiers) > 0 ? each.value.idp_identifiers : null
}

# ------------------------------------------------------------------------------
# App Client — Public (PKCE 강제), gateway-cli 용
# ------------------------------------------------------------------------------
resource "aws_cognito_user_pool_client" "cli" {
  name         = "${var.project}-${var.environment}-cli"
  user_pool_id = aws_cognito_user_pool.this.id

  # Public client — secret 없음 (PKCE 로 보안)
  generate_secret = false

  # Authorization Code flow (PKCE 강제) + refresh
  allowed_oauth_flows                  = ["code"]
  allowed_oauth_flows_user_pool_client = true
  allowed_oauth_scopes                 = ["openid", "email", "profile"]
  # SAML IdP 가 선언되면 클라이언트 활성화도 코드로 고정 — 콘솔 수동 활성화는
  # 다음 apply 때 ["COGNITO"] 로 revert 되어 hosted UI 의 SAML 버튼이
  # 사라진다. keys() 순서는 맵 키 정렬순이라 apply 간 안정적이다.
  supported_identity_providers = concat(["COGNITO"], keys(var.saml_providers))

  # Callback / logout URLs
  callback_urls = var.callback_urls
  logout_urls   = var.logout_urls

  # Token TTL — 우리 spec 의 권장값
  #
  # id_token: admin-ui 는 이 토큰을 admin_jwt 쿠키로 쓰고 만료를 토큰 exp 에 맞춘다.
  # 1시간이던 것을 12시간으로 올린다 — 콜백의 쿠키 수명 상한(MAX_COOKIE_MAX_AGE)과
  # 동일한 값이며, 그 이상 줘도 쿠키가 12h 에 잘라버리므로 의미가 없다.
  # access_token 은 gateway-cli 가 쓰며 ALLOW_REFRESH_TOKEN_AUTH 로 갱신하므로 1h 유지.
  access_token_validity  = 1  # 1시간
  id_token_validity      = 12 # 12시간 — 하루 업무 세션 동안 재로그인 없게
  refresh_token_validity = 7  # 7일
  token_validity_units {
    access_token  = "hours"
    id_token      = "hours"
    refresh_token = "days"
  }

  # Refresh token rotation
  enable_token_revocation       = true
  prevent_user_existence_errors = "ENABLED"

  # API 호출용 Auth flows (테스트 ROPC 허용)
  explicit_auth_flows = [
    "ALLOW_USER_SRP_AUTH",
    "ALLOW_REFRESH_TOKEN_AUTH",
    "ALLOW_USER_PASSWORD_AUTH", # admin 이 직접 사용자 생성 후 임시 PW 사용
  ]

  read_attributes  = ["email", "email_verified", "name", "custom:groups"]
  write_attributes = ["email", "name", "custom:groups"]
}

# ------------------------------------------------------------------------------
# 사용자 그룹 (terraform 으로 미리 생성, admin 이 사용자를 콘솔에서 추가)
# ------------------------------------------------------------------------------
resource "aws_cognito_user_group" "groups" {
  for_each = toset(var.groups)

  user_pool_id = aws_cognito_user_pool.this.id
  name         = each.value
  description  = "LLM Gateway team mapping group"
}
