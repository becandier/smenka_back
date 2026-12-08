"""checklist_notifications: планирование заданий (R1), отправка Beat-задачей (R2),
уведомление о закрытии смены с невыполненными обязательными (R3), руководители
(R4) и тексты.

Sync-логика (`dispatch_due_jobs`, `manager_user_ids`,
`notify_shift_checklists_incomplete`, `_finalize_shift_checklists_sync`)
вызывается через `AsyncSession.run_sync` на той же SAVEPOINT-сессии теста —
это тот же код, что выполняет Celery-воркер, без реального коммита. Обёртки
Celery-задач с реальным коммитом покрыты в `tests/test_tasks.py`.
"""

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.app.core.security import hash_password
from src.app.models.access_profile import OrganizationAccessProfile
from src.app.models.checklist import (
    ChecklistInstance,
    ChecklistInstanceStatus,
    ChecklistMemberOverride,
    ChecklistTemplate,
    ChecklistTemplateItem,
    ChecklistType,
    OverrideType,
)
from src.app.models.checklist_notification import (
    ChecklistNotificationAnchor,
    ChecklistNotificationJob,
    ChecklistNotificationJobStatus,
    ChecklistNotificationRecipient,
    ChecklistNotificationRule,
)
from src.app.models.notification import Notification
from src.app.models.organization import MemberRole, Organization, OrganizationMember
from src.app.models.organization_settings import OrganizationSettings
from src.app.models.shift import Shift, ShiftStatus
from src.app.models.subscription import Subscription
from src.app.models.user import User
from src.app.models.work_location import WorkLocation
from src.app.services import checklist_notification
from src.app.services.checklist_instance import (
    create_instances_for_shift,
    finalize_shift_checklists,
)
from src.app.services.checklist_notification import (
    FinalizedInstance,
    compute_due_at,
    dispatch_due_jobs,
    manager_user_ids,
    notify_shift_checklists_incomplete,
)
from src.app.services.entitlements import GRACE_DAYS
from src.app.services.shift import finish_shift
from src.app.tasks.shifts import _finalize_shift_checklists_sync

PASSWORD = "Test1234"
# 10:00 по Москве, 8 декабря.
NOW = datetime(2026, 12, 8, 7, 0, tzinfo=UTC)
# 09:00 по Москве того же дня.
SHIFT_START = datetime(2026, 12, 8, 6, 0, tzinfo=UTC)

AFTER = ChecklistNotificationAnchor.after_start
BEFORE = ChecklistNotificationAnchor.before_end
EMPLOYEE = ChecklistNotificationRecipient.employee
MANAGERS = ChecklistNotificationRecipient.managers


# --- Фабрики ------------------------------------------------------------------


async def _user(db: AsyncSession, name: str, email: str | None = None) -> User:
    user = User(
        id=uuid.uuid4(),
        email=email or f"cn-{uuid.uuid4().hex[:10]}@example.com",
        password_hash=hash_password(PASSWORD),
        name=name,
        is_verified=True,
    )
    db.add(user)
    await db.flush()
    return user


async def _member(
    db: AsyncSession,
    org: Organization,
    user: User,
    *,
    role: MemberRole = MemberRole.employee,
    permissions: dict[str, str] | None = None,
    profile_deleted: bool = False,
    display_name: str | None = None,
) -> OrganizationMember:
    profile_id = None
    if permissions is not None:
        profile = OrganizationAccessProfile(
            organization_id=org.id,
            name=f"Профиль {uuid.uuid4().hex[:6]}",
            permissions=permissions,
            is_deleted=profile_deleted,
        )
        db.add(profile)
        await db.flush()
        profile_id = profile.id
    member = OrganizationMember(
        organization_id=org.id,
        user_id=user.id,
        role=role,
        access_profile_id=profile_id,
        display_name=display_name,
    )
    db.add(member)
    await db.flush()
    return member


@dataclass
class Env:
    org: Organization
    settings: OrganizationSettings
    owner: User
    admin: User
    employee: User
    member: OrganizationMember
    location: WorkLocation


async def _env(db: AsyncSession, *, timezone: str = "Europe/Moscow") -> Env:
    owner = await _user(db, "Владелец")
    org = Organization(name="Кофейня", owner_id=owner.id, timezone=timezone)
    db.add(org)
    await db.flush()
    settings = OrganizationSettings(organization_id=org.id, checklist_grace_minutes=0)
    db.add(settings)
    admin = await _user(db, "Админ")
    await _member(db, org, admin, role=MemberRole.admin)
    employee = await _user(db, "Иван Петров")
    member = await _member(db, org, employee)
    location = WorkLocation(
        organization_id=org.id, name="Центр", latitude=55.75, longitude=37.61, radius_meters=200
    )
    db.add(location)
    await db.flush()
    return Env(org, settings, owner, admin, employee, member, location)


async def _shift(
    db: AsyncSession,
    env: Env,
    *,
    user: User | None = None,
    started_at: datetime = SHIFT_START,
    status: ShiftStatus = ShiftStatus.active,
    finished_at: datetime | None = None,
    scheduled_start_at: datetime | None = None,
    scheduled_end_at: datetime | None = None,
    with_location: bool = True,
    organization: Organization | None = None,
) -> Shift:
    org = organization or env.org
    shift = Shift(
        user_id=(user or env.employee).id,
        organization_id=org.id,
        work_location_id=env.location.id if with_location else None,
        started_at=started_at,
        status=status,
        finished_at=finished_at,
        scheduled_start_at=scheduled_start_at,
        scheduled_end_at=scheduled_end_at,
    )
    db.add(shift)
    await db.flush()
    return shift


async def _instance(
    db: AsyncSession,
    shift: Shift,
    *,
    name: str = "Открытие",
    status: ChecklistInstanceStatus = ChecklistInstanceStatus.pending,
    is_required: bool = True,
    template: ChecklistTemplate | None = None,
    created_at: datetime | None = None,
) -> ChecklistInstance:
    instance = ChecklistInstance(
        shift_id=shift.id,
        template_id=template.id if template is not None else None,
        name=name,
        type=ChecklistType.shift_start,
        is_required=is_required,
        status=status,
    )
    if created_at is not None:
        instance.created_at = created_at
    db.add(instance)
    await db.flush()
    return instance


async def _template(
    db: AsyncSession,
    env: Env,
    *,
    name: str = "Открытие",
    rules: Sequence[tuple[ChecklistNotificationAnchor, int, ChecklistNotificationRecipient]] = (),
    required_item: bool = True,
    assign_to: OrganizationMember | None = None,
) -> tuple[ChecklistTemplate, list[ChecklistNotificationRule]]:
    template = ChecklistTemplate(
        organization_id=env.org.id,
        name=name,
        type=ChecklistType.shift_start,
        is_required=True,
    )
    db.add(template)
    await db.flush()
    db.add(ChecklistTemplateItem(template_id=template.id, text="Пункт", is_required=required_item))
    if assign_to is not None:
        db.add(
            ChecklistMemberOverride(
                template_id=template.id, member_id=assign_to.id, override_type=OverrideType.add
            )
        )
    created = []
    for position, (anchor, offset, recipient) in enumerate(rules):
        rule = ChecklistNotificationRule(
            template_id=template.id,
            anchor=anchor,
            offset_minutes=offset,
            recipient=recipient,
            position=position,
        )
        db.add(rule)
        created.append(rule)
    await db.flush()
    return template, created


async def _job(
    db: AsyncSession,
    env: Env,
    instance: ChecklistInstance,
    *,
    recipient: ChecklistNotificationRecipient = EMPLOYEE,
    due_at: datetime = NOW - timedelta(minutes=1),
    with_rule: bool = True,
) -> ChecklistNotificationJob:
    rule_id = None
    if with_rule:
        _, [rule] = await _template(
            db, env, name=f"T{uuid.uuid4().hex[:4]}", rules=[(AFTER, 60, recipient)]
        )
        rule_id = rule.id
    job = ChecklistNotificationJob(
        organization_id=env.org.id,
        checklist_instance_id=instance.id,
        rule_id=rule_id,
        recipient=recipient,
        anchor=AFTER,
        offset_minutes=60,
        due_at=due_at,
        status=ChecklistNotificationJobStatus.pending,
    )
    db.add(job)
    await db.flush()
    return job


async def _notifications(db: AsyncSession, type_: str | None = None) -> list[Notification]:
    query = select(Notification).order_by(Notification.created_at)
    if type_ is not None:
        query = query.where(Notification.type == type_)
    return list((await db.execute(query)).scalars().all())


async def _jobs(db: AsyncSession, instance: ChecklistInstance) -> list[ChecklistNotificationJob]:
    result = await db.execute(
        select(ChecklistNotificationJob)
        .where(ChecklistNotificationJob.checklist_instance_id == instance.id)
        .order_by(ChecklistNotificationJob.due_at)
    )
    return list(result.scalars().all())


async def _dispatch(db: AsyncSession, now: datetime = NOW) -> Any:
    return await db.run_sync(dispatch_due_jobs, now=now)


async def _suspend(db: AsyncSession, org: Organization) -> None:
    db.add(
        Subscription(
            organization_id=org.id,
            plan_code="premium",
            status="active",
            current_period_start=NOW - timedelta(days=60),
            current_period_end=NOW - timedelta(days=GRACE_DAYS + 5),
        )
    )
    await db.flush()


# --- R1. Планирование ---------------------------------------------------------


class TestComputeDueAt:
    PLAN_START = datetime(2026, 12, 8, 6, 0, tzinfo=UTC)
    PLAN_END = datetime(2026, 12, 8, 15, 0, tzinfo=UTC)

    def test_after_start_early_start_counts_from_plan(self) -> None:
        due = compute_due_at(
            AFTER,
            60,
            started_at=self.PLAN_START - timedelta(minutes=10),
            scheduled_start_at=self.PLAN_START,
            scheduled_end_at=self.PLAN_END,
        )
        assert due == self.PLAN_START + timedelta(minutes=60)

    def test_after_start_late_start_counts_from_fact(self) -> None:
        late = self.PLAN_START + timedelta(minutes=25)
        due = compute_due_at(
            AFTER,
            60,
            started_at=late,
            scheduled_start_at=self.PLAN_START,
            scheduled_end_at=self.PLAN_END,
        )
        assert due == late + timedelta(minutes=60)

    def test_after_start_without_schedule_counts_from_fact(self) -> None:
        started = self.PLAN_START + timedelta(minutes=7)
        due = compute_due_at(
            AFTER, 30, started_at=started, scheduled_start_at=None, scheduled_end_at=None
        )
        assert due == started + timedelta(minutes=30)

    def test_before_end_with_schedule(self) -> None:
        due = compute_due_at(
            BEFORE,
            45,
            started_at=self.PLAN_START,
            scheduled_start_at=self.PLAN_START,
            scheduled_end_at=self.PLAN_END,
        )
        assert due == self.PLAN_END - timedelta(minutes=45)

    def test_before_end_without_schedule_no_job(self) -> None:
        assert (
            compute_due_at(
                BEFORE,
                45,
                started_at=self.PLAN_START,
                scheduled_start_at=None,
                scheduled_end_at=None,
            )
            is None
        )

    @pytest.mark.parametrize("offset", [9 * 60, 9 * 60 + 1, 1440])
    def test_before_end_not_after_start_no_job(self, offset: int) -> None:
        # План 09:00–18:00 МСК, старт ровно в 09:00: за 9 ч до конца = старт.
        assert (
            compute_due_at(
                BEFORE,
                offset,
                started_at=self.PLAN_START,
                scheduled_start_at=self.PLAN_START,
                scheduled_end_at=self.PLAN_END,
            )
            is None
        )


class TestPlanning:
    async def test_jobs_created_from_rules_snapshot(self, db_session: AsyncSession) -> None:
        env = await _env(db_session)
        await _template(
            db_session,
            env,
            rules=[(AFTER, 60, EMPLOYEE), (AFTER, 120, MANAGERS), (BEFORE, 30, MANAGERS)],
            assign_to=env.member,
        )
        late = SHIFT_START + timedelta(minutes=20)
        shift = await _shift(
            db_session,
            env,
            started_at=late,
            scheduled_start_at=SHIFT_START,
            scheduled_end_at=SHIFT_START + timedelta(hours=9),
        )
        [instance] = await create_instances_for_shift(db_session, shift, env.member)

        jobs = await _jobs(db_session, instance)
        assert [(j.anchor, j.offset_minutes, j.recipient, j.due_at) for j in jobs] == [
            (AFTER, 60, EMPLOYEE, late + timedelta(minutes=60)),
            (AFTER, 120, MANAGERS, late + timedelta(minutes=120)),
            (BEFORE, 30, MANAGERS, SHIFT_START + timedelta(hours=9) - timedelta(minutes=30)),
        ]
        assert all(j.status == ChecklistNotificationJobStatus.pending for j in jobs)
        assert all(j.organization_id == env.org.id for j in jobs)
        assert all(j.rule_id is not None for j in jobs)

    async def test_early_start_counts_from_plan(self, db_session: AsyncSession) -> None:
        env = await _env(db_session)
        await _template(db_session, env, rules=[(AFTER, 60, EMPLOYEE)], assign_to=env.member)
        shift = await _shift(
            db_session,
            env,
            started_at=SHIFT_START - timedelta(minutes=15),
            scheduled_start_at=SHIFT_START,
            scheduled_end_at=SHIFT_START + timedelta(hours=9),
        )
        [instance] = await create_instances_for_shift(db_session, shift, env.member)
        [job] = await _jobs(db_session, instance)
        assert job.due_at == SHIFT_START + timedelta(minutes=60)

    async def test_shift_without_schedule(self, db_session: AsyncSession) -> None:
        env = await _env(db_session)
        await _template(
            db_session,
            env,
            rules=[(AFTER, 60, EMPLOYEE), (BEFORE, 30, MANAGERS)],
            assign_to=env.member,
        )
        shift = await _shift(db_session, env)
        [instance] = await create_instances_for_shift(db_session, shift, env.member)
        # before_end без графика — задания нет.
        [job] = await _jobs(db_session, instance)
        assert (job.anchor, job.due_at) == (AFTER, SHIFT_START + timedelta(minutes=60))

    async def test_before_end_due_not_after_start_skipped(self, db_session: AsyncSession) -> None:
        env = await _env(db_session)
        await _template(db_session, env, rules=[(BEFORE, 600, MANAGERS)], assign_to=env.member)
        shift = await _shift(
            db_session,
            env,
            scheduled_start_at=SHIFT_START,
            scheduled_end_at=SHIFT_START + timedelta(hours=9),
        )
        [instance] = await create_instances_for_shift(db_session, shift, env.member)
        assert await _jobs(db_session, instance) == []

    async def test_completed_instance_no_jobs(self, db_session: AsyncSession) -> None:
        env = await _env(db_session)
        await _template(
            db_session,
            env,
            rules=[(AFTER, 60, EMPLOYEE)],
            required_item=False,
            assign_to=env.member,
        )
        shift = await _shift(db_session, env)
        [instance] = await create_instances_for_shift(db_session, shift, env.member)
        assert instance.status == ChecklistInstanceStatus.completed
        assert await _jobs(db_session, instance) == []

    async def test_template_without_rules_no_jobs(self, db_session: AsyncSession) -> None:
        env = await _env(db_session)
        await _template(db_session, env, assign_to=env.member)
        shift = await _shift(db_session, env)
        [instance] = await create_instances_for_shift(db_session, shift, env.member)
        assert await _jobs(db_session, instance) == []

    async def test_personal_shift_no_jobs(self, db_session: AsyncSession) -> None:
        env = await _env(db_session)
        await _template(db_session, env, rules=[(AFTER, 60, EMPLOYEE)], assign_to=env.member)
        shift = Shift(user_id=env.employee.id, organization_id=None, started_at=SHIFT_START)
        db_session.add(shift)
        await db_session.flush()
        assert await create_instances_for_shift(db_session, shift, env.member) == []
        count = (await db_session.execute(select(ChecklistNotificationJob))).scalars().all()
        assert count == []

    async def test_rule_changes_do_not_touch_created_jobs(self, db_session: AsyncSession) -> None:
        env = await _env(db_session)
        _, [rule] = await _template(
            db_session, env, rules=[(AFTER, 60, EMPLOYEE)], assign_to=env.member
        )
        shift = await _shift(db_session, env)
        [instance] = await create_instances_for_shift(db_session, shift, env.member)
        rule.offset_minutes = 5
        await db_session.flush()
        [job] = await _jobs(db_session, instance)
        assert (job.offset_minutes, job.due_at) == (60, SHIFT_START + timedelta(minutes=60))

    async def test_start_shift_via_api_schedules_job(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        env = await _env(db_session)
        email = f"cn-api-{uuid.uuid4().hex[:6]}@example.com"
        worker = await _user(db_session, "Работник", email=email)
        worker_member = await _member(db_session, env.org, worker)
        await _template(db_session, env, rules=[(AFTER, 45, EMPLOYEE)], assign_to=worker_member)
        await db_session.commit()

        login = await client.post(
            "/api/v1/auth/login", json={"email": email, "password": PASSWORD}
        )
        headers = {"Authorization": f"Bearer {login.json()['data']['access_token']}"}
        resp = await client.post(
            "/api/v1/shifts/start", headers=headers, json={"organization_id": str(env.org.id)}
        )
        assert resp.status_code == 201, resp.text
        shift_id = uuid.UUID(resp.json()["data"]["id"])

        [instance] = (
            (
                await db_session.execute(
                    select(ChecklistInstance).where(ChecklistInstance.shift_id == shift_id)
                )
            )
            .scalars()
            .all()
        )
        shift = await db_session.get(Shift, shift_id)
        assert shift is not None
        [job] = await _jobs(db_session, instance)
        assert job.due_at == shift.started_at + timedelta(minutes=45)
        assert job.recipient == EMPLOYEE


# --- R4. Руководители ---------------------------------------------------------


class TestManagers:
    async def test_owner_admin_and_profile_with_checklist_instances(
        self, db_session: AsyncSession
    ) -> None:
        env = await _env(db_session)
        viewer = await _user(db_session, "Наблюдатель")
        await _member(db_session, env.org, viewer, permissions={"checklist_instances": "view"})
        templater = await _user(db_session, "Шаблонщик")
        await _member(
            db_session, env.org, templater, permissions={"checklist_templates": "manage"}
        )
        stale = await _user(db_session, "Удалённый профиль")
        await _member(
            db_session,
            env.org,
            stale,
            permissions={"checklist_instances": "view"},
            profile_deleted=True,
        )
        plain = await _user(db_session, "Без профиля")
        await _member(db_session, env.org, plain)
        # Права в чужой организации не делают руководителем этой.
        other_owner = await _user(db_session, "Чужой владелец")
        other_org = Organization(name="Чужая", owner_id=other_owner.id)
        db_session.add(other_org)
        await db_session.flush()
        outsider = await _user(db_session, "Чужой админ")
        await _member(db_session, other_org, outsider, role=MemberRole.admin)

        ids = await db_session.run_sync(manager_user_ids, env.org)
        assert set(ids) == {env.owner.id, env.admin.id, viewer.id}

        ids = await db_session.run_sync(manager_user_ids, env.org, exclude_user_id=env.admin.id)
        assert set(ids) == {env.owner.id, viewer.id}


# --- R2. Отправка -------------------------------------------------------------


class TestDispatch:
    async def test_employee_reminder_sent(self, db_session: AsyncSession) -> None:
        env = await _env(db_session)
        shift = await _shift(db_session, env)
        instance = await _instance(db_session, shift)
        job = await _job(db_session, env, instance, recipient=EMPLOYEE)

        stats = await _dispatch(db_session)
        assert (stats.processed, stats.sent, stats.skipped, stats.notifications) == (1, 1, 0, 1)
        assert job.status == ChecklistNotificationJobStatus.sent
        assert job.skip_reason is None
        assert job.processed_at == NOW

        [n] = await _notifications(db_session)
        assert n.user_id == env.employee.id
        assert n.organization_id == env.org.id
        assert n.type == "checklist_reminder"
        assert n.title == "Заполните чек-лист «Открытие»"
        assert n.body == "Смена с 09:00 · Точка «Центр»"
        assert n.payload == {
            "organization_id": str(env.org.id),
            "shift_id": str(shift.id),
            "checklist_instance_ids": [str(instance.id)],
            "template_ids": [],
            "employee_user_id": str(env.employee.id),
            "employee_member_id": str(env.member.id),
        }

    async def test_managers_overdue_sent_without_shift_user(
        self, db_session: AsyncSession
    ) -> None:
        env = await _env(db_session)
        viewer = await _user(db_session, "Наблюдатель")
        await _member(db_session, env.org, viewer, permissions={"checklist_instances": "view"})
        templater = await _user(db_session, "Шаблонщик")
        await _member(db_session, env.org, templater, permissions={"checklist_templates": "view"})
        # Пользователь смены — сам администратор: себе эскалацию не получает.
        shift = await _shift(db_session, env, user=env.admin, with_location=False)
        template, _ = await _template(db_session, env)
        instance = await _instance(db_session, shift, template=template)
        await _job(db_session, env, instance, recipient=MANAGERS)

        stats = await _dispatch(db_session)
        assert (stats.sent, stats.notifications) == (1, 2)
        notifications = await _notifications(db_session, "checklist_overdue")
        assert {n.user_id for n in notifications} == {env.owner.id, viewer.id}
        n = notifications[0]
        assert n.title == "Чек-лист не выполнен"
        assert n.body == "Админ не выполнил чек-лист «Открытие» — смена с 09:00"
        assert n.payload is not None
        assert n.payload["template_ids"] == [str(template.id)]

    async def test_rerun_does_not_duplicate(self, db_session: AsyncSession) -> None:
        env = await _env(db_session)
        shift = await _shift(db_session, env)
        instance = await _instance(db_session, shift)
        await _job(db_session, env, instance, recipient=MANAGERS)

        first = await _dispatch(db_session)
        second = await _dispatch(db_session, NOW + timedelta(minutes=5))
        assert (first.processed, first.notifications) == (1, 2)
        assert second.processed == 0
        assert len(await _notifications(db_session)) == 2

    async def test_future_job_not_processed(self, db_session: AsyncSession) -> None:
        env = await _env(db_session)
        shift = await _shift(db_session, env)
        instance = await _instance(db_session, shift)
        job = await _job(db_session, env, instance, due_at=NOW + timedelta(minutes=1))
        stats = await _dispatch(db_session)
        assert stats.processed == 0
        assert job.status == ChecklistNotificationJobStatus.pending

    async def test_overdue_job_after_downtime_still_sent(self, db_session: AsyncSession) -> None:
        env = await _env(db_session)
        shift = await _shift(db_session, env)
        instance = await _instance(db_session, shift)
        job = await _job(db_session, env, instance, due_at=NOW - timedelta(hours=3))
        await _dispatch(db_session)
        assert job.status == ChecklistNotificationJobStatus.sent

    async def _skipped(
        self, db_session: AsyncSession, job: ChecklistNotificationJob
    ) -> str | None:
        stats = await _dispatch(db_session)
        assert (stats.processed, stats.skipped, stats.notifications) == (1, 1, 0)
        assert job.status == ChecklistNotificationJobStatus.skipped
        assert job.processed_at == NOW
        assert await _notifications(db_session) == []
        return job.skip_reason

    async def test_skip_rule_deleted(self, db_session: AsyncSession) -> None:
        env = await _env(db_session)
        shift = await _shift(db_session, env)
        instance = await _instance(db_session, shift)
        job = await _job(db_session, env, instance)
        rule = await db_session.get(ChecklistNotificationRule, job.rule_id)
        await db_session.delete(rule)
        await db_session.flush()
        await db_session.refresh(job)
        assert job.rule_id is None  # ON DELETE SET NULL
        assert await self._skipped(db_session, job) == "rule_deleted"

    async def test_skip_completed(self, db_session: AsyncSession) -> None:
        env = await _env(db_session)
        shift = await _shift(db_session, env)
        instance = await _instance(db_session, shift, status=ChecklistInstanceStatus.completed)
        job = await _job(db_session, env, instance)
        assert await self._skipped(db_session, job) == "completed"

    @pytest.mark.parametrize("deleted", [False, True])
    async def test_skip_shift_finished_or_deleted(
        self, db_session: AsyncSession, deleted: bool
    ) -> None:
        env = await _env(db_session)
        if deleted:
            shift = await _shift(db_session, env)
            shift.is_deleted = True
        else:
            # Завершена, окно дозаполнения ещё открыто — всё равно не шлём.
            shift = await _shift(
                db_session,
                env,
                status=ShiftStatus.finished,
                finished_at=NOW - timedelta(minutes=2),
            )
        instance = await _instance(db_session, shift)
        job = await _job(db_session, env, instance)
        assert await self._skipped(db_session, job) == "shift_finished"

    async def test_skip_org_deleted(self, db_session: AsyncSession) -> None:
        env = await _env(db_session)
        shift = await _shift(db_session, env)
        instance = await _instance(db_session, shift)
        job = await _job(db_session, env, instance)
        env.org.is_deleted = True
        await db_session.flush()
        assert await self._skipped(db_session, job) == "org_inactive"

    async def test_skip_read_only_subscription(self, db_session: AsyncSession) -> None:
        env = await _env(db_session)
        await _suspend(db_session, env.org)
        shift = await _shift(db_session, env)
        instance = await _instance(db_session, shift)
        job = await _job(db_session, env, instance, recipient=MANAGERS)
        assert await self._skipped(db_session, job) == "org_inactive"

    async def test_skip_no_recipients(self, db_session: AsyncSession) -> None:
        env = await _env(db_session)
        # Организация без админов и профилей: единственный руководитель — владелец,
        # и смена его же (себе эскалация не уходит) — получателей нет.
        lone_owner = await _user(db_session, "Одинокий владелец")
        lone_org = Organization(name="Соло", owner_id=lone_owner.id)
        db_session.add(lone_org)
        await db_session.flush()
        shift = await _shift(db_session, env, user=lone_owner, organization=lone_org)
        instance = await _instance(db_session, shift)
        job = await _job(db_session, env, instance, recipient=MANAGERS)
        job.organization_id = lone_org.id
        await db_session.flush()
        assert await self._skipped(db_session, job) == "no_recipients"


class TestDispatchNotMember:
    """Сотрудник смены удалён из организации: напоминание ему не шлём
    (`not_member`), эскалация руководителям по той же смене уходит."""

    async def test_employee_reminder_skipped_managers_sent(self, db_session: AsyncSession) -> None:
        env = await _env(db_session)
        shift = await _shift(db_session, env)
        instance = await _instance(db_session, shift)
        reminder = await _job(db_session, env, instance, recipient=EMPLOYEE)
        overdue = await _job(db_session, env, instance, recipient=MANAGERS)
        await db_session.delete(env.member)
        await db_session.flush()

        stats = await _dispatch(db_session)
        assert (stats.processed, stats.sent, stats.skipped) == (2, 1, 1)
        assert reminder.status == ChecklistNotificationJobStatus.skipped
        assert reminder.skip_reason == "not_member"
        assert overdue.status == ChecklistNotificationJobStatus.sent
        notifications = await _notifications(db_session)
        assert {n.type for n in notifications} == {"checklist_overdue"}
        assert {n.user_id for n in notifications} == {env.owner.id, env.admin.id}


class TestDispatchIsolation:
    """Сбой одного задания не останавливает пачку: каждое — в своём SAVEPOINT."""

    SENT = ChecklistNotificationJobStatus.sent
    SKIPPED = ChecklistNotificationJobStatus.skipped
    PENDING = ChecklistNotificationJobStatus.pending

    async def _three_jobs_second_fails(
        self, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> list[ChecklistNotificationJob]:
        env = await _env(db_session)
        shift = await _shift(db_session, env)
        jobs = []
        for minutes_ago, name in ((3, "Первый"), (2, "Второй"), (1, "Третий")):
            instance = await _instance(db_session, shift, name=name)
            jobs.append(
                await _job(db_session, env, instance, due_at=NOW - timedelta(minutes=minutes_ago))
            )

        original = checklist_notification.reminder_text

        def flaky_text(ctx: Any, checklist_name: str, now: datetime) -> tuple[str, str]:
            if checklist_name == "Второй":
                raise RuntimeError("сбой построения текста")
            return original(ctx, checklist_name, now)

        monkeypatch.setattr(checklist_notification, "reminder_text", flaky_text)
        return jobs

    async def _states(
        self, db_session: AsyncSession, jobs: list[ChecklistNotificationJob]
    ) -> list[tuple[ChecklistNotificationJobStatus, str | None, datetime | None]]:
        # refresh: объекты, изменённые в откатившемся SAVEPOINT, истекли.
        for job in jobs:
            await db_session.refresh(job)
        return [(job.status, job.skip_reason, job.processed_at) for job in jobs]

    async def test_failing_job_marked_error_others_sent(
        self, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        jobs = await self._three_jobs_second_fails(db_session, monkeypatch)

        stats = await _dispatch(db_session)
        assert (stats.processed, stats.sent, stats.skipped, stats.errors) == (3, 2, 1, 1)
        assert stats.notifications == 2
        assert await self._states(db_session, jobs) == [
            (self.SENT, None, NOW),
            (self.SKIPPED, "error", NOW),
            (self.SENT, None, NOW),
        ]
        titles = [n.title for n in await _notifications(db_session)]
        assert sorted(titles) == ["Заполните чек-лист «Первый»", "Заполните чек-лист «Третий»"]

        rerun = await _dispatch(db_session, NOW + timedelta(minutes=5))
        assert rerun.processed == 0
        assert len(await _notifications(db_session)) == 2

    async def test_failing_job_stays_pending_when_mark_fails(
        self, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        jobs = await self._three_jobs_second_fails(db_session, monkeypatch)

        def reject_error_mark(
            mapper: Any, connection: Any, target: ChecklistNotificationJob
        ) -> None:
            if target.skip_reason == "error":
                raise RuntimeError("сбой пометки")

        event.listen(ChecklistNotificationJob, "before_update", reject_error_mark)
        try:
            stats = await _dispatch(db_session)
        finally:
            event.remove(ChecklistNotificationJob, "before_update", reject_error_mark)

        assert (stats.processed, stats.sent, stats.skipped, stats.errors) == (3, 2, 0, 1)
        assert await self._states(db_session, jobs) == [
            (self.SENT, None, NOW),
            (self.PENDING, None, None),
            (self.SENT, None, NOW),
        ]
        assert len(await _notifications(db_session)) == 2


class TestTexts:
    async def test_org_timezone(self, db_session: AsyncSession) -> None:
        env = await _env(db_session, timezone="Asia/Yekaterinburg")  # UTC+5
        shift = await _shift(db_session, env, started_at=datetime(2026, 12, 8, 4, 0, tzinfo=UTC))
        instance = await _instance(db_session, shift)
        await _job(db_session, env, instance)
        await _dispatch(db_session)
        [n] = await _notifications(db_session)
        assert n.body == "Смена с 09:00 · Точка «Центр»"

    async def test_date_prefix_when_shift_started_not_today(
        self, db_session: AsyncSession
    ) -> None:
        env = await _env(db_session)
        # 21:00 МСК 7 декабря, отправка — 10:00 МСК 8 декабря.
        shift = await _shift(db_session, env, started_at=datetime(2026, 12, 7, 18, 0, tzinfo=UTC))
        instance = await _instance(db_session, shift)
        await _job(db_session, env, instance)
        await _dispatch(db_session)
        [n] = await _notifications(db_session)
        assert n.body == "Смена с 07.12 21:00 · Точка «Центр»"

    async def test_location_absent_and_display_name(self, db_session: AsyncSession) -> None:
        env = await _env(db_session)
        env.member.display_name = "Ваня"
        shift = await _shift(db_session, env, with_location=False)
        instance = await _instance(db_session, shift)
        await _job(db_session, env, instance, recipient=EMPLOYEE)
        await _job(db_session, env, instance, recipient=MANAGERS)
        await _dispatch(db_session)

        [reminder] = await _notifications(db_session, "checklist_reminder")
        assert reminder.body == "Смена с 09:00"
        overdue = await _notifications(db_session, "checklist_overdue")
        assert {n.body for n in overdue} == {
            "Ваня не выполнил чек-лист «Открытие» — смена с 09:00"
        }

    async def test_overdue_with_location(self, db_session: AsyncSession) -> None:
        env = await _env(db_session)
        shift = await _shift(db_session, env)
        instance = await _instance(db_session, shift)
        await _job(db_session, env, instance, recipient=MANAGERS)
        await _dispatch(db_session)
        bodies = {n.body for n in await _notifications(db_session, "checklist_overdue")}
        assert bodies == {
            "Иван Петров не выполнил чек-лист «Открытие» — Точка «Центр», смена с 09:00"
        }

    async def test_long_name_title_truncated(self, db_session: AsyncSession) -> None:
        env = await _env(db_session)
        shift = await _shift(db_session, env)
        instance = await _instance(db_session, shift, name="Ч" * 255)
        await _job(db_session, env, instance)
        await _dispatch(db_session)
        [n] = await _notifications(db_session)
        assert len(n.title) == 255
        assert n.title.endswith("…")


# --- R3. Закрытие смены с невыполненными обязательными ------------------------


def _finalized(instances: list[ChecklistInstance]) -> list[FinalizedInstance]:
    return [FinalizedInstance(i.id, i.name, i.template_id, i.created_at) for i in instances]


class TestIncompleteOnClose:
    async def test_text_and_aggregation(self, db_session: AsyncSession) -> None:
        env = await _env(db_session)
        shift = await _shift(
            db_session,
            env,
            status=ShiftStatus.finished,
            finished_at=datetime(2026, 12, 8, 15, 0, tzinfo=UTC),
        )
        first = await _instance(db_session, shift, name="Открытие", created_at=SHIFT_START)
        second = await _instance(
            db_session, shift, name="Закрытие", created_at=SHIFT_START + timedelta(seconds=1)
        )
        sent = await db_session.run_sync(
            notify_shift_checklists_incomplete,
            shift.id,
            _finalized([second, first]),
            now=datetime(2026, 12, 8, 15, 30, tzinfo=UTC),
        )
        assert sent == 2
        notifications = await _notifications(db_session, "checklist_incomplete")
        assert {n.user_id for n in notifications} == {env.owner.id, env.admin.id}
        n = notifications[0]
        assert n.title == "Смена закрыта с невыполненными чек-листами"
        assert n.body == "Иван Петров: «Открытие», «Закрытие» — Точка «Центр», смена 09:00–18:00"
        assert n.payload is not None
        assert n.payload["checklist_instance_ids"] == [str(first.id), str(second.id)]
        assert n.payload["shift_id"] == str(shift.id)

    async def test_async_finish_path_once(self, db_session: AsyncSession) -> None:
        env = await _env(db_session)  # checklist_grace_minutes = 0 — финализация сразу
        shift = await _shift(db_session, env, started_at=datetime.now(UTC) - timedelta(hours=2))
        await _instance(db_session, shift, name="Открытие")
        await _instance(db_session, shift, name="Закрытие")
        await _instance(db_session, shift, name="Готов", status=ChecklistInstanceStatus.completed)
        await _instance(db_session, shift, name="Необязательный", is_required=False)

        finished = await finish_shift(db_session, shift.id, env.employee.id)
        assert finished.has_incomplete_required_checklists is True

        notifications = await _notifications(db_session, "checklist_incomplete")
        assert {n.user_id for n in notifications} == {env.owner.id, env.admin.id}
        assert notifications[0].body is not None
        assert notifications[0].body.startswith("Иван Петров: «Открытие», «Закрытие» — ")
        assert notifications[0].payload is not None
        assert len(notifications[0].payload["checklist_instance_ids"]) == 2

        # Повторная финализация ничего не переводит — дубля нет.
        await finalize_shift_checklists(db_session, shift.id)
        assert len(await _notifications(db_session, "checklist_incomplete")) == 2

    async def test_sync_path_once(self, db_session: AsyncSession) -> None:
        env = await _env(db_session)
        shift = await _shift(
            db_session, env, status=ShiftStatus.finished, finished_at=NOW - timedelta(minutes=40)
        )
        instance = await _instance(db_session, shift)

        assert await db_session.run_sync(_finalize_shift_checklists_sync, shift.id) is True
        await db_session.refresh(instance)
        assert instance.status == ChecklistInstanceStatus.incomplete
        assert len(await _notifications(db_session, "checklist_incomplete")) == 2

        await db_session.run_sync(_finalize_shift_checklists_sync, shift.id)
        assert len(await _notifications(db_session, "checklist_incomplete")) == 2

    async def test_setting_disabled(self, db_session: AsyncSession) -> None:
        env = await _env(db_session)
        env.settings.checklist_incomplete_notify = False
        shift = await _shift(
            db_session, env, status=ShiftStatus.finished, finished_at=NOW - timedelta(minutes=40)
        )
        instance = await _instance(db_session, shift)
        await db_session.run_sync(_finalize_shift_checklists_sync, shift.id)
        await db_session.refresh(instance)
        assert instance.status == ChecklistInstanceStatus.incomplete
        assert await _notifications(db_session) == []

    async def test_read_only_org(self, db_session: AsyncSession) -> None:
        env = await _env(db_session)
        await _suspend(db_session, env.org)
        shift = await _shift(
            db_session, env, status=ShiftStatus.finished, finished_at=NOW - timedelta(minutes=40)
        )
        await _instance(db_session, shift)
        await db_session.run_sync(_finalize_shift_checklists_sync, shift.id)
        assert await _notifications(db_session) == []

    async def test_shift_user_excluded(self, db_session: AsyncSession) -> None:
        env = await _env(db_session)
        shift = await _shift(
            db_session,
            env,
            user=env.admin,
            status=ShiftStatus.finished,
            finished_at=NOW - timedelta(minutes=40),
        )
        await _instance(db_session, shift)
        await db_session.run_sync(_finalize_shift_checklists_sync, shift.id)
        assert {n.user_id for n in await _notifications(db_session)} == {env.owner.id}


class TestIncompleteIsolation:
    """Сбой R3 не роняет закрытие смены: уведомление — в своём SAVEPOINT,
    теряется только оно."""

    @staticmethod
    def _break_text(
        monkeypatch: pytest.MonkeyPatch, *, shift_ids: set[uuid.UUID] | None = None
    ) -> None:
        original = checklist_notification.incomplete_text

        def broken(
            ctx: Any, names: Sequence[str], finished_at: datetime | None, now: datetime
        ) -> tuple[str, str]:
            if shift_ids is None or ctx.shift.id in shift_ids:
                raise RuntimeError("сбой построения текста")
            return original(ctx, names, finished_at, now)

        monkeypatch.setattr(checklist_notification, "incomplete_text", broken)

    async def test_finish_shift_succeeds_when_notification_fails(
        self, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        env = await _env(db_session)  # checklist_grace_minutes = 0 — финализация сразу
        shift = await _shift(db_session, env, started_at=datetime.now(UTC) - timedelta(hours=2))
        instance = await _instance(db_session, shift)
        self._break_text(monkeypatch)

        finished = await finish_shift(db_session, shift.id, env.employee.id)
        assert finished.status == ShiftStatus.finished
        assert finished.finished_at is not None
        assert finished.has_incomplete_required_checklists is True
        await db_session.refresh(instance)
        assert instance.status == ChecklistInstanceStatus.incomplete
        assert await _notifications(db_session) == []

    async def test_sync_finalization_continues_after_failure(
        self, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        env = await _env(db_session)
        shifts = [
            await _shift(
                db_session,
                env,
                status=ShiftStatus.finished,
                finished_at=NOW - timedelta(minutes=40),
            )
            for _ in range(2)
        ]
        instances = [await _instance(db_session, shift) for shift in shifts]
        self._break_text(monkeypatch, shift_ids={shifts[0].id})

        for shift in shifts:
            assert await db_session.run_sync(_finalize_shift_checklists_sync, shift.id) is True
        for instance in instances:
            await db_session.refresh(instance)
            assert instance.status == ChecklistInstanceStatus.incomplete
        notifications = await _notifications(db_session, "checklist_incomplete")
        assert {n.user_id for n in notifications} == {env.owner.id, env.admin.id}
        assert {(n.payload or {}).get("shift_id") for n in notifications} == {str(shifts[1].id)}
