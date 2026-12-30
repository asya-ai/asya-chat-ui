"""Point Asya TTS at the new voice platform

The old host's voice ids do not exist on the new platform, so the selected voice is
cleared; TTS stays hidden from users until an admin picks a new one.

Revision ID: a0b1c2d3e4f6
Revises: e95019c43dd6
Create Date: 2026-12-30 12:00:00.000000
"""

from typing import Sequence, Union

from alembic import op

revision: str = "a0b1c2d3e4f6"
down_revision: Union[str, Sequence[str], None] = "e95019c43dd6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(
        """
        UPDATE instance_tts_settings
        SET base_url = 'https://voice.eldigen.com', voice_id = NULL, voice_label = NULL
        WHERE provider = 'asya'
          AND (base_url IS NULL OR base_url LIKE 'https://ttsapi.asya.ai%')
        """
    )


def downgrade() -> None:
    op.execute(
        """
        UPDATE instance_tts_settings
        SET base_url = 'https://ttsapi.asya.ai', voice_id = NULL, voice_label = NULL
        WHERE provider = 'asya' AND base_url = 'https://voice.eldigen.com'
        """
    )
