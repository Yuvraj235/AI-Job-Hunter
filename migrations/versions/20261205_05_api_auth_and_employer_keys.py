"""P1 remediation: API credentials and collision-resistant employer keys.

1. ``api_credentials`` (owner password scrypt hash, login throttling) and ``api_tokens`` (hashed
   session, service and ticket tokens). Security history: ``downgrade`` archives both tables
   (``archived_20261205_05_*``) instead of dropping them; ``upgrade`` restores an archive and then
   revokes every restored session and ticket, so a rollback can never revive a login.
2. ``company_key`` of ``company_research``, ``contacts``, ``contact_forms`` and ``ats_boards`` is
   recomputed with the collision-resistant employer key (``"A B"`` ≠ ``"AB"``). The previous key
   of every row is recorded in ``company_key_migration_20261205_05``, so ``downgrade`` restores
   exactly the old keys. A row whose new key would collide with another row of the same unique
   group keeps a unique suffixed key (``<key>#<table>-<id>``) instead of being merged or dropped.

The key functions are frozen copies, so this migration never changes meaning when app code does.

Revision ID: 20261205_05
Revises: 20261204_04
Create Date: 2026-12-05
"""

import re
import unicodedata
from datetime import UTC, datetime

import sqlalchemy as sa
from alembic import op

revision = "20261205_05"
down_revision = "20261204_04"
branch_labels = None
depends_on = None

ARCHIVES = {
    "api_credentials": "archived_20261205_05_api_credentials",
    "api_tokens": "archived_20261205_05_api_tokens",
}
KEY_MAP = "company_key_migration_20261205_05"
#: table -> the other columns of its unique constraint that includes company_key (None: no constraint)
REKEYED = {
    "company_research": (),
    "contacts": ("email",),
    "contact_forms": ("url",),
    "ats_boards": None,
}


def _legacy_key(name: str) -> str:
    return re.sub(r"\W+", "", (name or "").casefold())


def _employer_key(name: str) -> str:
    text = unicodedata.normalize("NFKC", str(name or ""))
    text = re.sub(r"\s+", " ", text)
    text = "".join(ch for ch in text if unicodedata.category(ch) not in {"Cc", "Cf"})
    return re.sub(r"\s+", " ", text.casefold()).strip()[:300]


def _tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def _columns(table: str) -> set[str]:
    return {column["name"] for column in sa.inspect(op.get_bind()).get_columns(table)}


def _create_auth_tables() -> None:
    op.create_table(
        "api_credentials",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("kind", sa.String(30), nullable=False),
        sa.Column("secret_hash", sa.String(300), nullable=False),
        sa.Column("failed_attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("locked_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("kind", name="uq_api_credential_kind"),
        sa.CheckConstraint("kind IN ('owner_password')", name="ck_api_credential_kind"),
    )
    op.create_table(
        "api_tokens",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("kind", sa.String(20), nullable=False),
        sa.Column("name", sa.String(100), nullable=False, server_default=""),
        sa.Column("token_sha256", sa.String(64), nullable=False),
        sa.Column("scopes", sa.JSON(), nullable=False),
        sa.Column("created_by", sa.String(100), nullable=False, server_default=""),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("idle_timeout_seconds", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_reason", sa.String(300), nullable=False, server_default=""),
        sa.UniqueConstraint("token_sha256", name="uq_api_token_hash"),
        sa.CheckConstraint("kind IN ('session', 'service', 'ticket')", name="ck_api_token_kind"),
    )
    op.create_index("ix_api_tokens_kind", "api_tokens", ["kind"])


def _rekey(bind, key_fn, *, record: bool, restore: dict[tuple[str, int], str] | None = None) -> None:
    """Recompute company_key for every row; colliding rows keep a unique suffixed key."""
    for table, unique_with in REKEYED.items():
        extra = list(unique_with or ())
        rows = bind.execute(sa.text(
            f"SELECT id, company, company_key{''.join(', ' + c for c in extra)} FROM {table} ORDER BY id"
        )).fetchall()
        taken: set[tuple] = set()
        planned: list[tuple[int, str, str]] = []
        for row in rows:
            row_id, company, old_key = row[0], row[1], row[2]
            others = tuple(row[3:])
            new_key = restore.get((table, row_id)) if restore and (table, row_id) in restore else key_fn(company)
            group = (new_key, *others)
            if unique_with is not None and group in taken:
                new_key = f"{new_key}#{table}-{row_id}"
                group = (new_key, *others)
            taken.add(group)
            planned.append((row_id, old_key, new_key))
        # Two passes avoid transient unique violations while keys swap.
        for row_id, _old, _new in planned:
            bind.execute(sa.text(f"UPDATE {table} SET company_key = :tmp WHERE id = :id"),
                         {"tmp": f"__rekey__{table}-{row_id}", "id": row_id})
        for row_id, old_key, new_key in planned:
            bind.execute(sa.text(f"UPDATE {table} SET company_key = :key WHERE id = :id"), {"key": new_key, "id": row_id})
            if record:
                bind.execute(sa.text(f"INSERT INTO {KEY_MAP} (table_name, row_id, old_key, new_key) "
                                     "VALUES (:t, :id, :old, :new)"),
                             {"t": table, "id": row_id, "old": old_key, "new": new_key})


def upgrade() -> None:
    tables = _tables()
    if "employer_identity_links" in tables and "expires_at" not in _columns("employer_identity_links"):
        raise RuntimeError(
            "employer_identity_links was created by a pre-release draft of 20261204_04. Restore the "
            "database backup taken before that upgrade and migrate again. Nothing was changed."
        )
    bind = op.get_bind()
    restored = False
    for live, archive in ARCHIVES.items():
        if archive in tables:
            if live in tables:
                raise RuntimeError(f"Both {live} and its archive {archive} exist; resolve this by hand.")
            op.rename_table(archive, live)
            restored = True
    if "api_credentials" not in _tables():
        _create_auth_tables()
    if restored:
        bind.execute(sa.text(
            "UPDATE api_tokens SET revoked_at = :now, revoked_reason = 'restored from archive' "
            "WHERE kind IN ('session', 'ticket') AND revoked_at IS NULL"
        ).bindparams(sa.bindparam("now", type_=sa.DateTime(timezone=True))), {"now": datetime.now(UTC)})
    op.create_table(
        KEY_MAP,
        sa.Column("table_name", sa.String(40), nullable=False),
        sa.Column("row_id", sa.Integer(), nullable=False),
        sa.Column("old_key", sa.String(300), nullable=False),
        sa.Column("new_key", sa.String(400), nullable=False),
        sa.PrimaryKeyConstraint("table_name", "row_id", name="pk_company_key_migration"),
    )
    _rekey(bind, _employer_key, record=True)


def downgrade() -> None:
    bind = op.get_bind()
    restore = {
        (row[0], int(row[1])): row[2]
        for row in bind.execute(sa.text(f"SELECT table_name, row_id, old_key FROM {KEY_MAP}")).fetchall()
    }
    _rekey(bind, _legacy_key, record=False, restore=restore)
    op.drop_table(KEY_MAP)  # migration bookkeeping only; every key it held has been restored
    for live, archive in ARCHIVES.items():
        op.rename_table(live, archive)  # preserved, not dropped: credential and session history
