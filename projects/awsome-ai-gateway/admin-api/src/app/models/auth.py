# Copyright 2026 © Amazon.com and Affiliates: This deliverable is considered Developed Content as defined in the AWS Service Terms.

from __future__ import annotations

import enum
import uuid
from datetime import datetime

from sqlalchemy import (
    ARRAY,
    Boolean,
    DateTime,
    Enum,
    ForeignKey,
    Integer,
    LargeBinary,
    String,
    Text,
    Uuid,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.sql import func

from app.models.base import Base


class UserRole(str, enum.Enum):
    ADMIN = "ADMIN"
    TEAM_LEADER = "TEAM_LEADER"
    DEVELOPER = "DEVELOPER"


class KeyStatus(str, enum.Enum):
    ACTIVE = "ACTIVE"
    EXPIRED = "EXPIRED"
    REVOKED = "REVOKED"


class RotationScope(str, enum.Enum):
    GLOBAL = "GLOBAL"
    TEAM = "TEAM"
    USER = "USER"


# ── Organization ──


class Organization(Base):
    __tablename__ = "organizations"
    __table_args__ = {"schema": "auth"}

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    departments: Mapped[list[Department]] = relationship(back_populates="organization", lazy="selectin")


# ── Department ──


class Department(Base):
    __tablename__ = "departments"
    __table_args__ = {"schema": "auth"}

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("auth.organizations.id"), nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    organization: Mapped[Organization] = relationship(back_populates="departments", lazy="selectin")
    teams: Mapped[list[Team]] = relationship(back_populates="department", lazy="selectin")


# ── Team ──


class Team(Base):
    __tablename__ = "teams"
    __table_args__ = {"schema": "auth"}

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    dept_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("auth.departments.id"), nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    leader_user_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("auth.users.id"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    department: Mapped[Department] = relationship(back_populates="teams", lazy="selectin")
    members: Mapped[list[User]] = relationship(
        back_populates="team", foreign_keys="User.team_id", lazy="selectin"
    )


# ── User ──


class User(Base):
    __tablename__ = "users"
    __table_args__ = {"schema": "auth"}

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    team_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("auth.teams.id"), nullable=True)
    email: Mapped[str] = mapped_column(String(320), unique=True, nullable=False)
    # Last email asserted by a SAML sign-in. Used by user and usage reporting.
    saml_email: Mapped[str | None] = mapped_column(String(320), nullable=True)
    display_name: Mapped[str] = mapped_column(String(255), nullable=False)
    role: Mapped[UserRole] = mapped_column(Enum(UserRole, name="user_role", schema="auth", create_type=False), nullable=False, default=UserRole.DEVELOPER)
    sso_subject: Mapped[str] = mapped_column(String(512), unique=True, nullable=False)
    # Auth origin: 'sts' (legacy) or 'oidc:<idp>' (예: 'oidc:keycloak').
    # 마이그레이션 0002 에서 NOT NULL DEFAULT 'sts' 로 추가. 다중 IDP 동시 운영 시 식별자.
    provider: Mapped[str] = mapped_column(String(64), nullable=False, default="sts", server_default="sts")
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    #: 마지막 팀 배정의 출처 — 'sync'(OIDC/cognito 동기)면 다음 동기가 그룹
    #: 유도 팀으로 갱신할 수 있고, 'manual'(관리자 transfer_user)이면 동기가
    #: 건드리지 않는다. 이 표지가 없을 때 로그인/싱크가 수동 배정을 되돌리며
    #: 이관 부수효과(개별 예산·RL 비활성)를 다시 발화했다(migration 0048).
    team_source: Mapped[str] = mapped_column(
        String(16), nullable=False, default="sync", server_default="sync"
    )
    #: 서비스 계정 표지 — 관리자가 admin-ui 에서 설정(migration 0050).
    #: True 인 계정에만 ``issue_key(kind="service")`` 로 장기 VK 를 발급할 수
    #: 있고, 반대로 이 계정들은 exchange/sts 경로의 단기키 발급이 거부된다.
    is_service_account: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    team: Mapped[Team | None] = relationship(back_populates="members", foreign_keys=[team_id], lazy="selectin")
    #: ⚠️ lazy="raise" — 예전 "selectin" 은 ``select(User)`` 마다 그 사용자들의 **모든** VK 행
    #: (폐기·만료 이력 포함)을 추가 SELECT 로 끌어왔다. 조직 트리(6k 사용자)·팀 멤버 로딩·
    #: 예산 화면이 매번 VK 테이블 전체를 읽었다. 읽는 코드가 없으므로 접근 자체를 금지해
    #: 다시 생기지 않게 한다 — 필요하면 쿼리에서 ``selectinload(User.virtual_keys)`` 로 명시.
    #: passive_deletes: User 삭제 시 VK 를 읽어 FK 를 NULL 로 바꾸려 하지 않는다(FK 는
    #: NOT NULL 이라 어차피 DB 가 거절 — raise 로더를 건드리지 않게).
    virtual_keys: Mapped[list[VirtualKey]] = relationship(
        back_populates="user", foreign_keys="VirtualKey.user_id", lazy="raise",
        passive_deletes=True,
    )


# ── VirtualKey ──


class VirtualKey(Base):
    __tablename__ = "virtual_keys"
    __table_args__ = {"schema": "auth"}

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("auth.users.id"), nullable=False)
    key_value_encrypted: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    #: sha256(raw_key) — 폐기/로테이션/repair 가 복호화 없이 Redis 키를 구하도록
    #: 발급 시 함께 저장(0056). 구 키는 라이프사이클 터치 시 지연 백필.
    key_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    key_prefix: Mapped[str] = mapped_column(String(16), nullable=False)
    status: Mapped[KeyStatus] = mapped_column(
        Enum(KeyStatus, name="key_status", schema="auth", create_type=False), nullable=False, default=KeyStatus.ACTIVE
    )
    issued_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    #: 발급 경로 구분 — 'exchange'(OIDC) | 'sts'(CLI) | 'internal'(dev test) |
    #: 'service'(서비스 계정 장기키, /admin/keys). issue_key 가 kind ↔
    #: is_service_account 조합을 강제한다(migration 0050).
    kind: Mapped[str] = mapped_column(
        String(32), nullable=False, default="exchange", server_default="exchange"
    )
    issued_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("auth.users.id"), nullable=True
    )
    issued_via_service_token: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("auth.service_tokens.id"), nullable=True
    )
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_by: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("auth.users.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    #: lazy="raise" — VK 목록·폐기·로테이션이 VK 마다 소유자 User(+ 그 User 의 team, 그 team 의
    #: members …)를 selectin 연쇄로 읽던 경로를 끊는다. 소유자 정보는 쿼리에서 JOIN 한다.
    user: Mapped[User] = relationship(back_populates="virtual_keys", foreign_keys=[user_id], lazy="raise")


# ── RotationPolicy ──


class RotationPolicy(Base):
    __tablename__ = "rotation_policies"
    __table_args__ = {"schema": "auth"}

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    scope: Mapped[RotationScope] = mapped_column(Enum(RotationScope, name="rotation_scope", schema="auth", create_type=False), nullable=False)
    scope_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    expiry_days: Mapped[int] = mapped_column(Integer, nullable=False, default=90)
    auto_renew: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    notify_days_before: Mapped[list[int]] = mapped_column(ARRAY(Integer), nullable=False, default=[7, 1])
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_by: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("auth.users.id"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


# ── AdminJWTConfig ──


class AdminJWTConfig(Base):
    __tablename__ = "admin_jwt_configs"
    __table_args__ = {"schema": "auth"}

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    issuer: Mapped[str] = mapped_column(String(512), nullable=False)
    audience: Mapped[str] = mapped_column(String(512), nullable=False)
    public_key_pem: Mapped[str] = mapped_column(Text, nullable=False)
    algorithm: Mapped[str] = mapped_column(String(16), nullable=False, default="RS256")
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


# ── UserAllowedClient ──


class UserAllowedClient(Base):
    __tablename__ = "user_allowed_clients"
    __table_args__ = {"schema": "auth"}

    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("auth.users.id", ondelete="CASCADE"), primary_key=True
    )
    client: Mapped[str] = mapped_column(String(32), primary_key=True)
    created_by: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("auth.users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


# ── TeamAllowedClient / OrgAllowedClient ──
# user_allowed_clients 의 상위 정책 — 우선순위 user > team > org > 제한없음
# (alembic 0038, model 의 team_allowed_models 상속 구조와 동일 의미론).


class TeamAllowedClient(Base):
    __tablename__ = "team_allowed_clients"
    __table_args__ = {"schema": "auth"}

    team_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("auth.teams.id", ondelete="CASCADE"), primary_key=True
    )
    client: Mapped[str] = mapped_column(String(32), primary_key=True)
    created_by: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("auth.users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class OrgAllowedClient(Base):
    __tablename__ = "org_allowed_clients"
    __table_args__ = {"schema": "auth"}

    org_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("auth.organizations.id", ondelete="CASCADE"), primary_key=True
    )
    client: Mapped[str] = mapped_column(String(32), primary_key=True)
    created_by: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("auth.users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


# ── ServiceToken ──


class ServiceToken(Base):
    __tablename__ = "service_tokens"
    __table_args__ = {"schema": "auth"}

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    token_prefix: Mapped[str] = mapped_column(String(16), nullable=False)
    created_by: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("auth.users.id"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    rotated_from: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("auth.service_tokens.id"), nullable=True
    )
