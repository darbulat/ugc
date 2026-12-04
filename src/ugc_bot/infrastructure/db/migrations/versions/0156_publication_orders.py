"""Allow a separate submission deadline for every new publication order."""

from alembic import op

revision = "0156_publication_orders"
down_revision = "0155_publication_results"
branch_labels = None
depends_on = None

TABLE = "publication_pilot_orders"
CLIENT_KEY = "publication_pilot_orders_client_id_key"


def upgrade() -> None:
    op.drop_constraint(CLIENT_KEY, TABLE, type_="unique")


def downgrade() -> None:
    # PostgreSQL rejects this rollback atomically if a client has multiple
    # orders. Never discard an order or its submitted work to make it fit.
    op.create_unique_constraint(CLIENT_KEY, TABLE, ["client_id"])
