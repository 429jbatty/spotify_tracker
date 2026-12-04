"""Introduce the listening model after an explicit offline cutover opt-in."""

from alembic import context, op
from alembic.util import CommandError

from backend.app.database.migrations.listening_v1.upgrade import upgrade as upgrade_listening

revision = "0005"
down_revision = "0004"


def upgrade():
    allowed = context.config.attributes.get("allow_listening_schema", False)
    allowed = allowed or context.get_x_argument(as_dictionary=True).get("listening_schema") == "1"
    if not allowed:
        raise CommandError("0005 is an isolated listening-model migration. The legacy app cannot use it yet. "
                           "Use an offline copy and explicit -x listening_schema=1; finish application integration before deployment.")
    upgrade_listening(op.get_bind())


def downgrade():
    raise CommandError("0005 cannot reconstruct retired source reports or aggregate progress. Restore the matched backup and code.")
