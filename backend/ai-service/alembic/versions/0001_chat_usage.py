"""chat usage counters

Revision ID: 0001_chat_usage
Revises:
"""

from alembic import op

revision = "0001_chat_usage"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE chat_usage (
            key TEXT NOT NULL,
            window_start TIMESTAMPTZ NOT NULL,
            count INT NOT NULL,
            expires_at TIMESTAMPTZ NOT NULL,
            PRIMARY KEY (key, window_start)
        )
        """
    )
    op.execute("CREATE INDEX chat_usage_expires_at_idx ON chat_usage (expires_at)")


def downgrade() -> None:
    op.execute("DROP TABLE chat_usage")
