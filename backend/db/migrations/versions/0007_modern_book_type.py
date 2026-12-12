"""Require an explicit book type for the modern BK pair."""

from alembic import op

revision = "0007_modern_book_type"
down_revision = "0006_photo_barcodes"
branch_labels = None
depends_on = None

PAIR = "200001483:971445087"


def upgrade() -> None:
    # Insert only the missing rule, including when generating offline SQL.
    if op.get_context().dialect.name == "sqlite":
        op.execute(f"""
            UPDATE category_profiles
            SET epoch_rules_json = json_insert(
                epoch_rules_json, '$.field_rules_by_pair."{PAIR}"."9236"',
                json_object('requirement', 'shop_required')
            )
            WHERE category_code = 'BK'
        """)
    else:
        op.execute(f"""
            UPDATE category_profiles
            SET epoch_rules_json = jsonb_set(
                epoch_rules_json::jsonb, '{{field_rules_by_pair}}',
                coalesce(epoch_rules_json::jsonb->'field_rules_by_pair', '{{}}'::jsonb)
                || jsonb_build_object('{PAIR}',
                    jsonb_build_object('9236', jsonb_build_object('requirement', 'shop_required'))
                    || coalesce(epoch_rules_json::jsonb->'field_rules_by_pair'->'{PAIR}', '{{}}'::jsonb)
                )
            )::json
            WHERE category_code = 'BK'
        """)


def downgrade() -> None:
    # Earlier settings APIs reject unknown keys in EpochRules.
    if op.get_context().dialect.name == "sqlite":
        expression = "json_remove(epoch_rules_json, '$.field_rules_by_pair')"
    else:
        expression = "(epoch_rules_json::jsonb - 'field_rules_by_pair')::json"
    op.execute(f"UPDATE category_profiles SET epoch_rules_json = {expression}")
