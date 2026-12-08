import uuid
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute, selectinload

from src.app.core.logging import get_logger
from src.app.models.checklist import (
    ChecklistTemplate,
    ChecklistTemplateItem,
    ChecklistType,
    PhotoRequirement,
    PhotoSource,
)
from src.app.models.checklist_notification import (
    MAX_NOTIFICATION_RULES_PER_TEMPLATE,
    ChecklistNotificationAnchor,
    ChecklistNotificationRecipient,
    ChecklistNotificationRule,
)
from src.app.services import entitlements
from src.app.services.common import ensure_permission
from src.app.services.organization import get_organization

logger = get_logger(__name__)


class ChecklistError(Exception):
    def __init__(self, code: str, message: str, status_code: int = 400):
        self.code = code
        self.message = message
        self.status_code = status_code


async def _ensure_ids_belong_to_org(
    session: AsyncSession,
    *,
    id_column: InstrumentedAttribute[uuid.UUID],
    org_column: InstrumentedAttribute[uuid.UUID],
    org_id: uuid.UUID,
    ids: list[uuid.UUID],
    error_code: str,
    error_message: str,
) -> None:
    """Проверяет, что все `ids` существуют в таблице `id_column` и принадлежат
    `org_id` (по `org_column`); иначе `ChecklistError(error_code, ..., 400)`.
    Пустой список — не ошибка (нечего проверять), совместимо с PUT-семантикой
    «пустой список снимает все привязки».

    Общий шаг PUT-эндпоинтов замены (роли/точки шаблона, шаблоны точки,
    личные overrides) — раньше был продублирован по каждому сервису отдельно.
    """
    if not ids:
        return
    result = await session.execute(
        select(id_column).where(id_column.in_(ids), org_column == org_id)
    )
    valid_ids = {row[0] for row in result.all()}
    if valid_ids != set(ids):
        raise ChecklistError(error_code, error_message, 400)


async def _replace_m2m_links[T](
    session: AsyncSession,
    existing_rows: Sequence[T],
    *,
    key_of: Callable[[T], uuid.UUID],
    target_ids: set[uuid.UUID],
    make_new: Callable[[uuid.UUID], T],
) -> None:
    """PUT-семантика (замена) для строк-связей many-to-many: удаляет строки,
    отсутствующие в `target_ids`, добавляет недостающие, не трогает
    совпадающие. `existing_rows` — уже отфильтрованные вызывающим кодом по
    неизменной стороне связи (например, все строки данного `template_id`).

    Общий диф-шаг `assign_template_to_roles` / `set_template_locations` /
    `set_location_templates` — раньше был продублирован по сервисам.
    """
    existing = {key_of(row): row for row in existing_rows}
    current = set(existing.keys())

    for id_ in current - target_ids:
        await session.delete(existing[id_])
    for id_ in target_ids - current:
        session.add(make_new(id_))

    await session.flush()


def _parse_type(raw: str) -> ChecklistType:
    try:
        return ChecklistType(raw)
    except ValueError:
        raise ChecklistError(
            "INVALID_TYPE",
            f"Тип должен быть: {', '.join(t.value for t in ChecklistType)}",
            400,
        ) from None


async def _get_template(
    session: AsyncSession,
    org_id: uuid.UUID,
    template_id: uuid.UUID,
    *,
    with_items: bool = False,
    include_deleted: bool = True,
) -> ChecklistTemplate:
    query = select(ChecklistTemplate).where(
        ChecklistTemplate.id == template_id,
        ChecklistTemplate.organization_id == org_id,
    )
    if not include_deleted:
        query = query.where(ChecklistTemplate.is_deleted.is_(False))
    if with_items:
        query = query.options(selectinload(ChecklistTemplate.items))
    result = await session.execute(query)
    template = result.scalar_one_or_none()
    if template is None:
        raise ChecklistError("TEMPLATE_NOT_FOUND", "Шаблон не найден", 404)
    return template


# --- checklist_notifications: правила уведомлений шаблона -------------------


@dataclass(frozen=True, slots=True)
class NotificationRuleSpec:
    """Желаемое состояние одного правила (элемент `notification_rules` в
    POST/PATCH шаблона). `id` — существующее правило этого шаблона, `None` —
    новое. Позиция — индекс в списке."""

    id: uuid.UUID | None
    anchor: ChecklistNotificationAnchor
    offset_minutes: int
    recipient: ChecklistNotificationRecipient


def _validate_notification_rules(specs: Sequence[NotificationRuleSpec]) -> None:
    """Лимит, затем дубли. Диапазон `offset_minutes` и значения enum уже
    проверены схемой (422 VALIDATION_ERROR)."""
    if len(specs) > MAX_NOTIFICATION_RULES_PER_TEMPLATE:
        raise ChecklistError(
            "CHECKLIST_NOTIFICATION_RULES_LIMIT",
            f"У шаблона может быть не больше {MAX_NOTIFICATION_RULES_PER_TEMPLATE} "
            "правил уведомлений",
            422,
        )
    seen_keys: set[tuple[str, int, str]] = set()
    seen_ids: set[uuid.UUID] = set()
    for spec in specs:
        key = (spec.anchor.value, spec.offset_minutes, spec.recipient.value)
        # Один и тот же `id` дважды — тоже дубль: непонятно, какое из двух
        # состояний правила желаемое.
        if key in seen_keys or (spec.id is not None and spec.id in seen_ids):
            raise ChecklistError(
                "CHECKLIST_NOTIFICATION_RULE_DUPLICATE",
                "Правила уведомлений повторяются: совпадают точка отсчёта, время и адресат",
                422,
            )
        seen_keys.add(key)
        if spec.id is not None:
            seen_ids.add(spec.id)


async def _replace_notification_rules(
    session: AsyncSession,
    template_id: uuid.UUID,
    specs: Sequence[NotificationRuleSpec],
) -> None:
    """Привести правила шаблона к `specs` (полный желаемый список): элемент с
    `id` обновляется на месте (уже созданные задания ссылаются на него и не
    теряют связь), без `id` — создаётся, отсутствующие удаляются (их
    `pending`-задания при обработке уйдут в `skipped/rule_deleted`).

    UNIQUE `(template_id, anchor, offset_minutes, recipient)` — DEFERRABLE
    INITIALLY DEFERRED, поэтому порядок UPDATE/INSERT внутри flush не важен."""
    _validate_notification_rules(specs)
    result = await session.execute(
        select(ChecklistNotificationRule).where(
            ChecklistNotificationRule.template_id == template_id
        )
    )
    existing = {rule.id: rule for rule in result.scalars().all()}
    if any(spec.id is not None and spec.id not in existing for spec in specs):
        raise ChecklistError(
            "CHECKLIST_NOTIFICATION_RULE_NOT_FOUND",
            "Правило уведомления не найдено в этом шаблоне",
            404,
        )

    keep_ids = {spec.id for spec in specs if spec.id is not None}
    for rule_id, rule in existing.items():
        if rule_id not in keep_ids:
            await session.delete(rule)

    for position, spec in enumerate(specs):
        if spec.id is None:
            session.add(
                ChecklistNotificationRule(
                    template_id=template_id,
                    anchor=spec.anchor,
                    offset_minutes=spec.offset_minutes,
                    recipient=spec.recipient,
                    position=position,
                )
            )
            continue
        rule = existing[spec.id]
        rule.anchor = spec.anchor
        rule.offset_minutes = spec.offset_minutes
        rule.recipient = spec.recipient
        rule.position = position
    await session.flush()


async def get_notification_rules_for_templates(
    session: AsyncSession,
    template_ids: Collection[uuid.UUID],
) -> dict[uuid.UUID, list[ChecklistNotificationRule]]:
    """Правила по шаблонам одним запросом, каждый список отсортирован по
    `position`. Используется ответами API шаблонов (список и деталь) и
    планированием заданий на старте смены."""
    if not template_ids:
        return {}
    result = await session.execute(
        select(ChecklistNotificationRule)
        .where(ChecklistNotificationRule.template_id.in_(list(template_ids)))
        .order_by(ChecklistNotificationRule.position, ChecklistNotificationRule.created_at)
    )
    rules_by_template: dict[uuid.UUID, list[ChecklistNotificationRule]] = {}
    for rule in result.scalars().all():
        rules_by_template.setdefault(rule.template_id, []).append(rule)
    return rules_by_template


async def create_template(
    session: AsyncSession,
    org_id: uuid.UUID,
    name: str,
    type_: str,
    is_required: bool,
    requester_id: uuid.UUID,
    *,
    notification_rules: Sequence[NotificationRuleSpec] = (),
) -> ChecklistTemplate:
    org = await get_organization(session, org_id)
    await ensure_permission(session, org, requester_id, "checklist_templates", "manage")
    await entitlements.require_active_subscription(session, org, requester_id)
    _validate_notification_rules(notification_rules)
    # У нового шаблона правил ещё нет — любой `id` чужой. Проверяем до вставки
    # шаблона, чтобы отказ не оставлял полусозданный шаблон в транзакции.
    if any(spec.id is not None for spec in notification_rules):
        raise ChecklistError(
            "CHECKLIST_NOTIFICATION_RULE_NOT_FOUND",
            "Правило уведомления не найдено в этом шаблоне",
            404,
        )

    template = ChecklistTemplate(
        organization_id=org_id,
        name=name,
        type=_parse_type(type_),
        is_required=is_required,
    )
    session.add(template)
    await session.flush()
    if notification_rules:
        await _replace_notification_rules(session, template.id, notification_rules)
    logger.info(
        "checklist_template_created",
        org_id=str(org_id),
        template_id=str(template.id),
    )
    return template


async def get_templates(
    session: AsyncSession,
    org_id: uuid.UUID,
    requester_id: uuid.UUID,
    include_deleted: bool = False,
) -> list[tuple[ChecklistTemplate, int]]:
    org = await get_organization(session, org_id)
    await ensure_permission(session, org, requester_id, "checklist_templates", "view")

    query = select(ChecklistTemplate).where(
        ChecklistTemplate.organization_id == org_id,
    )
    if not include_deleted:
        query = query.where(ChecklistTemplate.is_deleted.is_(False))
    query = query.order_by(ChecklistTemplate.created_at)

    result = await session.execute(query)
    templates = list(result.scalars().all())

    if not templates:
        return []

    counts_result = await session.execute(
        select(
            ChecklistTemplateItem.template_id,
            func.count(ChecklistTemplateItem.id),
        )
        .where(ChecklistTemplateItem.template_id.in_([t.id for t in templates]))
        .group_by(ChecklistTemplateItem.template_id)
    )
    counts = dict(counts_result.tuples().all())
    return [(t, counts.get(t.id, 0)) for t in templates]


async def get_template_detail(
    session: AsyncSession,
    org_id: uuid.UUID,
    template_id: uuid.UUID,
    requester_id: uuid.UUID,
) -> ChecklistTemplate:
    org = await get_organization(session, org_id)
    await ensure_permission(session, org, requester_id, "checklist_templates", "view")
    return await _get_template(session, org_id, template_id, with_items=True)


async def update_template(
    session: AsyncSession,
    org_id: uuid.UUID,
    template_id: uuid.UUID,
    requester_id: uuid.UUID,
    *,
    name: str | None = None,
    type_: str | None = None,
    is_required: bool | None = None,
    notification_rules: Sequence[NotificationRuleSpec] | None = None,
) -> tuple[ChecklistTemplate, int]:
    """`notification_rules=None` — правила не трогаются; список (в т.ч. пустой) —
    полный желаемый набор (`_replace_notification_rules`)."""
    org = await get_organization(session, org_id)
    await ensure_permission(session, org, requester_id, "checklist_templates", "manage")
    await entitlements.require_active_subscription(session, org, requester_id)
    template = await _get_template(session, org_id, template_id)
    new_type = _parse_type(type_) if type_ is not None else None

    # Правила — до правки полей шаблона: отказ по правилам (422/404) не должен
    # оставлять в транзакции частично применённый PATCH.
    if notification_rules is not None:
        # Сериализация конкурентных PATCH одного шаблона: лимит 5 и уникальность
        # проверяются по прочитанному набору правил — без блокировки два запроса
        # могли бы вместе превысить лимит.
        await session.execute(
            select(ChecklistTemplate.id)
            .where(ChecklistTemplate.id == template_id)
            .with_for_update()
        )
        await _replace_notification_rules(session, template_id, notification_rules)
        template.updated_at = datetime.now(UTC)

    if name is not None:
        template.name = name
    if new_type is not None:
        template.type = new_type
    if is_required is not None:
        template.is_required = is_required

    await session.flush()

    count_result = await session.execute(
        select(func.count(ChecklistTemplateItem.id)).where(
            ChecklistTemplateItem.template_id == template_id,
        )
    )
    items_count = count_result.scalar_one()
    logger.info(
        "checklist_template_updated",
        org_id=str(org_id),
        template_id=str(template_id),
    )
    return template, items_count


async def _count_items(session: AsyncSession, template_id: uuid.UUID) -> int:
    result = await session.execute(
        select(func.count(ChecklistTemplateItem.id)).where(
            ChecklistTemplateItem.template_id == template_id,
        )
    )
    return result.scalar_one()


async def delete_template(
    session: AsyncSession,
    org_id: uuid.UUID,
    template_id: uuid.UUID,
    requester_id: uuid.UUID,
) -> None:
    """Мягкое удаление. Повторный вызов на уже удалённом шаблоне — 404
    (`_get_template` с `include_deleted=False` его не находит)."""
    org = await get_organization(session, org_id)
    await ensure_permission(session, org, requester_id, "checklist_templates", "manage")
    await entitlements.require_active_subscription(session, org, requester_id)
    template = await _get_template(session, org_id, template_id, include_deleted=False)
    template.is_deleted = True
    template.deleted_at = datetime.now(UTC)
    template.deleted_by_user_id = requester_id
    await session.flush()
    logger.info(
        "checklist_template_deleted",
        org_id=str(org_id),
        template_id=str(template_id),
        deleted_by=str(requester_id),
    )


async def restore_template(
    session: AsyncSession,
    org_id: uuid.UUID,
    template_id: uuid.UUID,
    requester_id: uuid.UUID,
) -> tuple[ChecklistTemplate, int]:
    """Восстановление удалённого шаблона. На не-удалённом — 409 TEMPLATE_NOT_DELETED."""
    org = await get_organization(session, org_id)
    await ensure_permission(session, org, requester_id, "checklist_templates", "manage")
    await entitlements.require_active_subscription(session, org, requester_id)
    template = await _get_template(session, org_id, template_id, include_deleted=True)
    if not template.is_deleted:
        raise ChecklistError("TEMPLATE_NOT_DELETED", "Шаблон не удалён", 409)

    template.is_deleted = False
    template.deleted_at = None
    template.deleted_by_user_id = None
    await session.flush()
    logger.info(
        "checklist_template_restored",
        org_id=str(org_id),
        template_id=str(template_id),
    )
    return template, await _count_items(session, template_id)


async def add_item(
    session: AsyncSession,
    org_id: uuid.UUID,
    template_id: uuid.UUID,
    text: str,
    is_required: bool,
    requester_id: uuid.UUID,
    *,
    photo_requirement: PhotoRequirement = PhotoRequirement.none,
    photo_source: PhotoSource = PhotoSource.camera,
) -> ChecklistTemplateItem:
    org = await get_organization(session, org_id)
    await ensure_permission(session, org, requester_id, "checklist_templates", "manage")
    await entitlements.require_active_subscription(session, org, requester_id)
    await _get_template(session, org_id, template_id)

    max_pos = await session.execute(
        select(func.coalesce(func.max(ChecklistTemplateItem.position), -1)).where(
            ChecklistTemplateItem.template_id == template_id,
        )
    )
    next_position = max_pos.scalar_one() + 1

    # photo_source имеет смысл только при photo_requirement != none.
    if photo_requirement == PhotoRequirement.none:
        photo_source = PhotoSource.camera

    item = ChecklistTemplateItem(
        template_id=template_id,
        text=text,
        is_required=is_required,
        position=next_position,
        photo_requirement=photo_requirement,
        photo_source=photo_source,
    )
    session.add(item)
    await session.flush()
    logger.info(
        "checklist_item_added",
        template_id=str(template_id),
        item_id=str(item.id),
    )
    return item


async def _get_item(
    session: AsyncSession,
    template_id: uuid.UUID,
    item_id: uuid.UUID,
) -> ChecklistTemplateItem:
    result = await session.execute(
        select(ChecklistTemplateItem).where(
            ChecklistTemplateItem.id == item_id,
            ChecklistTemplateItem.template_id == template_id,
        )
    )
    item = result.scalar_one_or_none()
    if item is None:
        raise ChecklistError("ITEM_NOT_FOUND", "Пункт не найден", 404)
    return item


async def update_item(
    session: AsyncSession,
    org_id: uuid.UUID,
    template_id: uuid.UUID,
    item_id: uuid.UUID,
    requester_id: uuid.UUID,
    *,
    text: str | None = None,
    is_required: bool | None = None,
    photo_requirement: PhotoRequirement | None = None,
    photo_source: PhotoSource | None = None,
) -> ChecklistTemplateItem:
    org = await get_organization(session, org_id)
    await ensure_permission(session, org, requester_id, "checklist_templates", "manage")
    await entitlements.require_active_subscription(session, org, requester_id)
    await _get_template(session, org_id, template_id)
    item = await _get_item(session, template_id, item_id)

    if text is not None:
        item.text = text
    if is_required is not None:
        item.is_required = is_required
    if photo_requirement is not None:
        item.photo_requirement = photo_requirement
    if photo_source is not None:
        item.photo_source = photo_source
    # photo_source имеет смысл только при photo_requirement != none — нормализуем.
    if item.photo_requirement == PhotoRequirement.none:
        item.photo_source = PhotoSource.camera

    await session.flush()
    return item


async def delete_item(
    session: AsyncSession,
    org_id: uuid.UUID,
    template_id: uuid.UUID,
    item_id: uuid.UUID,
    requester_id: uuid.UUID,
) -> None:
    org = await get_organization(session, org_id)
    await ensure_permission(session, org, requester_id, "checklist_templates", "manage")
    await entitlements.require_active_subscription(session, org, requester_id)
    await _get_template(session, org_id, template_id)
    item = await _get_item(session, template_id, item_id)
    await session.delete(item)
    await session.flush()


async def reorder_items(
    session: AsyncSession,
    org_id: uuid.UUID,
    template_id: uuid.UUID,
    item_ids: list[uuid.UUID],
    requester_id: uuid.UUID,
) -> list[ChecklistTemplateItem]:
    org = await get_organization(session, org_id)
    await ensure_permission(session, org, requester_id, "checklist_templates", "manage")
    await entitlements.require_active_subscription(session, org, requester_id)
    await _get_template(session, org_id, template_id)

    result = await session.execute(
        select(ChecklistTemplateItem).where(
            ChecklistTemplateItem.template_id == template_id,
        )
    )
    items = {it.id: it for it in result.scalars().all()}

    if set(items.keys()) != set(item_ids) or len(item_ids) != len(items):
        raise ChecklistError(
            "ITEMS_MISMATCH",
            "Передайте ровно все пункты шаблона без дубликатов",
            400,
        )

    for position, item_id in enumerate(item_ids):
        items[item_id].position = position

    await session.flush()
    return sorted(items.values(), key=lambda it: it.position)
