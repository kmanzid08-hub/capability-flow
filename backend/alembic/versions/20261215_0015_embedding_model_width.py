"""Allow revision-pinned embedding model identifiers without losing evidence."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "20261215_0015"
down_revision: str | None = "20261118_0014"
branch_labels: Sequence[str] | None = None
depends_on: Sequence[str] | None = None


def upgrade() -> None:
    op.alter_column(
        "consultant_evidence_index",
        "embedding_model",
        existing_type=sa.String(100),
        type_=sa.String(255),
        existing_nullable=True,
    )


def downgrade() -> None:
    # Never silently truncate a model identifier or mix incompatible vectors.
    if op.get_bind().execute(sa.text(
        "SELECT EXISTS (SELECT 1 FROM consultant_evidence_index "
        "WHERE length(embedding_model) > 100)"
    )).scalar():
        raise RuntimeError("Cannot narrow embedding_model: long model identifiers exist")
    op.alter_column(
        "consultant_evidence_index",
        "embedding_model",
        existing_type=sa.String(255),
        type_=sa.String(100),
        existing_nullable=True,
    )
