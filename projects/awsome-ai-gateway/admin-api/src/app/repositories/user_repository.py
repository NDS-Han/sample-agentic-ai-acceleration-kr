# Copyright 2026 © Amazon.com and Affiliates: This deliverable is considered Developed Content as defined in the AWS Service Terms.

from __future__ import annotations

import uuid
from datetime import datetime
from types import SimpleNamespace

from sqlalchemy import String, all_, and_, any_, bindparam, func, or_, select, update
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import lazyload, selectinload

from app.models.auth import Department, Organization, Team, User, UserRole


def _escape_like(term: str) -> str:
    """LIKE/ILIKE 와일드카드를 리터럴로 이스케이프.

    ⚠️ 이스케이프가 없으면 사용자가 ``%`` 한 글자를 치는 순간 **전체 사용자**가
       매칭된다 — 의도치 않은 전량 스캔이고 결과도 무의미하다. ``_`` 는 임의의 한
       글자라 조용히 오탐을 만든다.

    ``\\`` 자체가 이스케이프 문자이므로 **먼저** 치환해야 한다. 순서를 바꾸면
    ``\\%`` 를 ``\\\\%`` 로 만들지 못해 이스케이프가 풀린다.
    호출부는 ``ilike(..., escape="\\")`` 를 반드시 함께 지정한다.
    """
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class UserRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    # ── Organization ──

    async def get_default_org(self) -> Organization | None:
        stmt = select(Organization).limit(1)
        result = await self._session.execute(stmt)
        return result.scalar_one_or_none()

    async def get_first_org_id(self) -> uuid.UUID | None:
        """org id 만 단건 조회(멤버·부서 그래프 미로드). sync_all 의 팀 캐시가
        신규 부서 생성 시 사용할 org 를 1회 확보하기 위한 경량 경로 —
        ``list_all_orgs`` (부서→팀→멤버 전량 selectinload) 의 OOM 을 회피한다."""
        stmt = select(Organization.id).order_by(Organization.name).limit(1)
        result = await self._session.execute(stmt)
        return result.scalar_one_or_none()

    # ── Department ──

    async def create_department(self, dept: Department) -> Department:
        self._session.add(dept)
        await self._session.flush()
        return dept

    async def get_department(self, dept_id: uuid.UUID) -> Department | None:
        return await self._session.get(Department, dept_id)

    async def get_department_by_name(
        self, org_id: uuid.UUID, name: str
    ) -> Department | None:
        """동일 org 내에서 이름으로 부서 단건 조회.

        OIDC 그룹 매핑 hot path 에서 사용. ``list_all_orgs`` (모든 org + 부서 +
        팀 + 멤버 selectinload) 의 대체 경로로 도입.
        """
        stmt = (
            select(Department)
            .where(Department.org_id == org_id, Department.name == name)
            # 중복이 남아 있을 때도 결정적 승자 — 매 호출 같은 행을 반환한다.
            .order_by(Department.created_at.asc(), Department.id.asc())
            .limit(1)
        )
        result = await self._session.execute(stmt)
        return result.scalar_one_or_none()

    # ── Team ──

    async def create_team(self, team: Team) -> Team:
        self._session.add(team)
        await self._session.flush()
        return team

    async def get_team(self, team_id: uuid.UUID) -> Team | None:
        return await self._session.get(Team, team_id)

    async def get_team_by_dept_and_name(
        self, dept_id: uuid.UUID, name: str
    ) -> Team | None:
        """(dept_id, name) 으로 팀 단건 조회.

        OIDC 그룹 매핑 hot path 에서 사용. ``list_all_teams`` (selectinload 로
        전 팀 + 멤버 fetch) 의 O(N) 경로를 인덱스 기반 단건 조회로 대체.
        """
        stmt = (
            select(Team)
            .where(Team.dept_id == dept_id, Team.name == name)
            # 중복이 남아 있을 때도 결정적 승자 — 매 호출 같은 행을 반환한다.
            .order_by(Team.created_at.asc(), Team.id.asc())
            .limit(1)
        )
        result = await self._session.execute(stmt)
        return result.scalar_one_or_none()

    async def set_leader(self, team_id: uuid.UUID, user_id: uuid.UUID) -> Team | None:
        team = await self.get_team(team_id)
        if team is None:
            return None
        team.leader_user_id = user_id
        return team

    # ── User ──

    async def get_user(
        self, user_id: uuid.UUID, *, for_update: bool = False
    ) -> User | None:
        if not for_update:
            return await self._session.get(User, user_id)
        # populate_existing — identity map 에 올라온 stale 인스턴스를 재사용하면
        # for_update 의 재조회가 우회돼 is_service_account 같은 플래그가 낡은
        # 값으로 읽힌다(mark↔issue 직렬화 경로).
        return await self._session.get(
            User, user_id, with_for_update=True, populate_existing=True
        )

    async def get_by_sso_subject(self, sso_subject: str) -> User | None:
        stmt = select(User).where(User.sso_subject == sso_subject)
        result = await self._session.execute(stmt)
        return result.scalar_one_or_none()

    async def get_by_email(
        self, email: str, *, for_update: bool = False
    ) -> User | None:
        stmt = select(User).where(User.email == email)
        if for_update:
            stmt = stmt.with_for_update()
        result = await self._session.execute(stmt)
        return result.scalar_one_or_none()

    async def create_user(self, user: User) -> User:
        self._session.add(user)
        await self._session.flush()
        return user

    async def flush(self) -> None:
        """Flush pending ORM changes so a failing write surfaces here (e.g. a
        UNIQUE email collision) instead of being deferred to a later commit /
        savepoint release. Lets callers count/act only after a successful flush."""
        await self._session.flush()

    async def update_user_team(self, user_id: uuid.UUID, team_id: uuid.UUID) -> User | None:
        user = await self.get_user(user_id)
        if user is None:
            return None
        user.team_id = team_id
        return user

    async def update_user_role(self, user_id: uuid.UUID, role: UserRole) -> User | None:
        user = await self.get_user(user_id)
        if user is None:
            return None
        user.role = role
        return user

    async def list_all_orgs(self) -> list[Organization]:
        stmt = (
            select(Organization)
            .options(
                selectinload(Organization.departments)
                .selectinload(Department.teams)
                .selectinload(Team.members)
            )
            .order_by(Organization.name)
        )
        result = await self._session.execute(stmt)
        return list(result.scalars().unique().all())

    async def list_org_tree_lite(self) -> list[SimpleNamespace]:
        """조직 트리용 **컬럼 전용** 스냅샷 — ``list_all_orgs`` 와 같은 모양(org.departments
        → dept.teams → team.members)을 ORM 엔티티 없이 만든다.

        ``list_all_orgs`` 는 selectin 연쇄(부서→팀→멤버)에 더해 모델 레벨 selectin 인
        ``User.team`` · (예전엔) ``User.virtual_keys`` 까지 끌어와 6k 사용자 조직에서 VK
        테이블 전체와 엔티티 수만 개를 메모리에 올렸다. 트리는 id·이름·이메일·역할·활성
        여부만 쓴다 — 첫 조직(이름순) 하나에 대해 4개의 컬럼 SELECT 로 끝낸다.
        """
        orgs = (
            await self._session.execute(
                select(Organization.id, Organization.name).order_by(Organization.name).limit(1)
            )
        ).all()
        out: list[SimpleNamespace] = []
        if not orgs:
            return out
        org = orgs[0]
        depts = (
            await self._session.execute(
                select(Department.id, Department.name).where(Department.org_id == org.id)
            )
        ).all()
        dept_ids = [d.id for d in depts]
        teams = (
            await self._session.execute(
                select(Team.id, Team.name, Team.dept_id, Team.leader_user_id).where(
                    Team.dept_id.in_(dept_ids)
                )
            )
        ).all() if dept_ids else []
        members = (
            await self._session.execute(
                select(
                    User.id, User.display_name, User.email, User.saml_email, User.is_active, User.role,
                    User.team_id,
                )
                .join(Team, User.team_id == Team.id)
                .join(Department, Team.dept_id == Department.id)
                .where(Department.org_id == org.id)
            )
        ).all() if teams else []

        by_team: dict = {}
        for m in members:
            by_team.setdefault(m.team_id, []).append(
                SimpleNamespace(
                    id=m.id, display_name=m.display_name, email=m.email, saml_email=m.saml_email,
                    is_active=m.is_active, role=m.role,
                )
            )
        by_dept: dict = {}
        for t in teams:
            by_dept.setdefault(t.dept_id, []).append(
                SimpleNamespace(
                    id=t.id, name=t.name, leader_user_id=t.leader_user_id,
                    members=by_team.get(t.id, []),
                )
            )
        out.append(
            SimpleNamespace(
                id=org.id,
                name=org.name,
                departments=[
                    SimpleNamespace(id=d.id, name=d.name, teams=by_dept.get(d.id, []))
                    for d in depts
                ],
            )
        )
        return out

    async def list_all_teams(self) -> list[Team]:
        stmt = (
            select(Team)
            .options(
                selectinload(Team.members),
                selectinload(Team.department),
            )
            .order_by(Team.name)
        )
        result = await self._session.execute(stmt)
        return list(result.scalars().unique().all())

    async def list_teams_lite(self) -> list[Team]:
        """멤버 미포함 경량 팀 조회. sync_all 의 팀 캐시 구축용 —
        list_all_teams(members selectinload)의 반복 호출로 인한 메모리 폭발을 회피.

        Team.members/department 는 모델 레벨에서 ``lazy="selectin"`` 이므로,
        ``lazyload`` 로 명시적으로 override 하지 않으면 plain select 여도 여전히
        멤버 그래프를 eager-load 한다. (id, dept_id, name 컬럼만 필요.)"""
        stmt = (
            select(Team)
            .options(lazyload(Team.members), lazyload(Team.department))
            .order_by(Team.name)
        )
        result = await self._session.execute(stmt)
        return list(result.scalars().all())

    async def list_departments_lite(self) -> list[Department]:
        """멤버·팀 미포함 경량 부서 조회. sync_all 의 부서 캐시 구축용.

        Department.teams/organization 도 ``lazy="selectin"`` 기본값이라 lazyload
        override 로 eager-load 를 차단한다. (id, name 컬럼만 필요.)"""
        stmt = (
            select(Department)
            .options(lazyload(Department.teams), lazyload(Department.organization))
            .order_by(Department.name)
        )
        result = await self._session.execute(stmt)
        return list(result.scalars().all())

    async def search_users(
        self,
        *,
        term: str,
        is_active: bool | None = True,
        limit: int = 20,
    ) -> list[tuple[uuid.UUID, str, str, UserRole, uuid.UUID | None, str | None, str | None]]:
        """이메일/이름 부분 일치 검색. admin UI 조직 트리의 검색창 전용.

        ``list_users`` 를 재사용하지 않는 이유: ``select(User)`` 는 ORM 엔티티를
        만들면서 모델 레벨 ``lazy="selectin"`` 인 ``User.team`` 을 eager-load 한다.
        검색은 타이핑 **한 글자마다** 호출되는 경로라, 결과 20건에 대해 팀을 끌어오는
        추가 쿼리가 매번 붙는다. 그래서 필요한 컬럼만 SELECT 하고 팀명은 LEFT JOIN 으로
        한 번에 가져온다.

        반환: ``(id, email, display_name, role, team_id, team_name, saml_email)`` 튜플.

        정렬은 prefix 일치를 먼저 노출한다 — "kim" 을 치면 ``kim@…`` 이
        ``akim@…`` 보다 위에 온다. 그 다음 email 사전순으로 안정 정렬한다(같은
        검색어에 대해 결과 순서가 요청마다 흔들리면 키보드 순회가 어긋난다).
        """
        escaped = _escape_like(term)
        pattern = f"%{escaped}%"
        prefix = f"{escaped}%"
        saml_email = func.coalesce(User.saml_email, "")
        stmt = (
            select(
                User.id,
                User.email,
                User.display_name,
                User.role,
                User.team_id,
                Team.name,
                User.saml_email,
            )
            .outerjoin(Team, User.team_id == Team.id)
            .where(
                User.email.ilike(pattern, escape="\\")
                | User.display_name.ilike(pattern, escape="\\")
                | saml_email.ilike(pattern, escape="\\")
            )
        )
        if is_active is not None:
            stmt = stmt.where(User.is_active == is_active)
        stmt = stmt.order_by(
            (
                User.email.ilike(prefix, escape="\\")
                | User.display_name.ilike(prefix, escape="\\")
                | saml_email.ilike(prefix, escape="\\")
            ).desc(),
            User.email,
        ).limit(limit)
        result = await self._session.execute(stmt)
        return [tuple(row) for row in result.all()]  # type: ignore[misc]

    async def prefetch_users_by_subjects(self, subs: set[str]) -> dict[str, dict]:
        """sso_subject 집합에 해당하는 기존 유저의 스칼라 스냅샷을 일괄 조회.

        sync_all 의 유저당 get_by_sso_subject(N+1) 를 1~수 회 배열-바인딩 조회로
        대체한다. ORM 엔티티를 만들지 않고 필요한 컬럼만 SELECT 하여 gate 판정용
        dict 를 반환한다({sso_subject: {id,email,display_name,team_id,role,is_active}}).
        subs 가 크면(수만) 청크로 나눠 조회한다(과대 배열 파라미터 회피).

        포함 매칭이므로 `= ANY(:subs::VARCHAR[])` 를 쓴다(deactivate 의 `!= ALL`
        none-of 와 반대). 배열 단일 파라미터라 요소당 스칼라 바인드 폭발이 없다.
        """
        result: dict[str, dict] = {}
        if not subs:
            return result
        subs_list = list(subs)
        CHUNK = 5000
        for i in range(0, len(subs_list), CHUNK):
            chunk = subs_list[i : i + CHUNK]
            stmt = select(
                User.sso_subject, User.id, User.email, User.display_name,
                User.team_id, User.role, User.is_active, User.team_source,
            ).where(
                User.sso_subject == any_(
                    bindparam("subs", value=chunk, type_=ARRAY(String))
                )
            )
            rows = await self._session.execute(stmt)
            for r in rows:
                result[r.sso_subject] = {
                    "id": r.id, "email": r.email, "display_name": r.display_name,
                    "team_id": r.team_id, "role": r.role, "is_active": r.is_active,
                    "team_source": r.team_source,
                }
        return result

    async def find_missing_oidc_users(
        self, seen_subjects: set[str], provider: str
    ) -> list:
        """sync_all reconcile 비활성화 후보의 경량 조회 — bulk UPDATE 전에 ADMIN
        보호 가드가 후보를 분류할 수 있게 한다. 반환 행은 id/role/is_service_account/
        sso_subject/email/team_id 만 담은 SimpleNamespace(ORM 로드 없음)."""
        if seen_subjects:
            subject_filter = User.sso_subject != all_(
                bindparam("seen", value=list(seen_subjects), type_=ARRAY(String))
            )
        else:
            subject_filter = User.sso_subject.isnot(None)
        stmt = (
            select(
                User.id, User.role, User.is_service_account,
                User.sso_subject, User.email, User.team_id, User.is_active,
            )
            .where(User.provider == provider)
            .where(User.is_active.is_(True))
            .where(subject_filter)
        )
        result = await self._session.execute(stmt)
        return [
            SimpleNamespace(
                id=r.id, role=r.role, is_service_account=r.is_service_account,
                sso_subject=r.sso_subject, email=r.email, team_id=r.team_id,
                is_active=r.is_active,
            )
            for r in result.all()
        ]

    async def deactivate_missing_oidc_users(
        self, seen_subjects: set[str], provider: str,
        exclude_ids: set[uuid.UUID] | None = None,
    ) -> list[uuid.UUID]:
        """provider 유저 중 seen_subjects 에 없고 현재 활성인 유저를 bulk 비활성화.

        sync_all reconcile 전용. ORM 객체를 로드하지 않고 단일 UPDATE 로 처리해
        1만+ 유저 로드 시의 메모리 폭발을 회피한다. 비활성화된 user id 목록을
        반환한다 — 호출자가 이 id 로 VK 폐기(R3-3)를 이어서 수행한다.

        ``exclude_ids`` — ADMIN 보호 가드가 skip 을 결정한 유저. 보호 대상은
        이 UPDATE 에서 빼야 감사 행의 skip 과 실제 DB 상태가 어긋나지 않는다.
        """
        if seen_subjects:
            subject_filter = User.sso_subject != all_(
                bindparam("seen", value=list(seen_subjects), type_=ARRAY(String))
            )
        else:
            subject_filter = User.sso_subject.isnot(None)
        stmt = (
            update(User)
            .where(User.provider == provider)
            .where(User.is_active.is_(True))
            .where(subject_filter)
            .values(is_active=False)
            .returning(User.id)
            .execution_options(synchronize_session=False)
        )
        if exclude_ids:
            stmt = stmt.where(User.id.notin_(list(exclude_ids)))
        result = await self._session.execute(stmt)
        return list(result.scalars().all())

    async def iter_all_users(self) -> list[User]:
        """예산 요약처럼 **전수**가 필요한 집계용 — limit 없이 모든 사용자를 돌려준다.

        ⚠️ `list_users(limit=N)` 을 크게 잡아 쓰지 말 것. 그건 `created_at desc` 로 정렬한
        뒤 앞에서 N 개만 자르므로, **N 번째 이후 사용자가 조용히 사라진다.** 실제로 예산
        요약이 `list_users(limit=500)` 이라 가입이 오래된 사용자의 예산 행이 통째로 빠진
        채 사용률이 계산됐다 — 화면에 오류 없이 틀린 비율이 떴다.

        ⚠️ `cursor` 페이징으로 우회하는 것도 비효율이다. 커서는 이제
        ``(created_at, id)`` 복합 키라 정확하지만, 요약에는 어차피 전수가 필요해
        N 페이지 순회는 왕복만 늘린다.

        전수 로드가 안전한 근거: 이 메서드는 관리자 화면의 요약 집계에서만 쓰이고,
        auth.users 는 조직 구성원 수(수천 규모) 상한이라 목록 자체가 크지 않다. 사용자가
        수십만 규모가 되면 이 집계를 SQL 쪽 GROUP BY 로 옮겨야 한다 —
        `/admin/dashboard/kpi` 가 이미 그 방식이다(합계만 필요할 때는 그쪽을 쓸 것).
        """
        result = await self._session.execute(
            select(User).order_by(User.created_at.desc())
        )
        return list(result.scalars().all())

    async def list_users(
        self,
        *,
        team_id: uuid.UUID | None = None,
        department_id: uuid.UUID | None = None,
        is_active: bool | None = None,
        email: str | None = None,
        cursor: tuple[datetime, uuid.UUID] | None = None,
        legacy_id_cursor: uuid.UUID | None = None,
        limit: int = 50,
    ) -> list[User]:
        # created_at 은 같은 시각(동시 bulk insert·seed)이 겹칠 수 있어 id 로
        # 타이브레이크 — 커서 조건과 정렬 키가 같아야 keyset 이 성립한다.
        stmt = select(User).order_by(User.created_at.desc(), User.id.desc())
        if team_id:
            stmt = stmt.where(User.team_id == team_id)
        if department_id:
            stmt = stmt.join(Team, User.team_id == Team.id).where(Team.dept_id == department_id)
        if is_active is not None:
            stmt = stmt.where(User.is_active == is_active)
        if email:
            # email 은 unique 컬럼 → exact 매칭(0/1건). DB 는 email 을 정규화 없이
            # Cognito 값 그대로 저장하므로 대소문자 무시(lower) 비교.
            stmt = stmt.where(func.lower(User.email) == email.lower())
        if cursor is not None:
            c_ts, c_id = cursor
            stmt = stmt.where(
                or_(
                    User.created_at < c_ts,
                    and_(User.created_at == c_ts, User.id < c_id),
                )
            )
        elif legacy_id_cursor is not None:
            # 구 형식(bare UUID) 커서 — 배포 중 스크롤 호환. 정렬 키와 어긋난
            # 조건이라 근사치지만, 거부하는 것보다 낫다.
            stmt = stmt.where(User.id < legacy_id_cursor)
        stmt = stmt.limit(limit)
        result = await self._session.execute(stmt)
        return list(result.scalars().all())

