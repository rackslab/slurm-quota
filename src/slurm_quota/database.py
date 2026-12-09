# Copyright (c) 2025 Rackslab
# Copyright (c) 2025 Université de Montpellier
# SPDX-License-Identifier: GPL-2.0-or-later

"""SQLite database schema and operations."""

import logging
import os
import pwd
import sqlite3
import time
from typing import Any, NamedTuple, Optional

import slurm_quota
from slurm_quota import auth, slurm as slurm_integration

logger = logging.getLogger("slurm_quota")

DEFAULT_QUOTA_SETTINGS = {
    "default_user_quota_cpu_minutes": -1,
    "default_user_quota_gpu_minutes": -1,
    "default_account_quota_cpu_minutes": -1,
    "default_account_quota_gpu_minutes": -1,
}


# Separator inserted between an existing user or account comment and the text
# appended to it.
COMMENT_SEPARATOR = " | "


class AssociationsSync(NamedTuple):
    """Result of a synchronization of the Slurm associations cache.

    Attributes:
        added: Sorted (username, account) pairs added to the cache.
        removed: Sorted (username, account) pairs removed from the cache.
    """

    added: list[tuple[str, str]]
    removed: list[tuple[str, str]]


def configure_connection(conn: sqlite3.Connection) -> None:
    """Apply per-connection SQLite settings for slurm-quota.

    busy_timeout makes SQLite wait up to five seconds when the database is
    locked instead of failing immediately. foreign_keys turns on enforcement of
    foreign key constraints defined in the schema. Both settings must be applied
    on every new connection because they are not persisted in the database file.
    """
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA foreign_keys = ON")


def connect_database() -> sqlite3.Connection:
    """Open a connection to the slurm-quota database with standard settings.

    Returns a sqlite3 connection to DB_PATH after applying configure_connection.
    Callers should use this helper instead of sqlite3.connect directly so that
    busy_timeout and foreign_keys are always enabled.
    """
    conn = sqlite3.connect(slurm_quota.DB_PATH)
    configure_connection(conn)
    return conn


def enable_wal_mode(conn: sqlite3.Connection) -> None:
    """Switch the database to WAL journal mode if it is not already active.

    WAL reduces lock contention between concurrent writers such as job_submit.lua
    and slurm-quota-serve. Unlike busy_timeout and foreign_keys, journal_mode is
    stored in the database file and only needs to be set once per database. The
    caller must not be inside an open transaction; this function commits when done.
    """
    row = conn.execute("PRAGMA journal_mode=WAL").fetchone()
    if not row or row[0].lower() != "wal":
        logger.warning(
            "Failed to enable WAL journal mode: got %r", row[0] if row else None
        )
    conn.commit()


def get_default_quota_settings(conn: sqlite3.Connection) -> dict[str, int]:
    """
    Return configured default quotas used for new users/accounts.

    Settings are read through conn. Missing or invalid values fall back to -1
    (unlimited) for robustness.
    """
    defaults = dict(DEFAULT_QUOTA_SETTINGS)

    try:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT key, value FROM settings WHERE key IN (?, ?, ?, ?)",
            tuple(DEFAULT_QUOTA_SETTINGS.keys()),
        )
        for key, value in cursor.fetchall():
            if key in defaults:
                try:
                    defaults[key] = int(value)
                except (TypeError, ValueError):
                    logger.warning(
                        "Invalid default quota setting for %s=%r; using %d",
                        key,
                        value,
                        DEFAULT_QUOTA_SETTINGS[key],
                    )
    except sqlite3.Error as e:
        logger.warning("Failed to load default quota settings from database: %s", e)

    return defaults


def set_default_quota_settings(
    default_user_cpu: Optional[int],
    default_user_gpu: Optional[int],
    default_account_cpu: Optional[int],
    default_account_gpu: Optional[int],
) -> None:
    """
    Set one or more default quotas used for newly auto-created entities.
    """
    updates: dict[str, int] = {}
    if default_user_cpu is not None:
        updates["default_user_quota_cpu_minutes"] = default_user_cpu
    if default_user_gpu is not None:
        updates["default_user_quota_gpu_minutes"] = default_user_gpu
    if default_account_cpu is not None:
        updates["default_account_quota_cpu_minutes"] = default_account_cpu
    if default_account_gpu is not None:
        updates["default_account_quota_gpu_minutes"] = default_account_gpu

    if not updates:
        raise ValueError("No default quotas provided")

    with connect_database() as conn:
        cursor = conn.cursor()
        cursor.executemany(
            """
            INSERT INTO settings (key, value)
            VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            [(key, str(value)) for key, value in updates.items()],
        )
        conn.commit()


def load_gpu_factors() -> dict[str, float]:
    """
    Load GPU type charging factors from the SQLite database.

    The factors are stored in the gpu_factors table with:
      - gpu_type TEXT PRIMARY KEY
      - factor   REAL NOT NULL

    A special gpu_type value of default controls the default factor used
    when no explicit entry exists for a given GPU type.

    Returns:
        Dictionary mapping GPU type to factor. The key __default__ holds
        the default factor (1.0 when not configured).
    """
    factors: dict[str, float] = {}
    default_factor = 1.0

    if not os.path.exists(slurm_quota.DB_PATH):
        # No database yet – use built-in defaults
        factors["__default__"] = default_factor
        return factors

    try:
        with connect_database() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT gpu_type, factor FROM gpu_factors")
            rows = cursor.fetchall()

            for gpu_type, factor in rows:
                try:
                    factor_f = float(factor)
                except (TypeError, ValueError):
                    logger.warning(
                        "Invalid GPU factor value for type %r: %r; skipping",
                        gpu_type,
                        factor,
                    )
                    continue

                if gpu_type == "default":
                    if factor_f < 0:
                        logger.warning(
                            "Invalid default GPU factor %r; keeping 1.0", factor_f
                        )
                    else:
                        default_factor = factor_f
                else:
                    if factor_f < 0:
                        logger.warning(
                            "Invalid GPU factor %r for type %r; skipping",
                            factor_f,
                            gpu_type,
                        )
                        continue
                    factors[str(gpu_type)] = factor_f
    except sqlite3.Error as e:
        logger.warning("Failed to load GPU factors from database: %s", e)

    factors["__default__"] = default_factor
    return factors


def set_gpu_factor(gpu_type: str, factor: float) -> None:
    """
    Set charging factor for a GPU type in the database.

    Args:
        gpu_type: GPU type name (use "default" for the default factor)
        factor: Charging factor (float, must be non-negative)
    """
    try:
        with connect_database() as conn:
            cursor = conn.cursor()

            cursor.execute(
                """
                INSERT INTO gpu_factors (gpu_type, factor)
                VALUES (?, ?)
                ON CONFLICT(gpu_type) DO UPDATE SET factor = excluded.factor
                """,
                (gpu_type, float(factor)),
            )

            conn.commit()

    except sqlite3.Error as e:
        logger.error(f"Failed to set GPU factor: {e}")
        raise


def create_consumption_table(cursor: sqlite3.Cursor) -> None:
    """Create the user_account_consumption table and its index.

    Consumption is recorded per (user, account) pair in seconds. User and account
    totals are the sums over their pairs. Rows are removed along with the
    referenced user or account.
    """
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS user_account_consumption (
            username TEXT NOT NULL,
            account TEXT NOT NULL,
            consumed_cpu_seconds INTEGER NOT NULL DEFAULT 0,
            consumed_gpu_seconds INTEGER NOT NULL DEFAULT 0,
            last_updated TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (username, account),
            FOREIGN KEY (username) REFERENCES users (username) ON DELETE CASCADE,
            FOREIGN KEY (account) REFERENCES accounts (account) ON DELETE CASCADE
        )
    """)
    cursor.execute("""
        CREATE INDEX IF NOT EXISTS idx_user_account_consumption_account
        ON user_account_consumption (account)
    """)


def create_preallocations_table(cursor: sqlite3.Cursor) -> None:
    """Create the jobs_preallocations table.

    Resources are preallocated per job in seconds, for each element of the job
    array (array_size elements), on the user/account pair of the job.
    """
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS jobs_preallocations (
            job_uuid TEXT PRIMARY KEY,
            username TEXT NOT NULL,
            account TEXT NOT NULL,
            preallocated_cpu_seconds INTEGER NOT NULL,
            preallocated_gpu_seconds INTEGER NOT NULL DEFAULT 0,
            array_size INTEGER DEFAULT 1,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (username) REFERENCES users (username),
            FOREIGN KEY (account) REFERENCES accounts (account)
        )
    """)


def create_associations_table(cursor: sqlite3.Cursor) -> None:
    """Create the slurm_associations table and its index.

    The table caches the (user, account) associations defined in Slurm, as
    synchronized by slurm-quota-sync. It is used by job_submit.lua to check job
    accounts and by slurm-quota-serve to select stats, without querying Slurm
    accounting. Account level associations (without user) are not stored.
    """
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS slurm_associations (
            username TEXT NOT NULL,
            account TEXT NOT NULL,
            PRIMARY KEY (username, account)
        )
    """)
    cursor.execute("""
        CREATE INDEX IF NOT EXISTS idx_slurm_associations_account
        ON slurm_associations (account)
    """)


def create_app_tokens_table(cursor: sqlite3.Cursor) -> None:
    """Create the app_tokens table and its index.

    The table tracks the application tokens issued by slurm-quota-serve, so
    they can be listed and revoked. Tokens are identified by their jti claim,
    the tokens themselves are never stored as the database is world readable.
    Scopes are stored space separated. Times are epoch seconds.
    """
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS app_tokens (
            id TEXT PRIMARY KEY,
            username TEXT NOT NULL,
            name TEXT NOT NULL,
            scopes TEXT NOT NULL,
            created_at INTEGER NOT NULL,
            expires_at INTEGER NOT NULL,
            revoked_at INTEGER
        )
    """)
    cursor.execute("""
        CREATE INDEX IF NOT EXISTS idx_app_tokens_username
        ON app_tokens (username)
    """)


def init_database() -> None:
    """
    Initialize the SQLite database only if it doesn't exist yet. Set permissions on
    first creation. Ensure WAL mode is enabled on every call.
    """
    try:
        # Ensure the directory exists
        os.makedirs(os.path.dirname(slurm_quota.DB_PATH), exist_ok=True)

        # If the database already exists, enable WAL mode and make sure permissions
        # are set correctly.
        if os.path.exists(slurm_quota.DB_PATH):
            with connect_database() as conn:
                enable_wal_mode(conn)
            set_database_permissions()
            return

        with connect_database() as conn:
            cursor = conn.cursor()

            # Create users table to track resource usage
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS users (
                    username TEXT PRIMARY KEY,
                    quota_cpu_minutes INTEGER DEFAULT -1,
                    quota_gpu_minutes INTEGER DEFAULT -1,
                    last_updated TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    comment TEXT,
                    comment_updated_at INTEGER
                )
            """)

            # Create accounts table to track resource usage
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS accounts (
                    account TEXT PRIMARY KEY,
                    quota_cpu_minutes INTEGER DEFAULT -1,
                    quota_gpu_minutes INTEGER DEFAULT -1,
                    last_updated TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    comment TEXT,
                    comment_updated_at INTEGER
                )
            """)

            # Create user/account consumption table, the single source of truth
            # for consumed resources (in seconds).
            create_consumption_table(cursor)

            # Create jobs_preallocations table to track preallocated resources per
            # job (in seconds).
            create_preallocations_table(cursor)

            # Create slurm_associations table to cache Slurm associations.
            create_associations_table(cursor)

            # Create app_tokens table to track application tokens.
            create_app_tokens_table(cursor)

            # Create gpu_factors table to store GPU charging factors
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS gpu_factors (
                    gpu_type TEXT PRIMARY KEY,
                    factor REAL NOT NULL
                )
            """)

            # Create settings table for runtime configuration values
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
            """)
            cursor.executemany(
                """
                INSERT INTO settings (key, value)
                VALUES (?, ?)
                ON CONFLICT(key) DO NOTHING
                """,
                [(key, str(value)) for key, value in DEFAULT_QUOTA_SETTINGS.items()],
            )

            cursor.execute("""
                CREATE TABLE IF NOT EXISTS operators (
                    username TEXT PRIMARY KEY
                )
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS managers (
                    username TEXT PRIMARY KEY
                )
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS manager_accounts (
                    manager_username TEXT NOT NULL,
                    account TEXT NOT NULL,
                    PRIMARY KEY (manager_username, account),
                    FOREIGN KEY (manager_username) REFERENCES managers(username)
                    ON DELETE CASCADE
                )
            """)

            conn.commit()
            enable_wal_mode(conn)
            logger.info("Database initialized successfully")

        # Set permissions on the database file
        set_database_permissions()

    except sqlite3.Error as e:
        logger.error(f"Database initialization failed: {e}")
        raise
    except OSError as e:
        logger.error(f"Failed to create database directory: {e}")
        raise


def set_database_permissions() -> None:
    """
    Set database file permissions to allow root and slurm users to modify it and
    others to read it.
    """
    paths = [slurm_quota.DB_PATH]
    for suffix in ("-wal", "-shm"):
        wal_path = slurm_quota.DB_PATH + suffix
        if os.path.exists(wal_path):
            paths.append(wal_path)

    try:
        slurm_pw = None
        if auth.get_current_user() == "root":
            slurm_pw = pwd.getpwnam("slurm")

        for path in paths:
            if slurm_pw is not None:
                logger.debug("Giving database file to slurm user for %s", path)
                os.chown(path, slurm_pw.pw_uid, slurm_pw.pw_gid)
            os.chmod(path, 0o644)
            logger.debug("Database permissions set for %s", path)
    except OSError as e:
        logger.error(f"Failed to set database permissions: {e}")
        raise


def sync_associations(associations: set[tuple[str, str]]) -> AssociationsSync:
    """Replace the cached Slurm associations with the given associations.

    Args:
        associations: Set of (username, account) pairs defined in Slurm.

    Returns:
        The associations added to and removed from the cache.
    """
    with connect_database() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT username, account FROM slurm_associations")
        current = {(str(user), str(account)) for user, account in cursor.fetchall()}
        added = sorted(associations - current)
        removed = sorted(current - associations)
        cursor.executemany(
            "DELETE FROM slurm_associations WHERE username = ? AND account = ?",
            removed,
        )
        cursor.executemany(
            "INSERT INTO slurm_associations (username, account) VALUES (?, ?)",
            added,
        )
        conn.commit()
    return AssociationsSync(added, removed)


def list_user_accounts(conn: sqlite3.Connection, username: str) -> set[str]:
    """Return the Slurm accounts of username from the associations cache."""
    cursor = conn.execute(
        "SELECT account FROM slurm_associations WHERE username = ?", (username,)
    )
    return {str(account) for (account,) in cursor.fetchall()}


def list_account_users(conn: sqlite3.Connection, account: str) -> set[str]:
    """Return the Slurm users of account from the associations cache."""
    cursor = conn.execute(
        "SELECT username FROM slurm_associations WHERE account = ?", (account,)
    )
    return {str(username) for (username,) in cursor.fetchall()}


def prune_resources(
    targets: set[str],
    dry_run: bool = False,
    user_filter: Optional[str] = None,
    account_filter: Optional[str] = None,
) -> dict[str, int]:
    """
    Prune selected resource records from the database.

    Args:
        targets: Set of prune targets among {"preallocs", "users", "accounts"}.
        dry_run: If True, report counts without deleting rows.
        user_filter: Optional username to limit preallocation and user pruning
            candidates.
        account_filter: Optional account to limit preallocation and account
            pruning candidates.

    Returns:
        Mapping with deleted (or deletable in dry-run) rows per target.
    """
    counts = {"preallocs": 0, "users": 0, "accounts": 0}
    if not os.path.exists(slurm_quota.DB_PATH):
        logger.info("Database not found; nothing to prune")
        return counts

    orphan_prealloc_uuids: list[str] = []
    if "preallocs" in targets:
        with connect_database() as conn:
            cursor = conn.cursor()
            prealloc_conditions: list[str] = []
            prealloc_params: list[str] = []
            if user_filter:
                prealloc_conditions.append("username = ?")
                prealloc_params.append(user_filter)
            if account_filter:
                prealloc_conditions.append("account = ?")
                prealloc_params.append(account_filter)
            prealloc_query = "SELECT job_uuid FROM jobs_preallocations"
            if prealloc_conditions:
                prealloc_query += " WHERE " + " AND ".join(prealloc_conditions)
            cursor.execute(prealloc_query, prealloc_params)
            prealloc_job_uuids = [job_uuid for (job_uuid,) in cursor.fetchall()]
        active_job_uuids = slurm_integration.collect_active_job_uuids()
        orphan_prealloc_uuids = [
            str(job_uuid)
            for job_uuid in prealloc_job_uuids
            if job_uuid and job_uuid not in active_job_uuids
        ]
        counts["preallocs"] = len(orphan_prealloc_uuids)

    users_to_delete: list[str] = []
    if "users" in targets:
        with connect_database() as conn:
            cursor = conn.cursor()
            # Anti-join: users without any pair with consumption, including
            # users without pair at all.
            users_query = """
                SELECT username
                FROM users u
                WHERE NOT EXISTS (
                    SELECT 1 FROM user_account_consumption c
                    WHERE c.username = u.username
                      AND (c.consumed_cpu_seconds > 0 OR c.consumed_gpu_seconds > 0)
                )
            """
            users_params: list[str] = []
            if user_filter:
                users_query += " AND username = ?"
                users_params.append(user_filter)
            cursor.execute(users_query, users_params)
            users_to_delete = [
                str(username) for (username,) in cursor.fetchall() if username
            ]
            for username in users_to_delete:
                logger.info("Eligible user for pruning: %s", username)
            counts["users"] = len(users_to_delete)

    accounts_to_delete: list[str] = []
    if "accounts" in targets:
        with connect_database() as conn:
            cursor = conn.cursor()
            # Anti-join: accounts without any pair with consumption, including
            # accounts without pair at all.
            accounts_query = """
                SELECT account
                FROM accounts a
                WHERE NOT EXISTS (
                    SELECT 1 FROM user_account_consumption c
                    WHERE c.account = a.account
                      AND (c.consumed_cpu_seconds > 0 OR c.consumed_gpu_seconds > 0)
                )
            """
            accounts_params: list[str] = []
            if account_filter:
                accounts_query += " AND account = ?"
                accounts_params.append(account_filter)
            cursor.execute(accounts_query, accounts_params)
            accounts_to_delete = [
                str(account) for (account,) in cursor.fetchall() if account
            ]
            for account in accounts_to_delete:
                logger.info("Eligible account for pruning: %s", account)
            counts["accounts"] = len(accounts_to_delete)

    if dry_run or (
        not orphan_prealloc_uuids and not users_to_delete and not accounts_to_delete
    ):
        return counts

    # Delete preallocations first so users/accounts can become eligible in the same run.
    with connect_database() as conn:
        cursor = conn.cursor()

        if orphan_prealloc_uuids:
            cursor.executemany(
                "DELETE FROM jobs_preallocations WHERE job_uuid = ?",
                [(job_uuid,) for job_uuid in orphan_prealloc_uuids],
            )

        if users_to_delete:
            try:
                cursor.executemany(
                    "DELETE FROM users WHERE username = ?",
                    [(username,) for username in users_to_delete],
                )
            except sqlite3.IntegrityError as e:
                raise sqlite3.IntegrityError(
                    "Failed to prune users: one or more users are still referenced "
                    "by jobs preallocations"
                ) from e

        if accounts_to_delete:
            try:
                cursor.executemany(
                    "DELETE FROM accounts WHERE account = ?",
                    [(account,) for account in accounts_to_delete],
                )
            except sqlite3.IntegrityError as e:
                raise sqlite3.IntegrityError(
                    "Failed to prune accounts: one or more accounts are still "
                    "referenced by jobs preallocations"
                ) from e

        conn.commit()

    return counts


def update_user_and_account_resources(
    username: str,
    account: str,
    consumed_cpu_seconds: int,
    job_uuid: Optional[str],
    consumed_gpu_seconds: int = 0,
) -> str:
    """
    Charge consumed resources to the user/account pair in the database and adjust
    any preallocation associated with the job UUID.

    User and account rows are created with default quotas when missing.

    Args:
        username: The username of the job owner
        account: The account of the job
        consumed_cpu_seconds: Actual CPU seconds consumed by the job
        job_uuid: The job UUID from admin_comment
        consumed_gpu_seconds: Actual GPU seconds consumed by the job
    Returns:
        One of:
        - "removed": a preallocation row was fully removed
        - "decremented": array_size was decremented but row kept
        - "none": no preallocation was changed (including when job_uuid is None)
    """
    try:
        with connect_database() as conn:
            cursor = conn.cursor()
            dq = get_default_quota_settings(conn)

            # Ensure user exists, with default quotas when created
            cursor.execute(
                """
                INSERT INTO users (
                    username, quota_cpu_minutes, quota_gpu_minutes, last_updated
                )
                VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT (username) DO
                UPDATE SET last_updated = CURRENT_TIMESTAMP
                """,
                (
                    username,
                    dq["default_user_quota_cpu_minutes"],
                    dq["default_user_quota_gpu_minutes"],
                ),
            )

            # Ensure account exists, with default quotas when created
            cursor.execute(
                """
                INSERT INTO accounts (
                    account, quota_cpu_minutes, quota_gpu_minutes, last_updated
                )
                VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT (account) DO
                UPDATE SET last_updated = CURRENT_TIMESTAMP
                """,
                (
                    account,
                    dq["default_account_quota_cpu_minutes"],
                    dq["default_account_quota_gpu_minutes"],
                ),
            )

            # Charge consumed CPU and GPU seconds to the user/account pair
            cursor.execute(
                """
                INSERT INTO user_account_consumption (
                    username, account, consumed_cpu_seconds, consumed_gpu_seconds,
                    last_updated
                )
                VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT (username, account) DO
                UPDATE SET consumed_cpu_seconds = consumed_cpu_seconds + ?,
                           consumed_gpu_seconds = consumed_gpu_seconds + ?,
                           last_updated = CURRENT_TIMESTAMP
                """,
                (
                    username,
                    account,
                    consumed_cpu_seconds,
                    consumed_gpu_seconds,
                    consumed_cpu_seconds,
                    consumed_gpu_seconds,
                ),
            )

            # Update or remove preallocation if job_uuid exists
            if job_uuid:
                prealloc_status = "none"
                # Fetch current array_size for this job_uuid
                cursor.execute(
                    "SELECT array_size FROM jobs_preallocations WHERE job_uuid = ?",
                    (job_uuid,),
                )
                row = cursor.fetchone()
                if row is None:
                    logger.warning(
                        f"No preallocated resources found for job UUID: {job_uuid}"
                    )
                else:
                    current_array_size = int(row[0] or 0)
                    if current_array_size <= 1:
                        # Last element of the array: remove preallocation entirely
                        cursor.execute(
                            "DELETE FROM jobs_preallocations WHERE job_uuid = ?",
                            (job_uuid,),
                        )
                        if (cursor.rowcount or 0) > 0:
                            logger.debug(
                                "Removed preallocated resources for job UUID: %s",
                                job_uuid,
                            )
                            prealloc_status = "removed"
                    else:
                        # Decrement remaining array_size
                        new_array_size = current_array_size - 1
                        cursor.execute(
                            """
                            UPDATE jobs_preallocations
                            SET array_size = ?
                            WHERE job_uuid = ?
                            """,
                            (new_array_size, job_uuid),
                        )
                        logger.debug(
                            "Decremented preallocation array_size "
                            "for job UUID %s: %d -> %d",
                            job_uuid,
                            current_array_size,
                            new_array_size,
                        )
                        prealloc_status = "decremented"
            else:
                prealloc_status = "none"

            conn.commit()

            return prealloc_status

    except sqlite3.Error as e:
        logger.error(f"Failed to update user resources: {e}")
        raise


def _append_comment(
    cursor: sqlite3.Cursor, table: str, key: str, name: str, text: str
) -> None:
    """Append text to the comment of a user or account.

    The comment is set to text when it is empty, otherwise text is appended
    after COMMENT_SEPARATOR. The last modification date of the comment is
    updated. Nothing is done when the row does not exist.

    Args:
        cursor: Database cursor.
        table: "users" or "accounts".
        key: Primary key column of table ("username" or "account").
        name: Name of the user or account.
        text: Text to append.
    """
    cursor.execute(
        f"""
        UPDATE {table}
        SET comment = CASE
            WHEN comment IS NULL OR comment = '' THEN ?
            ELSE comment || ? || ?
        END,
        comment_updated_at = ?
        WHERE {key} = ?
        """,
        (text, COMMENT_SEPARATOR, text, int(time.time()), name),
    )


def _set_comment(table: str, key: str, name: str, comment: Optional[str]) -> None:
    """Set or clear the comment of a user or account.

    The user or account is created with default quotas when missing. The last
    modification date of the comment is set to now, or cleared with the
    comment.

    Args:
        table: "users" or "accounts".
        key: Primary key column of table ("username" or "account").
        name: Name of the user or account.
        comment: New comment, None or empty to clear it.
    """
    prefix = "default_user" if table == "users" else "default_account"
    try:
        with connect_database() as conn:
            cursor = conn.cursor()
            dq = get_default_quota_settings(conn)
            cursor.execute(
                f"""
                INSERT INTO {table} (
                    {key}, quota_cpu_minutes, quota_gpu_minutes, comment,
                    comment_updated_at, last_updated
                )
                VALUES (?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT ({key}) DO
                UPDATE SET comment = excluded.comment,
                           comment_updated_at = excluded.comment_updated_at,
                           last_updated = CURRENT_TIMESTAMP
                """,
                (
                    name,
                    dq[f"{prefix}_quota_cpu_minutes"],
                    dq[f"{prefix}_quota_gpu_minutes"],
                    comment or None,
                    int(time.time()) if comment else None,
                ),
            )
            conn.commit()
    except sqlite3.Error as e:
        logger.error(f"Failed to set {table[:-1]} comment: {e}")
        raise


def set_user_comment(username: str, comment: Optional[str]) -> None:
    """Set the comment of a user, None or empty to clear it."""
    _set_comment("users", "username", username, comment)


def set_account_comment(account: str, comment: Optional[str]) -> None:
    """Set the comment of an account, None or empty to clear it."""
    _set_comment("accounts", "account", account, comment)


def _append_comment_text(table: str, key: str, name: str, text: str) -> None:
    """Append text to the comment of a user or account, see _append_comment()."""
    try:
        with connect_database() as conn:
            _append_comment(conn.cursor(), table, key, name, text)
            conn.commit()
    except sqlite3.Error as e:
        logger.error(f"Failed to append to {table[:-1]} comment: {e}")
        raise


def append_user_comment(username: str, text: str) -> None:
    """Append text to the comment of a user, after COMMENT_SEPARATOR when a
    comment is already defined. Nothing is done when the user does not exist."""
    _append_comment_text("users", "username", username, text)


def append_account_comment(account: str, text: str) -> None:
    """Append text to the comment of an account, after COMMENT_SEPARATOR when a
    comment is already defined. Nothing is done when the account does not
    exist."""
    _append_comment_text("accounts", "account", account, text)


def set_user_quota(username: str, quota_cpu_minutes: int) -> None:
    """
    Set quota for a user in the database.

    Args:
        username: The username to set quota for
        quota_cpu_minutes: The quota in CPU minutes (-1 for unlimited)
    """
    try:
        with connect_database() as conn:
            cursor = conn.cursor()
            dq = get_default_quota_settings(conn)
            default_gpu = dq["default_user_quota_gpu_minutes"]

            # Insert or update user with quota
            cursor.execute(
                """
                INSERT INTO users (
                    username, quota_cpu_minutes, quota_gpu_minutes, last_updated
                )
                VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT (username) DO
                UPDATE SET quota_cpu_minutes = ?, last_updated = CURRENT_TIMESTAMP
                """,
                (username, quota_cpu_minutes, default_gpu, quota_cpu_minutes),
            )

            conn.commit()

    except sqlite3.Error as e:
        logger.error(f"Failed to set user quota: {e}")
        raise


def set_account_quota(account: str, quota_cpu_minutes: int) -> None:
    """
    Set quota for an account in the database.

    Args:
        account: The account to set quota for
        quota_cpu_minutes: The quota in CPU minutes (-1 for unlimited)
    """
    try:
        with connect_database() as conn:
            cursor = conn.cursor()
            dq = get_default_quota_settings(conn)
            default_gpu = dq["default_account_quota_gpu_minutes"]

            cursor.execute(
                """
                INSERT INTO accounts (
                    account, quota_cpu_minutes, quota_gpu_minutes, last_updated
                )
                VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT (account) DO
                UPDATE SET quota_cpu_minutes = ?, last_updated = CURRENT_TIMESTAMP
                """,
                (account, quota_cpu_minutes, default_gpu, quota_cpu_minutes),
            )

            conn.commit()

    except sqlite3.Error as e:
        logger.error(f"Failed to set account quota: {e}")
        raise


def set_user_gpu_quota(username: str, quota_gpu_minutes: int) -> None:
    """
    Set GPU quota for a user in the database.

    Args:
        username: The username to set GPU quota for
        quota_gpu_minutes: The quota in GPU minutes (-1 for unlimited)
    """
    try:
        with connect_database() as conn:
            cursor = conn.cursor()
            dq = get_default_quota_settings(conn)
            default_cpu = dq["default_user_quota_cpu_minutes"]

            # Insert or update user with GPU quota
            cursor.execute(
                """
                INSERT INTO users (
                    username, quota_cpu_minutes, quota_gpu_minutes, last_updated
                )
                VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT (username) DO
                UPDATE SET quota_gpu_minutes = ?, last_updated = CURRENT_TIMESTAMP
                """,
                (username, default_cpu, quota_gpu_minutes, quota_gpu_minutes),
            )

            conn.commit()

    except sqlite3.Error as e:
        logger.error(f"Failed to set user GPU quota: {e}")
        raise


def set_account_gpu_quota(account: str, quota_gpu_minutes: int) -> None:
    """
    Set GPU quota for an account in the database.

    Args:
        account: The account to set GPU quota for
        quota_gpu_minutes: The quota in GPU minutes (-1 for unlimited)
    """
    try:
        with connect_database() as conn:
            cursor = conn.cursor()
            dq = get_default_quota_settings(conn)
            default_cpu = dq["default_account_quota_cpu_minutes"]

            cursor.execute(
                """
                INSERT INTO accounts (
                    account, quota_cpu_minutes, quota_gpu_minutes, last_updated
                )
                VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT (account) DO
                UPDATE SET quota_gpu_minutes = ?, last_updated = CURRENT_TIMESTAMP
                """,
                (account, default_cpu, quota_gpu_minutes, quota_gpu_minutes),
            )

            conn.commit()

    except sqlite3.Error as e:
        logger.error(f"Failed to set account GPU quota: {e}")
        raise


def adjust_quota_minutes(
    entity: str, name: str, resource: str, delta_minutes: int
) -> int:
    """
    Adjust CPU/GPU quota of a user or an account by a signed delta.

    The current quota is read and updated in a single immediate transaction, so
    concurrent adjustments are never lost.

    Args:
        entity: "user" or "account"
        name: Username or account name
        resource: "cpu" or "gpu"
        delta_minutes: Signed minutes to add/subtract

    Returns:
        New quota, in minutes

    Raises:
        ValueError: If entity or resource is invalid, the user/account is
            missing, the current quota is unlimited or the resulting quota would
            be negative
    """
    entity_mapping = {
        "user": ("users", "username", "User"),
        "account": ("accounts", "account", "Account"),
    }
    if entity not in entity_mapping:
        raise ValueError(f"Invalid entity type: {entity}")
    if resource not in ("cpu", "gpu"):
        raise ValueError(f"Invalid resource type: {resource}")
    table, key, label = entity_mapping[entity]
    column = f"quota_{resource}_minutes"

    conn = connect_database()
    conn.isolation_level = None  # explicit transaction control
    try:
        cursor = conn.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        try:
            cursor.execute(f"SELECT {column} FROM {table} WHERE {key} = ?", (name,))
            row = cursor.fetchone()
            if row is None:
                raise ValueError(f"{label} not found: {name}")
            current_value = int(row[0])
            if current_value < 0:
                raise ValueError(
                    f"{resource.upper()} quota of {entity} {name} is unlimited"
                )
            updated_value = current_value + delta_minutes
            if updated_value < 0:
                raise ValueError(
                    f"{resource.upper()} quota of {entity} {name} would become "
                    f"negative ({current_value} {delta_minutes:+d} minutes)"
                )
            cursor.execute(
                f"UPDATE {table} SET {column} = ?, "
                f"last_updated = CURRENT_TIMESTAMP WHERE {key} = ?",
                (updated_value, name),
            )
            cursor.execute("COMMIT")
        except BaseException:
            cursor.execute("ROLLBACK")
            raise
        return updated_value
    finally:
        conn.close()


def adjust_consumed_seconds(
    username: str, account: str, resource: str, delta_seconds: int
) -> int:
    """
    Adjust consumed CPU/GPU time of a user/account pair.

    Consumption is stored in seconds, the delta is expressed in seconds. The pair
    row is created when missing, provided both the user and the account exist.
    The resulting consumption is clamped at zero.

    Args:
        username: Username of the pair
        account: Account of the pair
        resource: "cpu" or "gpu"
        delta_seconds: Signed seconds to add/subtract

    Returns:
        New consumed time of the pair, in seconds

    Raises:
        ValueError: If resource is invalid or user/account row is missing
    """
    resource_mapping = {
        "cpu": "consumed_cpu_seconds",
        "gpu": "consumed_gpu_seconds",
    }
    if resource not in resource_mapping:
        raise ValueError(f"Invalid resource type: {resource}")
    consumed_column = resource_mapping[resource]

    with connect_database() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT 1 FROM users WHERE username = ?", (username,))
        if cursor.fetchone() is None:
            raise ValueError(f"User not found: {username}")
        cursor.execute("SELECT 1 FROM accounts WHERE account = ?", (account,))
        if cursor.fetchone() is None:
            raise ValueError(f"Account not found: {account}")

        cursor.execute(
            f"SELECT {consumed_column} FROM user_account_consumption "
            "WHERE username = ? AND account = ?",
            (username, account),
        )
        row = cursor.fetchone()
        current_value = int(row[0] or 0) if row is not None else 0
        updated_value = max(0, current_value + delta_seconds)
        cursor.execute(
            f"""
            INSERT INTO user_account_consumption (
                username, account, {consumed_column}, last_updated
            )
            VALUES (?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT (username, account) DO
            UPDATE SET {consumed_column} = excluded.{consumed_column},
                       last_updated = CURRENT_TIMESTAMP
            """,
            (username, account, updated_value),
        )
        conn.commit()
        return updated_value


def _query_aggregate(
    conn: sqlite3.Connection,
    table: str,
    key: str,
    names: Optional[set[str]],
    include_comments: bool = True,
) -> list[dict[str, Any]]:
    """Return consumption, preallocation, quota aggregates and comments, with
    their last modification date, of users or accounts.

    Consumption is summed over user/account pairs, preallocations over jobs,
    both in seconds. Quotas are in minutes. Consumption sums are correlated
    subqueries so that the preallocations join does not multiply them.

    Args:
        conn: Database connection.
        table: "users" or "accounts".
        key: Primary key column of table ("username" or "account").
        names: Optional set of names to restrict results, None for all.
        include_comments: If False, comments and their last modification date
            are not read and None in results.
    """
    if names is not None and len(names) == 0:
        return []
    comment_columns = (
        "e.comment, e.comment_updated_at" if include_comments else "NULL, NULL"
    )
    comment_group_by = ", e.comment, e.comment_updated_at" if include_comments else ""
    where = ""
    params: tuple[str, ...] = ()
    if names is not None:
        where = f"WHERE e.{key} IN ({','.join(['?'] * len(names))})"
        params = tuple(names)
    cursor = conn.cursor()
    cursor.execute(
        f"""
        SELECT e.{key},
               COALESCE(
                   (SELECT SUM(c.consumed_cpu_seconds)
                    FROM user_account_consumption c
                    WHERE c.{key} = e.{key}),
                   0
               ) as total_consumed_cpu_seconds,
               COALESCE(
                   SUM(j.preallocated_cpu_seconds * COALESCE(j.array_size, 1)),
                   0
               ) as total_preallocated_cpu_seconds,
               e.quota_cpu_minutes,
               COALESCE(
                   (SELECT SUM(c.consumed_gpu_seconds)
                    FROM user_account_consumption c
                    WHERE c.{key} = e.{key}),
                   0
               ) as total_consumed_gpu_seconds,
               COALESCE(
                   SUM(j.preallocated_gpu_seconds * COALESCE(j.array_size, 1)),
                   0
               ) as total_preallocated_gpu_seconds,
               e.quota_gpu_minutes, e.last_updated,
               COALESCE(SUM(COALESCE(j.array_size, 0)), 0) as job_count,
               {comment_columns}
        FROM {table} e
        LEFT JOIN jobs_preallocations j ON e.{key} = j.{key}
        {where}
        GROUP BY e.{key}, e.quota_cpu_minutes, e.quota_gpu_minutes,
                 e.last_updated{comment_group_by}
        ORDER BY e.{key}
        """,
        params,
    )
    results: list[dict[str, Any]] = []
    for row in cursor.fetchall():
        (
            name,
            consumed_cpu,
            prealloc_cpu,
            quota_cpu,
            consumed_gpu,
            prealloc_gpu,
            quota_gpu,
            last_updated,
            job_count,
            comment,
            comment_updated_at,
        ) = row
        results.append(
            {
                key: name,
                "total_consumed_cpu_seconds": int(consumed_cpu or 0),
                "total_preallocated_cpu_seconds": int(prealloc_cpu or 0),
                "quota_cpu_minutes": int(quota_cpu if quota_cpu is not None else -1),
                "total_consumed_gpu_seconds": int(consumed_gpu or 0),
                "total_preallocated_gpu_seconds": int(prealloc_gpu or 0),
                "quota_gpu_minutes": int(quota_gpu if quota_gpu is not None else -1),
                "last_updated": last_updated,
                "job_count": int(job_count or 0),
                "comment": comment or None,
                "comment_updated_at": comment_updated_at,
            }
        )
    return results


def query_users_aggregate(
    conn: sqlite3.Connection,
    usernames: Optional[set[str]] = None,
    include_comments: bool = True,
) -> list[dict[str, Any]]:
    return _query_aggregate(conn, "users", "username", usernames, include_comments)


def query_accounts_aggregate(
    conn: sqlite3.Connection,
    accounts_filter: Optional[set[str]] = None,
    include_comments: bool = True,
) -> list[dict[str, Any]]:
    return _query_aggregate(
        conn, "accounts", "account", accounts_filter, include_comments
    )


def query_consumption_breakdown(
    conn: sqlite3.Connection,
    usernames: Optional[set[str]] = None,
    accounts: Optional[set[str]] = None,
) -> list[dict[str, Any]]:
    """Return consumption of user/account pairs, in seconds.

    With neither filter, all pairs are returned. Otherwise, pairs whose user
    is in usernames or whose account is in accounts are returned. A None or
    empty filter matches no pair when the other filter is given.

    Args:
        conn: Database connection.
        usernames: Optional set of usernames to select pairs.
        accounts: Optional set of accounts to select pairs.
    """
    conditions: list[str] = []
    params: list[str] = []
    if usernames is None and accounts is None:
        conditions.append("1")
    else:
        if usernames:
            conditions.append(f"username IN ({','.join(['?'] * len(usernames))})")
            params.extend(sorted(usernames))
        if accounts:
            conditions.append(f"account IN ({','.join(['?'] * len(accounts))})")
            params.extend(sorted(accounts))
    if not conditions:
        return []
    cursor = conn.cursor()
    cursor.execute(
        f"""
        SELECT username, account, consumed_cpu_seconds, consumed_gpu_seconds,
               last_updated
        FROM user_account_consumption
        WHERE {" OR ".join(conditions)}
        ORDER BY username, account
        """,
        params,
    )
    return [
        {
            "username": username,
            "account": account,
            "consumed_cpu_seconds": int(consumed_cpu or 0),
            "consumed_gpu_seconds": int(consumed_gpu or 0),
            "last_updated": last_updated,
        }
        for username, account, consumed_cpu, consumed_gpu, last_updated in (
            cursor.fetchall()
        )
    ]


def is_operator(conn: sqlite3.Connection, username: str) -> bool:
    cursor = conn.cursor()
    cursor.execute(
        "SELECT 1 FROM operators WHERE username = ?",
        (username,),
    )
    return cursor.fetchone() is not None


def list_operators(conn: sqlite3.Connection) -> list[str]:
    cursor = conn.cursor()
    cursor.execute("SELECT username FROM operators ORDER BY username")
    return [row[0] for row in cursor.fetchall()]


def grant_operator(conn: sqlite3.Connection, username: str) -> None:
    cursor = conn.cursor()
    cursor.execute(
        "INSERT OR IGNORE INTO operators (username) VALUES (?)",
        (username,),
    )
    conn.commit()


def revoke_operator(conn: sqlite3.Connection, username: str) -> None:
    cursor = conn.cursor()
    cursor.execute("DELETE FROM operators WHERE username = ?", (username,))
    conn.commit()


def is_manager(conn: sqlite3.Connection, username: str) -> bool:
    cursor = conn.cursor()
    cursor.execute(
        "SELECT 1 FROM managers WHERE username = ?",
        (username,),
    )
    return cursor.fetchone() is not None


def list_managers(conn: sqlite3.Connection) -> list[str]:
    cursor = conn.cursor()
    cursor.execute("SELECT username FROM managers ORDER BY username")
    return [row[0] for row in cursor.fetchall()]


def grant_manager(conn: sqlite3.Connection, username: str) -> None:
    cursor = conn.cursor()
    cursor.execute(
        "INSERT OR IGNORE INTO managers (username) VALUES (?)",
        (username,),
    )
    conn.commit()


def revoke_manager(conn: sqlite3.Connection, username: str) -> None:
    cursor = conn.cursor()
    cursor.execute(
        "DELETE FROM manager_accounts WHERE manager_username = ?",
        (username,),
    )
    cursor.execute("DELETE FROM managers WHERE username = ?", (username,))
    conn.commit()


def list_manager_accounts(conn: sqlite3.Connection, username: str) -> list[str]:
    cursor = conn.cursor()
    cursor.execute(
        """
        SELECT account FROM manager_accounts
        WHERE manager_username = ?
        ORDER BY account
        """,
        (username,),
    )
    return [row[0] for row in cursor.fetchall()]


def grant_manager_account(
    conn: sqlite3.Connection, username: str, account: str
) -> None:
    cursor = conn.cursor()
    cursor.execute(
        """
        INSERT OR IGNORE INTO manager_accounts (manager_username, account)
        VALUES (?, ?)
        """,
        (username, account),
    )
    conn.commit()


def revoke_manager_account(
    conn: sqlite3.Connection, username: str, account: str
) -> None:
    cursor = conn.cursor()
    cursor.execute(
        """
        DELETE FROM manager_accounts
        WHERE manager_username = ? AND account = ?
        """,
        (username, account),
    )
    conn.commit()


def list_all_manager_accounts(conn: sqlite3.Connection) -> dict[str, list[str]]:
    cursor = conn.cursor()
    cursor.execute(
        """
        SELECT manager_username, account FROM manager_accounts
        ORDER BY manager_username, account
        """
    )
    result: dict[str, list[str]] = {}
    for manager_username, account in cursor.fetchall():
        result.setdefault(manager_username, []).append(account)
    return result


def list_users_with_roles(
    conn: sqlite3.Connection, config_admins: set[str]
) -> list[dict[str, Any]]:
    cursor = conn.cursor()
    cursor.execute("SELECT username FROM users")
    usernames = {row[0] for row in cursor.fetchall()}
    usernames.update(config_admins)
    operators = set(list_operators(conn))
    managers = set(list_managers(conn))
    usernames.update(operators)
    usernames.update(managers)
    manager_accounts = list_all_manager_accounts(conn)

    results: list[dict[str, Any]] = []
    for username in sorted(usernames):
        if username in config_admins:
            role = "admin"
        elif username in operators:
            role = "operator"
        elif username in managers:
            role = "manager"
        else:
            role = "user"
        entry: dict[str, Any] = {"username": username, "role": role}
        if role == "manager":
            entry["accounts"] = manager_accounts.get(username, [])
        results.append(entry)
    return results


def _app_token_from_row(row: tuple[Any, ...]) -> dict[str, Any]:
    token_id, username, name, scopes, created_at, expires_at, revoked_at = row
    return {
        "id": token_id,
        "username": username,
        "name": name,
        "scopes": scopes.split(),
        "created_at": created_at,
        "expires_at": expires_at,
        "revoked_at": revoked_at,
    }


_APP_TOKEN_COLUMNS = "id, username, name, scopes, created_at, expires_at, revoked_at"


def create_app_token(
    conn: sqlite3.Connection,
    token_id: str,
    username: str,
    name: str,
    scopes: list[str],
    created_at: int,
    expires_at: int,
) -> None:
    cursor = conn.cursor()
    cursor.execute(
        """
        INSERT INTO app_tokens (id, username, name, scopes, created_at, expires_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (token_id, username, name, " ".join(scopes), created_at, expires_at),
    )
    conn.commit()


def get_app_token(conn: sqlite3.Connection, token_id: str) -> Optional[dict[str, Any]]:
    cursor = conn.cursor()
    cursor.execute(
        f"SELECT {_APP_TOKEN_COLUMNS} FROM app_tokens WHERE id = ?",
        (token_id,),
    )
    row = cursor.fetchone()
    return None if row is None else _app_token_from_row(row)


def list_app_tokens(
    conn: sqlite3.Connection, username: Optional[str] = None
) -> list[dict[str, Any]]:
    """Return application tokens of the given user, or of all users if None,
    ordered by username and creation time."""
    cursor = conn.cursor()
    query = f"SELECT {_APP_TOKEN_COLUMNS} FROM app_tokens"
    params: tuple[str, ...] = ()
    if username is not None:
        query += " WHERE username = ?"
        params = (username,)
    cursor.execute(query + " ORDER BY username, created_at, id", params)
    return [_app_token_from_row(row) for row in cursor.fetchall()]


def active_app_token_exists(
    conn: sqlite3.Connection, username: str, name: str, now: int
) -> bool:
    """Return whether the user has an active (unrevoked and unexpired)
    application token with this name."""
    cursor = conn.cursor()
    cursor.execute(
        """
        SELECT 1 FROM app_tokens
        WHERE username = ? AND name = ? AND revoked_at IS NULL AND expires_at > ?
        """,
        (username, name, now),
    )
    return cursor.fetchone() is not None


def revoke_app_token(conn: sqlite3.Connection, token_id: str, now: int) -> None:
    cursor = conn.cursor()
    cursor.execute(
        "UPDATE app_tokens SET revoked_at = ? WHERE id = ? AND revoked_at IS NULL",
        (now, token_id),
    )
    conn.commit()
