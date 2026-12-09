"""Штрафы организации: шаблоны, назначение/снятие/правка, учёт в payroll.

Деньги — только целые копейки (`amount_minor`, инвариант `> 0`). Снятие штрафа и
удаление шаблона — soft-delete (`is_deleted = true`): для всех читающих запросов
снятый штраф/удалённый шаблон невидим. `reason`/`amount`/`currency`/`occurred_at`
штрафа — снимок на момент создания, не зависящий от дальнейшей судьбы шаблона.

Назначение, фактическая правка, снятие и восстановление штрафа создают сотруднику
уведомление `penalty_changed` в той же транзакции (`penalty_notifications`); коммитит
роутер, push отправляет Beat-задача по закоммиченной строке.
"""

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.app.core.logging import get_logger
from src.app.models.notification import NotificationType
from src.app.models.organization import OrganizationMember
from src.app.models.penalty import OrganizationPenaltyTemplate, Penalty
from src.app.models.shift import Shift
from src.app.models.user import User
from src.app.services import entitlements
from src.app.services import notification as notification_service
from src.app.services import organization as org_service
from src.app.services.common import ensure_permission
from src.app.services.shift import ensure_utc, validate_date_range
from src.app.utils.money import format_money

logger = get_logger(__name__)

PENALTY_CURRENCY = "RUB"

# Поля штрафа, изменение которых в PATCH даёт сотруднику уведомление `updated`.
_NOTIFY_ON_CHANGE_FIELDS = (
    "amount_minor",
    "currency",
    "reason",
    "occurred_at",
    "shift_id",
    "comment",
)
_NOTIFICATION_TITLES = {
    "created": "Вам назначен штраф",
    "updated": "Ваш штраф изменён",
    "deleted": "Ваш штраф снят",
    "restored": "Ваш штраф восстановлен",
}


class PenaltyError(Exception):
    def __init__(self, code: str, message: str, status_code: int = 400):
        self.code = code
        self.message = message
        self.status_code = status_code


# --- Внутренние помощники ----------------------------------------------------
async def _get_member(
    session: AsyncSession,
    org_id: uuid.UUID,
    member_id: uuid.UUID,
) -> OrganizationMember:
    """Участник по organization_members.id строго в пределах организации.

    Owner != member (ADR-001): для owner записи нет → MEMBER_NOT_FOUND.
    """
    result = await session.execute(
        select(OrganizationMember).where(
            OrganizationMember.id == member_id,
            OrganizationMember.organization_id == org_id,
        )
    )
    member = result.scalar_one_or_none()
    if member is None:
        raise PenaltyError("MEMBER_NOT_FOUND", "Участник не найден", 404)
    return member


async def _get_template(
    session: AsyncSession,
    org_id: uuid.UUID,
    template_id: uuid.UUID,
    *,
    include_deleted: bool = False,
) -> OrganizationPenaltyTemplate:
    """Шаблон организации; по умолчанию только активный — снятый/чужой →
    PENALTY_TEMPLATE_NOT_FOUND. `include_deleted=True` — для restore."""
    conditions = [
        OrganizationPenaltyTemplate.id == template_id,
        OrganizationPenaltyTemplate.organization_id == org_id,
    ]
    if not include_deleted:
        conditions.append(OrganizationPenaltyTemplate.is_deleted.is_(False))
    result = await session.execute(select(OrganizationPenaltyTemplate).where(*conditions))
    template = result.scalar_one_or_none()
    if template is None:
        raise PenaltyError("PENALTY_TEMPLATE_NOT_FOUND", "Шаблон штрафа не найден", 404)
    return template


async def _get_penalty(
    session: AsyncSession,
    org_id: uuid.UUID,
    penalty_id: uuid.UUID,
    *,
    include_deleted: bool = False,
    for_update: bool = False,
) -> Penalty:
    """Штраф организации; по умолчанию только активный — снятый/чужой →
    PENALTY_NOT_FOUND. `include_deleted=True` — для restore.

    `for_update=True` — для изменяющих путей (update/delete/restore): строка
    блокируется до коммита, параллельный запрос ждёт и перечитывает её уже
    изменённой (второй DELETE → 404, второй restore → 409), поэтому одно действие
    даёт одно уведомление. `populate_existing` — свежие данные даже для объекта,
    уже лежащего в identity map сессии."""
    conditions = [
        Penalty.id == penalty_id,
        Penalty.organization_id == org_id,
    ]
    if not include_deleted:
        conditions.append(Penalty.is_deleted.is_(False))
    query = select(Penalty).where(*conditions)
    if for_update:
        query = query.with_for_update().execution_options(populate_existing=True)
    result = await session.execute(query)
    penalty = result.scalar_one_or_none()
    if penalty is None:
        raise PenaltyError("PENALTY_NOT_FOUND", "Штраф не найден", 404)
    return penalty


async def _validate_shift_for_member(
    session: AsyncSession,
    org_id: uuid.UUID,
    member: OrganizationMember,
    shift_id: uuid.UUID,
) -> Shift:
    """Смена существует, принадлежит сотруднику и организации, не удалена."""
    result = await session.execute(
        select(Shift).where(
            Shift.id == shift_id,
            Shift.organization_id == org_id,
            Shift.user_id == member.user_id,
            Shift.is_deleted.is_(False),
        )
    )
    shift = result.scalar_one_or_none()
    if shift is None:
        raise PenaltyError("SHIFT_NOT_FOUND", "Смена не найдена", 404)
    return shift


async def _member_user_id(session: AsyncSession, member_id: uuid.UUID) -> uuid.UUID:
    """user_id сотрудника штрафа. Штраф удаляется каскадом вместе с участником,
    поэтому для существующего штрафа участник всегда есть."""
    result = await session.execute(
        select(OrganizationMember.user_id).where(OrganizationMember.id == member_id)
    )
    return result.scalar_one()


async def _notify_penalty_changed(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    action: str,
    penalty: Penalty,
) -> None:
    """Уведомление сотруднику о штрафе (без commit — транзакцией управляет роутер).

    Ключи `payload` фиксированы контрактом `penalty_notifications` — их читает mobile.
    """
    await notification_service.create_notification(
        session,
        user_id=user_id,
        type=NotificationType.penalty_changed.value,
        title=_NOTIFICATION_TITLES[action],
        body=f"{penalty.reason} — {format_money(penalty.amount_minor, penalty.currency)}",
        payload={
            "penalty_id": str(penalty.id),
            "action": action,
            "amount_minor": penalty.amount_minor,
            "currency": penalty.currency,
            "occurred_at": penalty.occurred_at.isoformat(),
        },
        organization_id=penalty.organization_id,
    )


# --- Шаблоны штрафов ---------------------------------------------------------
async def create_template(
    session: AsyncSession,
    org_id: uuid.UUID,
    requester_id: uuid.UUID,
    *,
    reason: str,
    amount_minor: int,
    currency: str,
) -> OrganizationPenaltyTemplate:
    org = await org_service.get_organization(session, org_id)
    await ensure_permission(session, org, requester_id, "penalties", "manage")
    await entitlements.require_active_subscription(session, org, requester_id)
    await entitlements.require_feature(session, org, entitlements.PlanFeature.fines)

    template = OrganizationPenaltyTemplate(
        organization_id=org_id,
        reason=reason,
        amount_minor=amount_minor,
        currency=currency,
    )
    session.add(template)
    await session.flush()
    logger.info("penalty_template_created", org_id=str(org_id), template_id=str(template.id))
    return template


async def list_templates(
    session: AsyncSession,
    org_id: uuid.UUID,
    requester_id: uuid.UUID,
    *,
    include_deleted: bool = False,
) -> list[OrganizationPenaltyTemplate]:
    org = await org_service.get_organization(session, org_id)
    await ensure_permission(session, org, requester_id, "penalties", "view")

    conditions = [OrganizationPenaltyTemplate.organization_id == org_id]
    if not include_deleted:
        conditions.append(OrganizationPenaltyTemplate.is_deleted.is_(False))

    result = await session.execute(
        select(OrganizationPenaltyTemplate)
        .where(*conditions)
        .order_by(OrganizationPenaltyTemplate.created_at.desc())
    )
    return list(result.scalars().all())


async def update_template(
    session: AsyncSession,
    org_id: uuid.UUID,
    template_id: uuid.UUID,
    requester_id: uuid.UUID,
    fields: dict[str, Any],
) -> OrganizationPenaltyTemplate:
    org = await org_service.get_organization(session, org_id)
    await ensure_permission(session, org, requester_id, "penalties", "manage")
    await entitlements.require_active_subscription(session, org, requester_id)
    await entitlements.require_feature(session, org, entitlements.PlanFeature.fines)

    template = await _get_template(session, org_id, template_id)

    for key in ("reason", "amount_minor", "currency"):
        if fields.get(key) is not None:
            setattr(template, key, fields[key])
    await session.flush()
    logger.info("penalty_template_updated", org_id=str(org_id), template_id=str(template_id))
    return template


async def delete_template(
    session: AsyncSession,
    org_id: uuid.UUID,
    template_id: uuid.UUID,
    requester_id: uuid.UUID,
) -> OrganizationPenaltyTemplate:
    """Soft-delete шаблона: уходит из списка выбора, выданные штрафы не затрагиваются.
    Повторный вызов на уже удалённом — 404."""
    org = await org_service.get_organization(session, org_id)
    await ensure_permission(session, org, requester_id, "penalties", "manage")
    await entitlements.require_active_subscription(session, org, requester_id)

    template = await _get_template(session, org_id, template_id)

    template.is_deleted = True
    template.deleted_at = datetime.now(UTC)
    template.deleted_by_user_id = requester_id
    await session.flush()
    logger.info(
        "penalty_template_deleted",
        org_id=str(org_id),
        template_id=str(template_id),
        deleted_by=str(requester_id),
    )
    return template


async def restore_template(
    session: AsyncSession,
    org_id: uuid.UUID,
    template_id: uuid.UUID,
    requester_id: uuid.UUID,
) -> OrganizationPenaltyTemplate:
    """Восстановление удалённого шаблона. На не-удалённом — 409 PENALTY_TEMPLATE_NOT_DELETED."""
    org = await org_service.get_organization(session, org_id)
    await ensure_permission(session, org, requester_id, "penalties", "manage")
    await entitlements.require_active_subscription(session, org, requester_id)
    await entitlements.require_feature(session, org, entitlements.PlanFeature.fines)

    template = await _get_template(session, org_id, template_id, include_deleted=True)
    if not template.is_deleted:
        raise PenaltyError("PENALTY_TEMPLATE_NOT_DELETED", "Шаблон штрафа не удалён", 409)

    template.is_deleted = False
    template.deleted_at = None
    template.deleted_by_user_id = None
    await session.flush()
    logger.info("penalty_template_restored", org_id=str(org_id), template_id=str(template_id))
    return template


# --- Штрафы ------------------------------------------------------------------
async def create_penalty(
    session: AsyncSession,
    org_id: uuid.UUID,
    requester_id: uuid.UUID,
    *,
    member_id: uuid.UUID,
    template_id: uuid.UUID | None,
    reason: str | None,
    amount_minor: int | None,
    currency: str | None,
    shift_id: uuid.UUID | None,
    occurred_at: datetime | None,
    comment: str | None,
) -> Penalty:
    """Назначить штраф. reason/amount/currency — снимок (из шаблона или кастом)."""
    org = await org_service.get_organization(session, org_id)
    await ensure_permission(session, org, requester_id, "penalties", "manage")
    await entitlements.require_active_subscription(session, org, requester_id)
    await entitlements.require_feature(session, org, entitlements.PlanFeature.fines)

    member = await _get_member(session, org_id, member_id)

    template = None
    if template_id is not None:
        template = await _get_template(session, org_id, template_id)

    final_reason = reason if reason is not None else (template.reason if template else None)
    final_amount = (
        amount_minor if amount_minor is not None else (template.amount_minor if template else None)
    )
    final_currency = currency or (template.currency if template else None) or PENALTY_CURRENCY

    if final_reason is None or not final_reason.strip():
        raise PenaltyError("VALIDATION_ERROR", "Не указана причина штрафа", 422)
    if final_amount is None or final_amount <= 0:
        raise PenaltyError("VALIDATION_ERROR", "Сумма штрафа должна быть > 0", 422)

    shift = None
    if shift_id is not None:
        shift = await _validate_shift_for_member(session, org_id, member, shift_id)

    if occurred_at is not None:
        final_occurred = ensure_utc(occurred_at)
    elif shift is not None:
        final_occurred = shift.started_at
    else:
        raise PenaltyError(
            "VALIDATION_ERROR",
            "occurred_at обязателен, если штраф не привязан к смене",
            422,
        )

    penalty = Penalty(
        organization_id=org_id,
        member_id=member.id,
        shift_id=shift_id,
        template_id=template_id,
        reason=final_reason,
        amount_minor=final_amount,
        currency=final_currency,
        occurred_at=final_occurred,
        comment=comment,
        created_by_user_id=requester_id,
    )
    session.add(penalty)
    await session.flush()
    await _notify_penalty_changed(
        session, user_id=member.user_id, action="created", penalty=penalty
    )
    logger.info(
        "penalty_created",
        org_id=str(org_id),
        penalty_id=str(penalty.id),
        member_id=str(member.id),
        amount_minor=final_amount,
    )
    return penalty


async def list_penalties(
    session: AsyncSession,
    org_id: uuid.UUID,
    requester_id: uuid.UUID,
    *,
    member_id: uuid.UUID | None = None,
    shift_id: uuid.UUID | None = None,
    date_from: datetime | None = None,
    date_to: datetime | None = None,
    include_deleted: bool = False,
    limit: int = 20,
    offset: int = 0,
) -> tuple[list[Penalty], int]:
    """Активные штрафы организации под фильтром. Returns (penalties, total)."""
    org = await org_service.get_organization(session, org_id)
    await ensure_permission(session, org, requester_id, "penalties", "view")

    validate_date_range(date_from, date_to)
    conditions = [Penalty.organization_id == org_id]
    if not include_deleted:
        conditions.append(Penalty.is_deleted.is_(False))
    if member_id is not None:
        conditions.append(Penalty.member_id == member_id)
    if shift_id is not None:
        conditions.append(Penalty.shift_id == shift_id)
    if date_from is not None:
        conditions.append(Penalty.occurred_at >= ensure_utc(date_from))
    if date_to is not None:
        conditions.append(Penalty.occurred_at <= ensure_utc(date_to))

    count_query = select(func.count()).select_from(Penalty).where(*conditions)
    total = (await session.execute(count_query)).scalar_one()

    query = (
        select(Penalty)
        .where(*conditions)
        .order_by(Penalty.occurred_at.desc())
        .limit(limit)
        .offset(offset)
    )
    result = await session.execute(query)
    return list(result.scalars().all()), total


async def get_penalty(
    session: AsyncSession,
    org_id: uuid.UUID,
    penalty_id: uuid.UUID,
    requester_id: uuid.UUID,
) -> Penalty:
    org = await org_service.get_organization(session, org_id)
    await ensure_permission(session, org, requester_id, "penalties", "view")
    return await _get_penalty(session, org_id, penalty_id)


async def update_penalty(
    session: AsyncSession,
    org_id: uuid.UUID,
    penalty_id: uuid.UUID,
    requester_id: uuid.UUID,
    fields: dict[str, Any],
) -> Penalty:
    """Исправить запись штрафа. member_id не меняется (для переназначения — снять и создать)."""
    org = await org_service.get_organization(session, org_id)
    await ensure_permission(session, org, requester_id, "penalties", "manage")
    await entitlements.require_active_subscription(session, org, requester_id)
    await entitlements.require_feature(session, org, entitlements.PlanFeature.fines)

    penalty = await _get_penalty(session, org_id, penalty_id, for_update=True)
    before = {name: getattr(penalty, name) for name in _NOTIFY_ON_CHANGE_FIELDS}

    if "shift_id" in fields:
        new_shift_id = fields["shift_id"]
        if new_shift_id is not None:
            member = await _get_member(session, org_id, penalty.member_id)
            await _validate_shift_for_member(session, org_id, member, new_shift_id)
        penalty.shift_id = new_shift_id

    if fields.get("occurred_at") is not None:
        penalty.occurred_at = ensure_utc(fields["occurred_at"])
    if fields.get("reason") is not None:
        penalty.reason = fields["reason"]
    if fields.get("amount_minor") is not None:
        penalty.amount_minor = fields["amount_minor"]
    if fields.get("currency") is not None:
        penalty.currency = fields["currency"]
    if "comment" in fields:
        penalty.comment = fields["comment"]

    await session.flush()
    # PATCH без фактических изменений (тот же набор значений) уведомления не даёт.
    if any(getattr(penalty, name) != value for name, value in before.items()):
        await _notify_penalty_changed(
            session,
            user_id=await _member_user_id(session, penalty.member_id),
            action="updated",
            penalty=penalty,
        )
    logger.info("penalty_updated", org_id=str(org_id), penalty_id=str(penalty_id))
    return penalty


async def delete_penalty(
    session: AsyncSession,
    org_id: uuid.UUID,
    penalty_id: uuid.UUID,
    requester_id: uuid.UUID,
) -> Penalty:
    """Снять штраф (soft-delete): любой admin/owner, фиксируем кто и когда снял.
    Повторный вызов на уже снятом — 404."""
    org = await org_service.get_organization(session, org_id)
    await ensure_permission(session, org, requester_id, "penalties", "manage")
    await entitlements.require_active_subscription(session, org, requester_id)

    penalty = await _get_penalty(session, org_id, penalty_id, for_update=True)

    penalty.is_deleted = True
    penalty.deleted_by_user_id = requester_id
    penalty.deleted_at = datetime.now(UTC)
    await session.flush()
    await _notify_penalty_changed(
        session,
        user_id=await _member_user_id(session, penalty.member_id),
        action="deleted",
        penalty=penalty,
    )
    logger.info(
        "penalty_deleted",
        org_id=str(org_id),
        penalty_id=str(penalty_id),
        deleted_by=str(requester_id),
    )
    return penalty


async def restore_penalty(
    session: AsyncSession,
    org_id: uuid.UUID,
    penalty_id: uuid.UUID,
    requester_id: uuid.UUID,
) -> Penalty:
    """Восстановление снятого штрафа. На не-снятом — 409 PENALTY_NOT_DELETED."""
    org = await org_service.get_organization(session, org_id)
    await ensure_permission(session, org, requester_id, "penalties", "manage")
    await entitlements.require_active_subscription(session, org, requester_id)
    await entitlements.require_feature(session, org, entitlements.PlanFeature.fines)

    penalty = await _get_penalty(
        session, org_id, penalty_id, include_deleted=True, for_update=True
    )
    if not penalty.is_deleted:
        raise PenaltyError("PENALTY_NOT_DELETED", "Штраф не снят", 409)

    penalty.is_deleted = False
    penalty.deleted_by_user_id = None
    penalty.deleted_at = None
    await session.flush()
    await _notify_penalty_changed(
        session,
        user_id=await _member_user_id(session, penalty.member_id),
        action="restored",
        penalty=penalty,
    )
    logger.info("penalty_restored", org_id=str(org_id), penalty_id=str(penalty_id))
    return penalty


async def list_my_penalties(
    session: AsyncSession,
    org_id: uuid.UUID,
    user_id: uuid.UUID,
    *,
    date_from: datetime | None = None,
    date_to: datetime | None = None,
    limit: int = 20,
    offset: int = 0,
) -> tuple[list[Penalty], int]:
    """Свои активные штрафы участника. Owner != member ⇒ 403 FORBIDDEN."""
    await org_service.get_organization(session, org_id)

    member_result = await session.execute(
        select(OrganizationMember).where(
            OrganizationMember.organization_id == org_id,
            OrganizationMember.user_id == user_id,
        )
    )
    member = member_result.scalar_one_or_none()
    if member is None:
        raise PenaltyError("FORBIDDEN", "Вы не являетесь участником организации", 403)

    validate_date_range(date_from, date_to)
    conditions = [Penalty.member_id == member.id, Penalty.is_deleted.is_(False)]
    if date_from is not None:
        conditions.append(Penalty.occurred_at >= ensure_utc(date_from))
    if date_to is not None:
        conditions.append(Penalty.occurred_at <= ensure_utc(date_to))

    count_query = select(func.count()).select_from(Penalty).where(*conditions)
    total = (await session.execute(count_query)).scalar_one()

    query = (
        select(Penalty)
        .where(*conditions)
        .order_by(Penalty.occurred_at.desc())
        .limit(limit)
        .offset(offset)
    )
    result = await session.execute(query)
    return list(result.scalars().all()), total


# --- Агрегаты для payroll ----------------------------------------------------
@dataclass(frozen=True)
class PenaltyReportRow:
    """Неснятый штраф, попавший в отчёт payroll (payroll_breakdown).

    Единственный источник и для `penalty_amount_minor`/`penalties_count`
    отчёта, и для построчного листа Excel «Штрафы».
    """

    id: uuid.UUID
    user_id: uuid.UUID
    amount_minor: int
    reason: str
    comment: str | None
    occurred_at: datetime
    shift_started_at: datetime | None
    created_by_name: str | None


async def fetch_report_penalties(
    session: AsyncSession,
    org_id: uuid.UUID,
    *,
    date_from: datetime | None,
    date_to: datetime | None,
    user_ids: list[uuid.UUID] | None = None,
    location_ids: list[uuid.UUID] | None = None,
    include_no_location: bool = False,
) -> list[PenaltyReportRow]:
    """Неснятые штрафы организации за период для отчёта payroll.

    Атрибуция к сотруднику — через member_id → organization_members.user_id.
    Период — по `occurred_at`, `date_to` включительно (UTC). `user_ids` —
    фильтр сотрудников отчёта (пусто/None — все).

    `location_ids`/`include_no_location` — фильтр отчёта по точке (как у смен):
    запись учитывается по точке привязанной смены (`shift_id` →
    `shifts.work_location_id`, удалённость смены не важна). Запись без смены
    или по смене без точки попадает только при `include_no_location`. Оба
    пусты — фильтра нет (все записи периода).
    """
    conditions = [Penalty.organization_id == org_id, Penalty.is_deleted.is_(False)]
    if date_from is not None:
        conditions.append(Penalty.occurred_at >= date_from)
    if date_to is not None:
        conditions.append(Penalty.occurred_at <= date_to)
    if user_ids:
        conditions.append(OrganizationMember.user_id.in_(user_ids))
    if location_ids or include_no_location:
        # Shift — outer join без фильтра is_deleted: при отсутствии смены
        # (shift_id IS NULL) work_location_id тоже NULL → «без точки».
        loc_clauses = []
        if location_ids:
            loc_clauses.append(Shift.work_location_id.in_(location_ids))
        if include_no_location:
            loc_clauses.append(Shift.work_location_id.is_(None))
        conditions.append(or_(*loc_clauses))

    result = await session.execute(
        select(
            Penalty.id,
            OrganizationMember.user_id,
            Penalty.amount_minor,
            Penalty.reason,
            Penalty.comment,
            Penalty.occurred_at,
            Shift.started_at,
            User.name,
        )
        .join(OrganizationMember, Penalty.member_id == OrganizationMember.id)
        .outerjoin(Shift, Penalty.shift_id == Shift.id)
        .outerjoin(User, Penalty.created_by_user_id == User.id)
        .where(*conditions)
        .order_by(Penalty.occurred_at, Penalty.id)
    )
    return [
        PenaltyReportRow(
            id=row[0],
            user_id=row[1],
            amount_minor=int(row[2]),
            reason=row[3],
            comment=row[4],
            occurred_at=row[5],
            shift_started_at=row[6],
            created_by_name=row[7],
        )
        for row in result.all()
    ]


async def aggregate_member_penalties(
    session: AsyncSession,
    member_id: uuid.UUID,
    *,
    date_from: datetime | None,
    date_to: datetime | None,
) -> tuple[int, int]:
    """(сумма active-штрафов в копейках, число) для одного участника за период."""
    conditions = [Penalty.member_id == member_id, Penalty.is_deleted.is_(False)]
    if date_from is not None:
        conditions.append(Penalty.occurred_at >= date_from)
    if date_to is not None:
        conditions.append(Penalty.occurred_at <= date_to)

    row = (
        await session.execute(
            select(
                func.coalesce(func.sum(Penalty.amount_minor), 0),
                func.count(Penalty.id),
            ).where(*conditions)
        )
    ).one()
    return int(row[0]), int(row[1])


async def aggregate_penalties_by_shift(
    session: AsyncSession,
    shift_ids: list[uuid.UUID],
) -> dict[uuid.UUID, tuple[int, int]]:
    """shift_id → (сумма active-штрафов в копейках, число), привязанных именно к
    этой смене (`penalties.shift_id`).

    Одним запросом для всей страницы смен (shift_history_earnings, ADR-005 п.4) —
    непривязанные к смене штрафы сюда не попадают (они видны только в
    `fetch_report_penalties`/`aggregate_member_penalties` за период). Только
    is_deleted=false.
    """
    if not shift_ids:
        return {}
    result = await session.execute(
        select(
            Penalty.shift_id,
            func.coalesce(func.sum(Penalty.amount_minor), 0),
            func.count(Penalty.id),
        )
        .where(Penalty.shift_id.in_(shift_ids), Penalty.is_deleted.is_(False))
        .group_by(Penalty.shift_id)
    )
    return {shift_id: (int(total), int(count)) for shift_id, total, count in result.all()}


# --- Сводка штрафов по сменам (shift_penalties_column) ----------------------------
@dataclass(frozen=True, slots=True)
class ShiftPenaltiesSummary:
    count: int
    total_minor: int
    currency: str


ZERO_SHIFT_PENALTIES_SUMMARY = ShiftPenaltiesSummary(count=0, total_minor=0, currency="RUB")


async def get_penalties_summary_for_shifts(
    session: AsyncSession,
    org_id: uuid.UUID,
    shift_ids: list[uuid.UUID],
) -> dict[uuid.UUID, ShiftPenaltiesSummary]:
    """shift_id -> живые штрафы смены: количество и сумма. Один агрегирующий
    запрос на страницу (без N+1), по образцу `get_checklists_summary_for_shifts`.
    Смены без штрафов в результат не попадают — вызывающий подставляет
    `ZERO_SHIFT_PENALTIES_SUMMARY`. Права (`penalties`/`view`) проверяет
    вызывающий: без них сводка не запрашивается и не отдаётся.

    Мультивалютность вне scope (на практике всё в RUB): если у штрафов смены
    разные валюты, `currency` — валюта самого раннего по `occurred_at` штрафа,
    `total_minor` — сумма только по ней, `count` — все живые штрафы смены.
    """
    if not shift_ids:
        return {}
    result = await session.execute(
        select(
            Penalty.shift_id,
            Penalty.currency,
            func.count().label("count"),
            func.sum(Penalty.amount_minor).label("total_minor"),
            func.min(Penalty.occurred_at).label("first_occurred_at"),
        )
        .where(
            Penalty.organization_id == org_id,
            Penalty.shift_id.in_(shift_ids),
            Penalty.is_deleted.is_(False),
        )
        .group_by(Penalty.shift_id, Penalty.currency)
    )
    by_shift: dict[uuid.UUID, list[Any]] = {}
    for row in result.all():
        if row.shift_id is not None:
            by_shift.setdefault(row.shift_id, []).append(row)
    summaries: dict[uuid.UUID, ShiftPenaltiesSummary] = {}
    for shift_id, rows in by_shift.items():
        first = min(rows, key=lambda r: (r.first_occurred_at, r.currency))
        summaries[shift_id] = ShiftPenaltiesSummary(
            count=sum(int(r.count) for r in rows),
            total_minor=int(first.total_minor),
            currency=first.currency,
        )
    return summaries
