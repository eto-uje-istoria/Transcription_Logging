"""Create meeting service schema."""

import sqlalchemy as sa

from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Apply the schema change."""
    op.create_table(
        "admin_users",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("username", sa.String(length=64), nullable=False),
        sa.Column("password_hash", sa.String(length=512), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint("id = 1", name=op.f("ck_admin_users_singleton")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_admin_users")),
        sa.UniqueConstraint("username", name=op.f("uq_admin_users_username")),
    )
    op.create_table(
        "index_metadata",
        sa.Column("collection", sa.String(length=128), nullable=False),
        sa.Column("provider", sa.String(length=32), nullable=False),
        sa.Column("model", sa.String(length=128), nullable=False),
        sa.Column("dimension", sa.Integer(), nullable=False),
        sa.Column("distance", sa.String(length=16), nullable=False),
        sa.Column("chunk_schema_version", sa.Integer(), nullable=False),
        sa.Column(
            "rebuild_status",
            sa.Enum("PENDING", "READY", "FAILED", name="indexstatus", create_constraint=True),
            nullable=False,
        ),
        sa.CheckConstraint("dimension > 0", name=op.f("ck_index_metadata_positive_dimension")),
        sa.PrimaryKeyConstraint("collection", name=op.f("pk_index_metadata")),
    )
    # SQLite accepts forward references. Composite keys enforce snapshot ownership.
    op.create_table(
        "meetings",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("original_filename", sa.String(length=255), nullable=False),
        sa.Column("audio_path", sa.String(length=255), nullable=False),
        sa.Column("audio_sha256", sa.String(length=64), nullable=False),
        sa.Column("duration_seconds", sa.Float(), nullable=True),
        sa.Column("language", sa.String(length=12), nullable=True),
        sa.Column("num_speakers", sa.Integer(), nullable=True),
        sa.Column("denoise", sa.Boolean(), nullable=False),
        sa.Column("stt_backend", sa.String(length=16), nullable=False),
        sa.Column(
            "status",
            sa.Enum(
                "QUEUED",
                "PROCESSING",
                "COMPLETED",
                "FAILED",
                name="meetingstatus",
                create_constraint=True,
            ),
            nullable=False,
        ),
        sa.Column(
            "stage",
            sa.Enum(
                "PREPROCESSING",
                "DIARIZATION",
                "TRANSCRIBING",
                "ALIGNING",
                "RESOLVING_SPEAKERS",
                "SUMMARIZING",
                "WRITING",
                "LINKING",
                "INDEXING",
                "FINALIZING",
                name="stage",
                create_constraint=True,
            ),
            nullable=True,
        ),
        sa.Column("error_code", sa.String(length=80), nullable=True),
        sa.Column("error_message", sa.String(length=500), nullable=True),
        sa.Column("draft_revision_id", sa.Uuid(), nullable=True),
        sa.Column("published_revision_id", sa.Uuid(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.Column("published_at", sa.DateTime(), nullable=True),
        sa.Column("deleted_at", sa.DateTime(), nullable=True),
        sa.CheckConstraint("stt_backend = 'polza'", name=op.f("ck_meetings_polza_backend")),
        sa.CheckConstraint(
            "duration_seconds IS NULL OR duration_seconds > 0",
            name=op.f("ck_meetings_positive_duration"),
        ),
        sa.ForeignKeyConstraint(
            ["id", "draft_revision_id"],
            ["meeting_revisions.meeting_id", "meeting_revisions.id"],
            name="fk_meeting_draft_revision",
            use_alter=True,
        ),
        sa.ForeignKeyConstraint(
            ["id", "published_revision_id"],
            ["meeting_revisions.meeting_id", "meeting_revisions.id"],
            name="fk_meeting_published_revision",
            use_alter=True,
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_meetings")),
    )
    with op.batch_alter_table("meetings", schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f("ix_meetings_published_revision_id"), ["published_revision_id"], unique=False
        )
        batch_op.create_index(batch_op.f("ix_meetings_status"), ["status"], unique=False)

    op.create_table(
        "meeting_revisions",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("meeting_id", sa.Uuid(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("title", sa.String(length=300), nullable=False),
        sa.Column("title_normalized", sa.String(length=600), nullable=False),
        sa.Column("recorded_at", sa.Date(), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("artifact_path", sa.String(length=255), nullable=True),
        sa.Column("participants_json", sa.JSON(), nullable=False),
        sa.Column("tags_json", sa.JSON(), nullable=False),
        sa.Column("tags_normalized", sa.JSON(), nullable=False),
        sa.Column("summary_stale", sa.Boolean(), nullable=False),
        sa.Column("transcript_updated_at", sa.DateTime(), nullable=True),
        sa.Column("summary_updated_at", sa.DateTime(), nullable=True),
        sa.Column("references_updated_at", sa.DateTime(), nullable=True),
        sa.Column("indexed_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.Column(
            "index_status",
            sa.Enum("PENDING", "READY", "FAILED", name="indexstatus", create_constraint=True),
            nullable=False,
        ),
        sa.Column("schema_version", sa.Integer(), nullable=False),
        sa.CheckConstraint("revision >= 1", name=op.f("ck_meeting_revisions_positive_revision")),
        sa.ForeignKeyConstraint(
            ["meeting_id"],
            ["meetings.id"],
            name=op.f("fk_meeting_revisions_meeting_id_meetings"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_meeting_revisions")),
        sa.UniqueConstraint("meeting_id", "id", name="uq_meeting_revision_owner"),
        sa.UniqueConstraint("meeting_id", "revision", name=op.f("uq_meeting_revisions_meeting_id")),
    )
    with op.batch_alter_table("meeting_revisions", schema=None) as batch_op:
        batch_op.create_index(
            "ix_meeting_revisions_date_meeting", ["recorded_at", "meeting_id"], unique=False
        )
        batch_op.create_index(
            batch_op.f("ix_meeting_revisions_title_normalized"), ["title_normalized"], unique=False
        )

    op.create_table(
        "jobs",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("meeting_id", sa.Uuid(), nullable=True),
        sa.Column("target_revision_id", sa.Uuid(), nullable=True),
        sa.Column(
            "type",
            sa.Enum(
                "PROCESS_MEETING",
                "REGENERATE_SUMMARY",
                "REINDEX_MEETING",
                "RELINK_MEETING",
                "DELETE_MEETING",
                "REBUILD_INDEX",
                name="jobtype",
                create_constraint=True,
            ),
            nullable=False,
        ),
        sa.Column(
            "status",
            sa.Enum(
                "QUEUED", "RUNNING", "SUCCEEDED", "FAILED", name="jobstatus", create_constraint=True
            ),
            nullable=False,
        ),
        sa.Column(
            "stage",
            sa.Enum(
                "PREPROCESSING",
                "DIARIZATION",
                "TRANSCRIBING",
                "ALIGNING",
                "RESOLVING_SPEAKERS",
                "SUMMARIZING",
                "WRITING",
                "LINKING",
                "INDEXING",
                "FINALIZING",
                name="stage",
                create_constraint=True,
            ),
            nullable=True,
        ),
        sa.Column("progress", sa.JSON(), nullable=True),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("max_attempts", sa.Integer(), nullable=False),
        sa.Column("available_at", sa.DateTime(), nullable=False),
        sa.Column("leased_until", sa.DateTime(), nullable=True),
        sa.Column("heartbeat_at", sa.DateTime(), nullable=True),
        sa.Column("lease_token", sa.Uuid(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("started_at", sa.DateTime(), nullable=True),
        sa.Column("finished_at", sa.DateTime(), nullable=True),
        sa.Column("last_error", sa.String(length=500), nullable=True),
        sa.Column("dedup_key", sa.String(length=160), nullable=False),
        sa.CheckConstraint(
            "attempts >= 0 AND max_attempts >= 1", name=op.f("ck_jobs_attempt_limits")
        ),
        sa.CheckConstraint(
            "meeting_id IS NOT NULL OR target_revision_id IS NULL",
            name=op.f("ck_jobs_revision_owner"),
        ),
        sa.ForeignKeyConstraint(
            ["meeting_id", "target_revision_id"],
            ["meeting_revisions.meeting_id", "meeting_revisions.id"],
            name="fk_jobs_target_revision",
        ),
        sa.ForeignKeyConstraint(
            ["meeting_id"],
            ["meetings.id"],
            name=op.f("fk_jobs_meeting_id_meetings"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_jobs")),
    )
    with op.batch_alter_table("jobs", schema=None) as batch_op:
        batch_op.create_index("ix_jobs_available", ["status", "available_at"], unique=False)
        batch_op.create_index(batch_op.f("ix_jobs_meeting_id"), ["meeting_id"], unique=False)
        batch_op.create_index(
            batch_op.f("ix_jobs_target_revision_id"), ["target_revision_id"], unique=False
        )
        # Finished attempts remain available as history and release the dedup key.
        batch_op.create_index(
            "uq_jobs_active_dedup",
            ["dedup_key"],
            unique=True,
            sqlite_where=sa.text("status IN ('QUEUED', 'RUNNING')"),
        )

    op.create_table(
        "meeting_references",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("source_meeting_id", sa.Uuid(), nullable=False),
        sa.Column("source_revision_id", sa.Uuid(), nullable=False),
        sa.Column("mention_id", sa.Uuid(), nullable=False),
        sa.Column("source_turn_id", sa.Uuid(), nullable=True),
        sa.Column("source_timestamp", sa.Float(), nullable=True),
        sa.Column("mention", sa.Text(), nullable=False),
        sa.Column("semantic_hint", sa.Text(), nullable=False),
        sa.Column("target_meeting_id", sa.Uuid(), nullable=False),
        sa.Column("target_revision_id", sa.Uuid(), nullable=False),
        sa.Column("target_chunk_id", sa.Uuid(), nullable=False),
        sa.Column("target_source_type", sa.String(length=16), nullable=False),
        sa.Column("evidence_quote", sa.Text(), nullable=False),
        sa.Column("score", sa.Float(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("validation_status", sa.String(length=16), nullable=False),
        sa.CheckConstraint(
            "source_meeting_id <> target_meeting_id",
            name=op.f("ck_meeting_references_no_self_link"),
        ),
        sa.ForeignKeyConstraint(
            ["source_meeting_id", "source_revision_id"],
            ["meeting_revisions.meeting_id", "meeting_revisions.id"],
            name=op.f("fk_meeting_references_source_meeting_id_meeting_revisions"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["target_meeting_id", "target_revision_id"],
            ["meeting_revisions.meeting_id", "meeting_revisions.id"],
            name=op.f("fk_meeting_references_target_meeting_id_meeting_revisions"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_meeting_references")),
        sa.UniqueConstraint(
            "source_revision_id",
            "mention_id",
            "target_chunk_id",
            name=op.f("uq_meeting_references_source_revision_id"),
        ),
    )
    with op.batch_alter_table("meeting_references", schema=None) as batch_op:
        batch_op.create_index(
            "ix_meeting_references_source",
            ["source_meeting_id", "source_revision_id"],
            unique=False,
        )
        batch_op.create_index(
            "ix_meeting_references_target",
            ["target_meeting_id", "target_revision_id"],
            unique=False,
        )


def downgrade() -> None:
    """Drop the initial schema only when all service data has been removed."""
    connection = op.get_bind()
    # A downgrade to base destroys the service schema and is only useful for tests.
    for table in (
        "meetings",
        "meeting_revisions",
        "jobs",
        "meeting_references",
        "admin_users",
        "index_metadata",
    ):
        if connection.scalar(sa.select(sa.literal(1)).select_from(sa.table(table)).limit(1)):
            raise RuntimeError(
                "Restore a compatible database backup instead of downgrading populated data."
            )
    with op.batch_alter_table("meeting_references", schema=None) as batch_op:
        batch_op.drop_index("ix_meeting_references_target")
        batch_op.drop_index("ix_meeting_references_source")

    op.drop_table("meeting_references")
    with op.batch_alter_table("jobs", schema=None) as batch_op:
        batch_op.drop_index(
            "uq_jobs_active_dedup", sqlite_where=sa.text("status IN ('QUEUED', 'RUNNING')")
        )
        batch_op.drop_index(batch_op.f("ix_jobs_target_revision_id"))
        batch_op.drop_index(batch_op.f("ix_jobs_meeting_id"))
        batch_op.drop_index("ix_jobs_available")

    op.drop_table("jobs")
    with op.batch_alter_table("meeting_revisions", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_meeting_revisions_title_normalized"))
        batch_op.drop_index("ix_meeting_revisions_date_meeting")

    op.drop_table("meeting_revisions")
    with op.batch_alter_table("meetings", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_meetings_status"))
        batch_op.drop_index(batch_op.f("ix_meetings_published_revision_id"))

    op.drop_table("meetings")
    op.drop_table("index_metadata")
    op.drop_table("admin_users")
