"""chat_message_attachments.thought_signature

Gemini 3-family image models sign the images they generate; the signature must be
sent back with that image in later turns or Vertex rejects the request (400
"Image part is missing a thought_signature").

Revision ID: e95019c43dd6
Revises: z9a0b1c2d3e4
Create Date: 2026-12-10 14:00:00.000000
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "e95019c43dd6"
down_revision: Union[str, Sequence[str], None] = "z9a0b1c2d3e4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "chat_message_attachments",
        sa.Column("thought_signature", sa.Text(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("chat_message_attachments", "thought_signature")
