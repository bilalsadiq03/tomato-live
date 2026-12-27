"""store operational delay classification

Revision ID: a31f74c9de20
Revises: 91a2d34e7bc1
"""
from alembic import op
import sqlalchemy as sa

revision = "a31f74c9de20"
down_revision = "91a2d34e7bc1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("orders", sa.Column("delay_reason", sa.String(length=80), nullable=True))


def downgrade() -> None:
    op.drop_column("orders", "delay_reason")
