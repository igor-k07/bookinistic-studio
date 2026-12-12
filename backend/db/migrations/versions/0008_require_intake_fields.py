"""Enable the new mobile intake requirements on existing profiles."""

import sqlalchemy as sa
from alembic import op

revision = "0008_require_intake_fields"
down_revision = "0007_modern_book_type"
branch_labels = None
depends_on = None

PHYSICAL = ("length_mm", "width_mm", "height_mm", "weight_g", "price")
PRINT = ("pages", "9356", "10755")


def _fields(category_code: str) -> tuple[str, ...]:
    return PHYSICAL + PRINT if category_code in {"BK", "MG"} else PHYSICAL


def upgrade() -> None:
    profiles = sa.table(
        "category_profiles", sa.column("category_code", sa.String), sa.column("field_rules_json", sa.JSON),
    )
    accounts = sa.table(
        "ozon_accounts", sa.column("id", sa.Integer), sa.column("profile_overrides_json", sa.JSON),
    )
    bind = op.get_bind()
    for code, current in bind.execute(sa.select(profiles.c.category_code, profiles.c.field_rules_json)).all():
        rules = dict(current or {})
        for field in _fields(code):
            rules[field] = {**rules.get(field, {}), "required_at_intake": True}
        bind.execute(profiles.update().where(profiles.c.category_code == code).values(field_rules_json=rules))

    for account_id, overrides in bind.execute(sa.select(accounts.c.id, accounts.c.profile_overrides_json)).all():
        changed = False
        for code, profile in (overrides or {}).items():
            if not isinstance(profile, dict):
                # Legacy string overrides contain only a SKU prefix.
                continue
            rules = profile.get("field_rules_json") or {}
            for field in _fields(code):
                if field in rules and rules[field].get("required_at_intake") is False:
                    rules[field]["required_at_intake"] = True
                    changed = True
        if changed:
            bind.execute(accounts.update().where(accounts.c.id == account_id).values(profile_overrides_json=overrides))


def downgrade() -> None:
    # These are editable settings. Preserve any subsequent administrator changes.
    pass
