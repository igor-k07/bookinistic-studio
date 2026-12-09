"""Associate detected ISBNs with their source photo and track complete prompt dictionary snapshots."""

import sqlalchemy as sa
from alembic import op

revision = "0006_photo_barcodes"
down_revision = "0005_expand_sku_codes"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("ozon_category_attributes", sa.Column("prompt_value_ids_json", sa.JSON(), nullable=True))
    op.add_column("item_photos", sa.Column("barcode_isbns_json", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("ozon_category_attributes", "prompt_value_ids_json")
    op.drop_column("item_photos", "barcode_isbns_json")
