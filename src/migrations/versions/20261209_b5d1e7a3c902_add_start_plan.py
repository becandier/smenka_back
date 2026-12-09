"""tariff_start: тариф «Старт» + штрафы в «Стандарте» (только данные)

Revision ID: b5d1e7a3c902
Revises: a7b8c9d0e1f2
Create Date: 2026-12-09 12:00:00.000000+00:00

- `plans`: новая строка `start` — 2 500 ₽/мес (250000 копеек), 5 сотрудников,
  1 точка, без штрафов и импорта тестов, `sort_order=5` (перед `standard`=10).
- `plans`: `standard.feature_fines = true`.

Схема не меняется. Downgrade возвращает `standard.feature_fines = false` и удаляет
`start`, но только если на него никто не ссылается: подписки и платежи держат FK
`plans.code` с RESTRICT, и откат не переписывает чужие подписки молча, а падает с
объяснением. Строка `start` блокируется `FOR UPDATE` до подсчёта ссылок — новая
подписка или платёж на `start` (FK берёт `FOR KEY SHARE` на строку плана) не
проскочит между проверкой и удалением.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b5d1e7a3c902"
down_revision: str | None = "a7b8c9d0e1f2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

plans_table = sa.table(
    "plans",
    sa.column("code", sa.String),
    sa.column("name", sa.String),
    sa.column("price_minor", sa.Integer),
    sa.column("currency", sa.String),
    sa.column("max_employees", sa.Integer),
    sa.column("max_locations", sa.Integer),
    sa.column("feature_fines", sa.Boolean),
    sa.column("feature_test_import", sa.Boolean),
    sa.column("sort_order", sa.Integer),
    sa.column("is_active", sa.Boolean),
)


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.bulk_insert(
        plans_table,
        [
            {
                "code": "start",
                "name": "Старт",
                "price_minor": 250000,
                "currency": "RUB",
                "max_employees": 5,
                "max_locations": 1,
                "feature_fines": False,
                "feature_test_import": False,
                "sort_order": 5,
                "is_active": True,
            }
        ],
    )
    op.execute(
        plans_table.update().where(plans_table.c.code == "standard").values(feature_fines=True)
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    bind = op.get_bind()
    bind.execute(sa.text("SELECT code FROM plans WHERE code = 'start' FOR UPDATE"))
    refs = bind.execute(
        sa.text(
            "SELECT "
            "(SELECT count(*) FROM subscriptions WHERE plan_code = 'start') AS subscriptions, "
            "(SELECT count(*) FROM payments WHERE plan_code = 'start') AS payments"
        )
    ).one()
    if refs.subscriptions or refs.payments:
        raise RuntimeError(
            "Откат tariff_start невозможен: на тариф 'start' ссылаются подписки "
            f"({refs.subscriptions}) и платежи ({refs.payments}). "
            "Подписки переведите на другой тариф вручную (PATCH .../subscription), "
            "платежи — финансовая история, их не удаляют; без этого откатывать нельзя."
        )
    op.execute(
        plans_table.update().where(plans_table.c.code == "standard").values(feature_fines=False)
    )
    op.execute(plans_table.delete().where(plans_table.c.code == "start"))
