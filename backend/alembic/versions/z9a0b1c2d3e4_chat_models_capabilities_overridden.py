"""chat_models.capabilities_overridden

Set when an admin ticks/unticks the image capability checkboxes, so automatic
catalog/name detection never overwrites a manual choice.

Revision ID: z9a0b1c2d3e4
Revises: y8f9a0b1c2d3
Create Date: 2026-12-10 12:00:00.000000
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "z9a0b1c2d3e4"
down_revision: Union[str, Sequence[str], None] = "y8f9a0b1c2d3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "chat_models",
        sa.Column(
            "capabilities_overridden",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )


def downgrade() -> None:
    op.drop_column("chat_models", "capabilities_overridden")
