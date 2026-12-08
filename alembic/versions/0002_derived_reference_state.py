"""Persist validated mentions and the exact published preview for each link."""

import sqlalchemy as sa

from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Keep derived reference metadata consistent without modifying document files."""
    op.add_column(
        "meeting_revisions",
        sa.Column("mentions_json", sa.JSON(), nullable=False, server_default="[]"),
    )
    op.add_column(
        "meeting_revisions",
        sa.Column("mentions_dirty", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.add_column(
        "meeting_revisions",
        sa.Column("link_generation", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column(
        "meeting_references",
        sa.Column("target_preview", sa.JSON(), nullable=False, server_default="{}"),
    )
    op.add_column(
        "index_metadata",
        sa.Column("chunk_max_bytes", sa.Integer(), nullable=False, server_default="4096"),
    )


def downgrade() -> None:
    """Drop derived metadata; callers must rebuild references and vectors after re-upgrade."""
    for table, field in (
        ("index_metadata", "chunk_max_bytes"),
        ("meeting_references", "target_preview"),
        ("meeting_revisions", "link_generation"),
        ("meeting_revisions", "mentions_dirty"),
        ("meeting_revisions", "mentions_json"),
    ):
        op.execute(f"ALTER TABLE {table} DROP COLUMN {field}")
