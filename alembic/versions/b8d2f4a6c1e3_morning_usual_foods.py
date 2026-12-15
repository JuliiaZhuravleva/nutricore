"""☀️ The morning list of usual foods: which dishes it showed, in their order

Revision ID: b8d2f4a6c1e3
Revises: a7c1e9d3b5f2
Create Date: 2026-12-15

Additive for old containers: a nullable column they never read or write (null = no list
was shown, as every question so far).
"""

from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

revision: str = "b8d2f4a6c1e3"
down_revision: Union[str, None] = "a7c1e9d3b5f2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("morning_answers", sa.Column("suggested", sa.JSON(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("morning_answers") as batch:
        batch.drop_column("suggested")
