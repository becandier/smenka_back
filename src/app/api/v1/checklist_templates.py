import uuid
from collections.abc import Sequence
from typing import Any

from fastapi import APIRouter, Query
from sqlalchemy.ext.asyncio import AsyncSession

from src.app.api.deps import CurrentUserDep, SessionDep
from src.app.models.checklist import ChecklistTemplate, ChecklistTemplateItem
from src.app.models.checklist_notification import ChecklistNotificationRule
from src.app.schemas.base import ApiResponse
from src.app.schemas.checklist import (
    ChecklistNotificationRuleInput,
    ChecklistNotificationRuleResponse,
    ItemsReorderRequest,
    TemplateCreate,
    TemplateDeletedResponse,
    TemplateDetailResponse,
    TemplateItemCreate,
    TemplateItemResponse,
    TemplateItemUpdate,
    TemplateListResponse,
    TemplateResponse,
    TemplateUpdate,
)
from src.app.services import checklist_template as tpl_service
from src.app.services.checklist_schedule import get_schedule_ids_for_templates

router = APIRouter(
    prefix="/organizations/{org_id}/checklist-templates",
    tags=["checklist-templates"],
)


def _rules_to_specs(
    rules: Sequence[ChecklistNotificationRuleInput],
) -> list[tpl_service.NotificationRuleSpec]:
    return [
        tpl_service.NotificationRuleSpec(
            id=rule.id,
            anchor=rule.anchor,
            offset_minutes=rule.offset_minutes,
            recipient=rule.recipient,
        )
        for rule in rules
    ]


def _rules_to_response(
    rules: Sequence[ChecklistNotificationRule],
) -> list[ChecklistNotificationRuleResponse]:
    return [
        ChecklistNotificationRuleResponse(
            id=str(rule.id),
            anchor=rule.anchor.value,
            offset_minutes=rule.offset_minutes,
            recipient=rule.recipient.value,
            position=rule.position,
        )
        for rule in rules
    ]


async def _template_rules(
    session: AsyncSession, template_id: uuid.UUID
) -> list[ChecklistNotificationRuleResponse]:
    rules = await tpl_service.get_notification_rules_for_templates(session, [template_id])
    return _rules_to_response(rules.get(template_id, []))


def _template_to_response(
    template: ChecklistTemplate,
    items_count: int,
    notification_rules: list[ChecklistNotificationRuleResponse],
) -> dict[str, Any]:
    return TemplateResponse(
        id=str(template.id),
        name=template.name,
        type=template.type.value,
        is_required=template.is_required,
        items_count=items_count,
        is_deleted=template.is_deleted,
        deleted_at=template.deleted_at,
        created_at=template.created_at,
        updated_at=template.updated_at,
        notification_rules=notification_rules,
    ).model_dump(mode="json")


def _item_to_response(item: ChecklistTemplateItem) -> dict[str, Any]:
    return TemplateItemResponse(
        id=str(item.id),
        text=item.text,
        is_required=item.is_required,
        position=item.position,
        photo_requirement=item.photo_requirement.value,
        photo_source=item.photo_source.value,
    ).model_dump(mode="json")


def _template_detail_to_response(
    template: ChecklistTemplate,
    notification_rules: list[ChecklistNotificationRuleResponse],
) -> dict[str, Any]:
    return TemplateDetailResponse(
        id=str(template.id),
        name=template.name,
        type=template.type.value,
        is_required=template.is_required,
        is_deleted=template.is_deleted,
        deleted_at=template.deleted_at,
        created_at=template.created_at,
        updated_at=template.updated_at,
        items=[_item_to_response(it) for it in sorted(template.items, key=lambda x: x.position)],
        notification_rules=notification_rules,
    ).model_dump(mode="json")


@router.post(
    "",
    status_code=201,
    summary="Создать шаблон чек-листа",
    description=(
        "Создаёт шаблон чек-листа. Необязательное `notification_rules` — правила "
        "уведомлений (до 5). Доступно владельцу и админам."
    ),
)
async def create_template(
    org_id: uuid.UUID,
    body: TemplateCreate,
    user: CurrentUserDep,
    session: SessionDep,
) -> ApiResponse:
    template = await tpl_service.create_template(
        session,
        org_id,
        body.name,
        body.type,
        body.is_required,
        user.id,
        notification_rules=_rules_to_specs(body.notification_rules),
    )
    rules = await _template_rules(session, template.id)
    await session.commit()
    return ApiResponse.success(_template_to_response(template, 0, rules))


@router.get(
    "",
    summary="Список шаблонов",
    description=(
        "Список шаблонов организации. По умолчанию удалённые скрыты. Доступно владельцу и админам."
    ),
)
async def list_templates(
    org_id: uuid.UUID,
    user: CurrentUserDep,
    session: SessionDep,
    include_deleted: bool = Query(False, description="Включить удалённые шаблоны"),
) -> ApiResponse:
    templates = await tpl_service.get_templates(
        session,
        org_id,
        user.id,
        include_deleted=include_deleted,
    )
    # Полный список правил у каждого элемента: правил не больше 5 на шаблон,
    # один дополнительный запрос на всю страницу (checklist_notifications).
    rules_by_template = await tpl_service.get_notification_rules_for_templates(
        session, [t.id for t, _ in templates]
    )
    return ApiResponse.success(
        TemplateListResponse(
            items=[
                _template_to_response(t, c, _rules_to_response(rules_by_template.get(t.id, [])))
                for t, c in templates
            ],
        ).model_dump(mode="json")
    )


@router.get(
    "/{template_id}",
    summary="Детали шаблона с пунктами",
    description="Возвращает шаблон с упорядоченными пунктами. Доступно владельцу и админам.",
)
async def get_template_detail(
    org_id: uuid.UUID,
    template_id: uuid.UUID,
    user: CurrentUserDep,
    session: SessionDep,
) -> ApiResponse:
    template = await tpl_service.get_template_detail(
        session,
        org_id,
        template_id,
        user.id,
    )
    schedule_ids = (await get_schedule_ids_for_templates(session, [template.id])).get(
        template.id, []
    )
    response = _template_detail_to_response(template, await _template_rules(session, template.id))
    response["schedule_ids"] = [str(schedule_id) for schedule_id in schedule_ids]
    return ApiResponse.success(response)


@router.patch(
    "/{template_id}",
    summary="Обновить шаблон",
    description=(
        "Обновляет поля шаблона (передавайте только изменяемые). `notification_rules`, "
        "если передано, — полный желаемый список правил уведомлений: элемент с `id` "
        "обновляет правило на месте, без `id` — создаёт, отсутствующие удаляются. "
        "Доступно владельцу и админам."
    ),
)
async def update_template(
    org_id: uuid.UUID,
    template_id: uuid.UUID,
    body: TemplateUpdate,
    user: CurrentUserDep,
    session: SessionDep,
) -> ApiResponse:
    template, items_count = await tpl_service.update_template(
        session,
        org_id,
        template_id,
        user.id,
        name=body.name,
        type_=body.type,
        is_required=body.is_required,
        notification_rules=(
            _rules_to_specs(body.notification_rules)
            if body.notification_rules is not None
            else None
        ),
    )
    rules = await _template_rules(session, template.id)
    await session.commit()
    return ApiResponse.success(_template_to_response(template, items_count, rules))


@router.delete(
    "/{template_id}",
    summary="Удалить шаблон",
    description=(
        "Удаляет шаблон (мягкое удаление). Экземпляры в существующих сменах "
        "сохраняются. Для назначения новым сменам шаблон больше не используется. "
        "Повторный вызов на уже удалённом шаблоне — 404."
    ),
)
async def delete_template(
    org_id: uuid.UUID,
    template_id: uuid.UUID,
    user: CurrentUserDep,
    session: SessionDep,
) -> ApiResponse:
    await tpl_service.delete_template(session, org_id, template_id, user.id)
    await session.commit()
    return ApiResponse.success(TemplateDeletedResponse(deleted=True).model_dump())


@router.post(
    "/{template_id}/restore",
    summary="Восстановить удалённый шаблон",
    description="Возвращает шаблон в работу. На неудалённом шаблоне — 409 TEMPLATE_NOT_DELETED.",
)
async def restore_template(
    org_id: uuid.UUID,
    template_id: uuid.UUID,
    user: CurrentUserDep,
    session: SessionDep,
) -> ApiResponse:
    template, items_count = await tpl_service.restore_template(
        session, org_id, template_id, user.id
    )
    rules = await _template_rules(session, template.id)
    await session.commit()
    return ApiResponse.success(_template_to_response(template, items_count, rules))


@router.post(
    "/{template_id}/items",
    status_code=201,
    summary="Добавить пункт",
    description="Добавляет новый пункт в конец шаблона.",
)
async def add_item(
    org_id: uuid.UUID,
    template_id: uuid.UUID,
    body: TemplateItemCreate,
    user: CurrentUserDep,
    session: SessionDep,
) -> ApiResponse:
    item = await tpl_service.add_item(
        session,
        org_id,
        template_id,
        body.text,
        body.is_required,
        user.id,
        photo_requirement=body.photo_requirement,
        photo_source=body.photo_source,
    )
    await session.commit()
    return ApiResponse.success(_item_to_response(item))


@router.patch(
    "/{template_id}/items/{item_id}",
    summary="Обновить пункт",
)
async def update_item(
    org_id: uuid.UUID,
    template_id: uuid.UUID,
    item_id: uuid.UUID,
    body: TemplateItemUpdate,
    user: CurrentUserDep,
    session: SessionDep,
) -> ApiResponse:
    item = await tpl_service.update_item(
        session,
        org_id,
        template_id,
        item_id,
        user.id,
        text=body.text,
        is_required=body.is_required,
        photo_requirement=body.photo_requirement,
        photo_source=body.photo_source,
    )
    await session.commit()
    return ApiResponse.success(_item_to_response(item))


@router.delete(
    "/{template_id}/items/{item_id}",
    summary="Удалить пункт",
)
async def delete_item(
    org_id: uuid.UUID,
    template_id: uuid.UUID,
    item_id: uuid.UUID,
    user: CurrentUserDep,
    session: SessionDep,
) -> ApiResponse:
    await tpl_service.delete_item(session, org_id, template_id, item_id, user.id)
    await session.commit()
    return ApiResponse.success({"message": "Пункт удалён"})


@router.put(
    "/{template_id}/items/reorder",
    summary="Изменить порядок пунктов",
    description=(
        "Принимает полный список UUID пунктов в нужном порядке. Должен содержать "
        "ВСЕ пункты шаблона без дубликатов."
    ),
)
async def reorder_items(
    org_id: uuid.UUID,
    template_id: uuid.UUID,
    body: ItemsReorderRequest,
    user: CurrentUserDep,
    session: SessionDep,
) -> ApiResponse:
    ids = [uuid.UUID(s) for s in body.item_ids]
    items = await tpl_service.reorder_items(
        session,
        org_id,
        template_id,
        ids,
        user.id,
    )
    await session.commit()
    return ApiResponse.success({"items": [_item_to_response(it) for it in items]})
