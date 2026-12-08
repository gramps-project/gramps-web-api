"""Add person_handle column to User

Revision ID: e8a2c4f6b1d3
Revises: b6f1d3a9c2e4
Create Date: 2026-12-08 00:00:00.000000

"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.engine.reflection import Inspector

revision = "e8a2c4f6b1d3"
down_revision = "b6f1d3a9c2e4"
branch_labels = None
depends_on = None


def upgrade():
    conn = op.get_bind()
    inspector = Inspector.from_engine(conn)
    columns = [col["name"] for col in inspector.get_columns("users")]
    if "person_handle" in columns:
        return None

    op.add_column("users", sa.Column("person_handle", sa.String(), nullable=True))


def downgrade():
    op.drop_column("users", "person_handle")
