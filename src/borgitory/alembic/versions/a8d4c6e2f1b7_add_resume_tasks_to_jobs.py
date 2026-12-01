"""Add resume_tasks to jobs

When Borgitory shuts down while a job is running, the job is paused and the
tasks still to run are recorded here so the job can resume on the next startup.

Revision ID: a8d4c6e2f1b7
Revises: f7c2e9a4b1d3
Create Date: 2026-11-30 12:00:00.000000

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "a8d4c6e2f1b7"
down_revision: Union[str, Sequence[str], None] = "f7c2e9a4b1d3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("jobs", schema=None) as batch_op:
        batch_op.add_column(sa.Column("resume_tasks", sa.JSON(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("jobs", schema=None) as batch_op:
        batch_op.drop_column("resume_tasks")
