"""Unit tests for slurm_quota.database."""

from __future__ import annotations

import sqlite3
import threading
from unittest.mock import patch

from slurm_quota.database import (
    adjust_consumed_seconds,
    adjust_quota_minutes,
    append_account_comment,
    append_user_comment,
    connect_database,
    grant_manager,
    grant_manager_account,
    grant_operator,
    init_database,
    is_manager,
    is_operator,
    list_account_users,
    list_manager_accounts,
    list_managers,
    list_operators,
    list_user_accounts,
    list_users_with_roles,
    load_gpu_factors,
    prune_resources,
    query_accounts_aggregate,
    query_consumption_breakdown,
    query_users_aggregate,
    revoke_manager,
    revoke_manager_account,
    revoke_operator,
    set_account_comment,
    set_account_gpu_quota,
    set_account_quota,
    set_user_comment,
    set_user_gpu_quota,
    set_user_quota,
    sync_associations,
    update_user_and_account_resources,
)
from tests.test_support import SlurmQuotaTestCase


class TestLoadGpuFactors(SlurmQuotaTestCase):
    def test_load_gpu_factors(self):
        factors = load_gpu_factors()
        self.assertEqual(factors["__default__"], 1.0)
        init_database()
        with self.db_connection() as conn:
            conn.execute(
                "INSERT INTO gpu_factors (gpu_type, factor) VALUES (?, ?)",
                ("default", 1.25),
            )
            conn.execute(
                "INSERT INTO gpu_factors (gpu_type, factor) VALUES (?, ?)",
                ("h100", 2.5),
            )
            conn.commit()
        factors = load_gpu_factors()
        self.assertEqual(factors["__default__"], 1.25)
        self.assertEqual(factors["h100"], 2.5)


class TestPruneResources(SlurmQuotaTestCase):
    def test_prune_resources_dry_run_counts_without_deleting(self):
        init_database()
        with self.db_connection() as conn:
            conn.executemany(
                "INSERT INTO users (username) VALUES (?)",
                [("u_free",), ("u_orphan_prealloc",), ("u_active_prealloc",)],
            )
            self.insert_consumption(conn, "u_busy", "a_busy", 10, 0)
            conn.executemany(
                "INSERT INTO accounts (account) VALUES (?)",
                [("a_free",), ("a_orphan_prealloc",), ("a_active_prealloc",)],
            )
            conn.executemany(
                """
                INSERT INTO jobs_preallocations (
                    job_uuid, username, account, preallocated_cpu_seconds
                ) VALUES (?, ?, ?, ?)
                """,
                [
                    ("uuid-orphan", "u_orphan_prealloc", "a_orphan_prealloc", 300),
                    ("uuid-active", "u_active_prealloc", "a_active_prealloc", 300),
                ],
            )
            conn.commit()

        with (
            patch(
                "slurm_quota.slurm.collect_active_job_uuids",
                return_value={"uuid-active"},
            ),
            self.assertLogs("slurm_quota", level="INFO") as log_cm,
        ):
            counts = prune_resources({"preallocs", "users", "accounts"}, dry_run=True)

        self.assertEqual(counts, {"preallocs": 1, "users": 3, "accounts": 3})
        self.assertIn(
            "INFO:slurm_quota:Eligible user for pruning: u_free",
            log_cm.output,
        )
        self.assertIn(
            "INFO:slurm_quota:Eligible user for pruning: u_orphan_prealloc",
            log_cm.output,
        )
        self.assertIn(
            "INFO:slurm_quota:Eligible user for pruning: u_active_prealloc",
            log_cm.output,
        )
        self.assertIn(
            "INFO:slurm_quota:Eligible account for pruning: a_free",
            log_cm.output,
        )
        self.assertIn(
            "INFO:slurm_quota:Eligible account for pruning: a_orphan_prealloc",
            log_cm.output,
        )
        self.assertIn(
            "INFO:slurm_quota:Eligible account for pruning: a_active_prealloc",
            log_cm.output,
        )
        with self.db_connection() as conn:
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM jobs_preallocations").fetchone()[0],
                2,
            )
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM users").fetchone()[0], 4
            )
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0], 4
            )

    def test_prune_resources_does_not_call_squeue_with_db_open(self):
        init_database()
        with self.db_connection() as conn:
            conn.execute(
                "INSERT INTO users (username) VALUES (?)",
                ("u1",),
            )
            conn.execute(
                "INSERT INTO accounts (account) VALUES (?)",
                ("a1",),
            )
            conn.execute(
                """
                INSERT INTO jobs_preallocations (
                    job_uuid, username, account, preallocated_cpu_seconds
                ) VALUES (?, ?, ?, ?)
                """,
                ("uuid-orphan", "u1", "a1", 300),
            )
            conn.commit()

        # Count how many prune_resources DB contexts are currently open.
        # prune_resources uses connect_database(); we wrap it so __enter__/__exit__
        # increment/decrement this counter per connection.
        open_connections = 0
        real_connect_database = connect_database

        def tracking_connect_database():
            conn = real_connect_database()

            class TrackingConnection:
                def __enter__(self):
                    nonlocal open_connections
                    open_connections += 1
                    conn.__enter__()
                    return conn

                def __exit__(self, exc_type, exc, tb):
                    nonlocal open_connections
                    open_connections -= 1
                    return conn.__exit__(exc_type, exc, tb)

                def __getattr__(self, name):
                    return getattr(conn, name)

            return TrackingConnection()

        def collect_without_db_lock():
            # Called in place of squeue; must run after the prealloc SELECT
            # connection is closed (open_connections back to 0).
            self.assertEqual(open_connections, 0)
            return set()

        with (
            patch(
                "slurm_quota.database.connect_database",
                side_effect=tracking_connect_database,
            ),
            patch(
                "slurm_quota.slurm.collect_active_job_uuids",
                side_effect=collect_without_db_lock,
            ),
        ):
            counts = prune_resources({"preallocs"}, dry_run=True)

        self.assertEqual(counts, {"preallocs": 1, "users": 0, "accounts": 0})

    def test_prune_resources_users_only_fails_if_prealloc_references_exist(self):
        init_database()
        with self.db_connection() as conn:
            conn.executemany(
                "INSERT INTO users (username) VALUES (?)",
                [("u_free",), ("u_orphan_prealloc",)],
            )
            self.insert_consumption(conn, "u_busy", "a_busy", 1, 0)
            conn.execute(
                "INSERT INTO accounts (account) VALUES (?)",
                ("a1",),
            )
            conn.execute(
                """
                INSERT INTO jobs_preallocations (
                    job_uuid, username, account, preallocated_cpu_seconds
                ) VALUES (?, ?, ?, ?)
                """,
                ("uuid-orphan", "u_orphan_prealloc", "a1", 300),
            )
            conn.commit()

        with self.assertRaises(sqlite3.IntegrityError) as cm:
            prune_resources({"users"}, dry_run=False)
        self.assertIn("Failed to prune users", str(cm.exception))
        with self.db_connection() as conn:
            users = {
                row[0]
                for row in conn.execute("SELECT username FROM users ORDER BY username")
            }
            self.assertEqual(users, {"u_free", "u_orphan_prealloc", "u_busy"})
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM jobs_preallocations").fetchone()[0],
                1,
            )

    def test_prune_resources_all_deletes_orphan_prealloc_then_users_accounts(self):
        init_database()
        with self.db_connection() as conn:
            conn.execute(
                "INSERT INTO users (username) VALUES (?)",
                ("u_orphan_prealloc",),
            )
            conn.execute(
                "INSERT INTO accounts (account) VALUES (?)",
                ("a_orphan_prealloc",),
            )
            conn.execute(
                """
                INSERT INTO jobs_preallocations (
                    job_uuid, username, account, preallocated_cpu_seconds
                ) VALUES (?, ?, ?, ?)
                """,
                ("uuid-orphan", "u_orphan_prealloc", "a_orphan_prealloc", 300),
            )
            conn.commit()

        with (
            patch("slurm_quota.slurm.collect_active_job_uuids", return_value=set()),
            self.assertLogs("slurm_quota", level="INFO") as log_cm,
        ):
            counts = prune_resources({"preallocs", "users", "accounts"}, dry_run=False)

        self.assertEqual(counts, {"preallocs": 1, "users": 1, "accounts": 1})
        self.assertIn(
            "INFO:slurm_quota:Eligible user for pruning: u_orphan_prealloc",
            log_cm.output,
        )
        self.assertIn(
            "INFO:slurm_quota:Eligible account for pruning: a_orphan_prealloc",
            log_cm.output,
        )
        with self.db_connection() as conn:
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM jobs_preallocations").fetchone()[0],
                0,
            )
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM users").fetchone()[0], 0
            )
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0], 0
            )

    def test_prune_resources_applies_user_and_account_filters(self):
        init_database()
        with self.db_connection() as conn:
            conn.executemany(
                "INSERT INTO users (username) VALUES (?)",
                [("u1",), ("u2",)],
            )
            self.insert_consumption(conn, "u_busy", "a_busy", 1, 0)
            conn.executemany(
                "INSERT INTO accounts (account) VALUES (?)",
                [("a1",), ("a2",)],
            )
            self.insert_consumption(conn, "u_busy", "a_busy", 0, 1)
            conn.commit()

        with self.assertLogs("slurm_quota", level="INFO") as log_cm:
            counts = prune_resources(
                {"users", "accounts"},
                dry_run=True,
                user_filter="u1",
                account_filter="a2",
            )

        self.assertEqual(counts, {"preallocs": 0, "users": 1, "accounts": 1})
        self.assertIn(
            "INFO:slurm_quota:Eligible user for pruning: u1",
            log_cm.output,
        )
        self.assertNotIn(
            "INFO:slurm_quota:Eligible user for pruning: u2",
            log_cm.output,
        )
        self.assertIn(
            "INFO:slurm_quota:Eligible account for pruning: a2",
            log_cm.output,
        )
        self.assertNotIn(
            "INFO:slurm_quota:Eligible account for pruning: a1",
            log_cm.output,
        )

    def test_prune_resources_filtered_non_eligible_user_and_account(self):
        init_database()
        with self.db_connection() as conn:
            conn.executemany(
                "INSERT INTO users (username) VALUES (?)",
                [("u_zero",)],
            )
            self.insert_consumption(conn, "u_busy", "a_busy", 3, 0)
            conn.executemany(
                "INSERT INTO accounts (account) VALUES (?)",
                [("a_zero",)],
            )
            self.insert_consumption(conn, "u_busy", "a_busy", 0, 4)
            conn.commit()

        counts = prune_resources(
            {"users", "accounts"},
            dry_run=False,
            user_filter="u_busy",
            account_filter="a_busy",
        )
        self.assertEqual(counts, {"preallocs": 0, "users": 0, "accounts": 0})

        with self.db_connection() as conn:
            users = {
                row[0]
                for row in conn.execute("SELECT username FROM users ORDER BY username")
            }
            accounts = {
                row[0]
                for row in conn.execute("SELECT account FROM accounts ORDER BY account")
            }
            self.assertEqual(users, {"u_busy", "u_zero"})
            self.assertEqual(accounts, {"a_busy", "a_zero"})

    def _insert_filtered_preallocs(self):
        init_database()
        with self.db_connection() as conn:
            conn.executemany(
                "INSERT INTO users (username) VALUES (?)",
                [("u1",), ("u2",)],
            )
            conn.executemany(
                "INSERT INTO accounts (account) VALUES (?)",
                [("a1",), ("a2",)],
            )
            conn.executemany(
                """
                INSERT INTO jobs_preallocations (
                    job_uuid, username, account, preallocated_cpu_seconds
                ) VALUES (?, ?, ?, ?)
                """,
                [
                    ("uuid-u1-a1", "u1", "a1", 300),
                    ("uuid-u1-a2", "u1", "a2", 300),
                    ("uuid-u2-a1", "u2", "a1", 300),
                    ("uuid-u1-a1-active", "u1", "a1", 300),
                ],
            )
            conn.commit()

    def _remaining_prealloc_uuids(self):
        with self.db_connection() as conn:
            return {
                row[0]
                for row in conn.execute("SELECT job_uuid FROM jobs_preallocations")
            }

    def test_prune_resources_preallocs_filtered_by_user(self):
        self._insert_filtered_preallocs()
        with patch(
            "slurm_quota.slurm.collect_active_job_uuids",
            return_value={"uuid-u1-a1-active"},
        ):
            counts = prune_resources({"preallocs"}, user_filter="u1")
        self.assertEqual(counts, {"preallocs": 2, "users": 0, "accounts": 0})
        self.assertEqual(
            self._remaining_prealloc_uuids(), {"uuid-u2-a1", "uuid-u1-a1-active"}
        )

    def test_prune_resources_preallocs_filtered_by_account(self):
        self._insert_filtered_preallocs()
        with patch(
            "slurm_quota.slurm.collect_active_job_uuids",
            return_value={"uuid-u1-a1-active"},
        ):
            counts = prune_resources({"preallocs"}, account_filter="a1")
        self.assertEqual(counts, {"preallocs": 2, "users": 0, "accounts": 0})
        self.assertEqual(
            self._remaining_prealloc_uuids(), {"uuid-u1-a2", "uuid-u1-a1-active"}
        )

    def test_prune_resources_preallocs_filtered_by_user_and_account(self):
        self._insert_filtered_preallocs()
        with patch(
            "slurm_quota.slurm.collect_active_job_uuids",
            return_value={"uuid-u1-a1-active"},
        ):
            counts = prune_resources(
                {"preallocs"}, user_filter="u1", account_filter="a1"
            )
        self.assertEqual(counts, {"preallocs": 1, "users": 0, "accounts": 0})
        self.assertEqual(
            self._remaining_prealloc_uuids(),
            {"uuid-u1-a2", "uuid-u2-a1", "uuid-u1-a1-active"},
        )


class TestUpdateUserAndAccountResources(SlurmQuotaTestCase):
    def test_new_user_and_account_get_default_quotas_from_settings(self):
        init_database()
        with self.db_connection() as conn:
            conn.executemany(
                "UPDATE settings SET value = ? WHERE key = ?",
                [
                    ("5000", "default_user_quota_cpu_minutes"),
                    ("600", "default_user_quota_gpu_minutes"),
                    ("80000", "default_account_quota_cpu_minutes"),
                    ("9000", "default_account_quota_gpu_minutes"),
                ],
            )
            conn.commit()
        update_user_and_account_resources("newu", "newa", 1, None, 1)
        with self.db_connection() as conn:
            u = conn.execute(
                "SELECT quota_cpu_minutes, quota_gpu_minutes FROM users WHERE username=?",
                ("newu",),
            ).fetchone()
            a = conn.execute(
                "SELECT quota_cpu_minutes, quota_gpu_minutes FROM accounts WHERE account=?",
                ("newa",),
            ).fetchone()
        self.assertEqual(u, (5000, 600))
        self.assertEqual(a, (80000, 9000))

    def test_update_user_and_account_resources_does_not_open_nested_db_connection(self):
        init_database()
        open_connections = 0
        real_connect_database = connect_database

        def tracking_connect_database():
            conn = real_connect_database()

            class TrackingConnection:
                def __enter__(self):
                    nonlocal open_connections
                    open_connections += 1
                    conn.__enter__()
                    return conn

                def __exit__(self, exc_type, exc, tb):
                    nonlocal open_connections
                    open_connections -= 1
                    return conn.__exit__(exc_type, exc, tb)

                def __getattr__(self, name):
                    return getattr(conn, name)

            return TrackingConnection()

        with patch(
            "slurm_quota.database.connect_database",
            side_effect=tracking_connect_database,
        ):
            update_user_and_account_resources("u1", "a1", 10, None, 0)

        self.assertEqual(open_connections, 0)

    def test_update_user_and_account_resources(self):
        init_database()
        status = update_user_and_account_resources("u1", "a1", 10, None, 2)
        self.assertEqual(status, "none")
        with self.db_connection() as conn:
            conn.execute(
                "INSERT INTO jobs_preallocations (job_uuid, username, account, preallocated_cpu_seconds, array_size) VALUES (?, ?, ?, ?, ?)",
                ("uuid1", "u1", "a1", 300, 1),
            )
            conn.commit()
        status = update_user_and_account_resources("u1", "a1", 10, "uuid1", 0)
        self.assertEqual(status, "removed")


class TestSetUserQuota(SlurmQuotaTestCase):
    def test_insert_uses_default_gpu_from_settings(self):
        init_database()
        with self.db_connection() as conn:
            conn.execute(
                "UPDATE settings SET value = ? WHERE key = ?",
                ("4242", "default_user_quota_gpu_minutes"),
            )
            conn.commit()
        set_user_quota("fresh", 100)
        with self.db_connection() as conn:
            row = conn.execute(
                "SELECT quota_cpu_minutes, quota_gpu_minutes FROM users WHERE username=?",
                ("fresh",),
            ).fetchone()
        self.assertEqual(row, (100, 4242))

    def test_update_preserves_existing_gpu(self):
        init_database()
        set_user_gpu_quota("u", 99)
        with self.db_connection() as conn:
            conn.execute(
                "UPDATE settings SET value = ? WHERE key = ?",
                ("111", "default_user_quota_cpu_minutes"),
            )
            conn.commit()
        set_user_quota("u", 500)
        with self.db_connection() as conn:
            row = conn.execute(
                "SELECT quota_cpu_minutes, quota_gpu_minutes FROM users WHERE username=?",
                ("u",),
            ).fetchone()
        self.assertEqual(row, (500, 99))


class TestSetAccountQuota(SlurmQuotaTestCase):
    def test_insert_uses_default_gpu_from_settings(self):
        init_database()
        with self.db_connection() as conn:
            conn.execute(
                "UPDATE settings SET value = ? WHERE key = ?",
                ("3333", "default_account_quota_gpu_minutes"),
            )
            conn.commit()
        set_account_quota("fresha", 50)
        with self.db_connection() as conn:
            row = conn.execute(
                "SELECT quota_cpu_minutes, quota_gpu_minutes FROM accounts WHERE account=?",
                ("fresha",),
            ).fetchone()
        self.assertEqual(row, (50, 3333))

    def test_update_preserves_existing_gpu(self):
        init_database()
        set_account_gpu_quota("a", 88)
        with self.db_connection() as conn:
            conn.execute(
                "UPDATE settings SET value = ? WHERE key = ?",
                ("999", "default_account_quota_cpu_minutes"),
            )
            conn.commit()
        set_account_quota("a", 300)
        with self.db_connection() as conn:
            row = conn.execute(
                "SELECT quota_cpu_minutes, quota_gpu_minutes FROM accounts WHERE account=?",
                ("a",),
            ).fetchone()
        self.assertEqual(row, (300, 88))


class TestSetUserGpuQuota(SlurmQuotaTestCase):
    def test_insert_uses_default_cpu_from_settings(self):
        init_database()
        with self.db_connection() as conn:
            conn.execute(
                "UPDATE settings SET value = ? WHERE key = ?",
                ("5151", "default_user_quota_cpu_minutes"),
            )
            conn.commit()
        set_user_gpu_quota("freshg", 200)
        with self.db_connection() as conn:
            row = conn.execute(
                "SELECT quota_cpu_minutes, quota_gpu_minutes FROM users WHERE username=?",
                ("freshg",),
            ).fetchone()
        self.assertEqual(row, (5151, 200))

    def test_update_preserves_existing_cpu(self):
        init_database()
        set_user_quota("v", 400)
        with self.db_connection() as conn:
            conn.execute(
                "UPDATE settings SET value = ? WHERE key = ?",
                ("222", "default_user_quota_gpu_minutes"),
            )
            conn.commit()
        set_user_gpu_quota("v", 77)
        with self.db_connection() as conn:
            row = conn.execute(
                "SELECT quota_cpu_minutes, quota_gpu_minutes FROM users WHERE username=?",
                ("v",),
            ).fetchone()
        self.assertEqual(row, (400, 77))


class TestSetAccountGpuQuota(SlurmQuotaTestCase):
    def test_insert_uses_default_cpu_from_settings(self):
        init_database()
        with self.db_connection() as conn:
            conn.execute(
                "UPDATE settings SET value = ? WHERE key = ?",
                ("6666", "default_account_quota_cpu_minutes"),
            )
            conn.commit()
        set_account_gpu_quota("freshag", 80)
        with self.db_connection() as conn:
            row = conn.execute(
                "SELECT quota_cpu_minutes, quota_gpu_minutes FROM accounts WHERE account=?",
                ("freshag",),
            ).fetchone()
        self.assertEqual(row, (6666, 80))

    def test_update_preserves_existing_cpu(self):
        init_database()
        set_account_quota("b", 250)
        with self.db_connection() as conn:
            conn.execute(
                "UPDATE settings SET value = ? WHERE key = ?",
                ("888", "default_account_quota_gpu_minutes"),
            )
            conn.commit()
        set_account_gpu_quota("b", 44)
        with self.db_connection() as conn:
            row = conn.execute(
                "SELECT quota_cpu_minutes, quota_gpu_minutes FROM accounts WHERE account=?",
                ("b",),
            ).fetchone()
        self.assertEqual(row, (250, 44))


class TestComments(SlurmQuotaTestCase):
    @staticmethod
    def comment(conn, table: str, key: str, name: str):
        row = conn.execute(
            f"SELECT comment FROM {table} WHERE {key} = ?", (name,)
        ).fetchone()
        return None if row is None else row[0]

    def test_set_user_comment_creates_user_with_default_quotas(self):
        init_database()
        with self.db_connection() as conn:
            conn.execute(
                "UPDATE settings SET value = ? WHERE key = ?",
                ("100", "default_user_quota_cpu_minutes"),
            )
            conn.commit()
        set_user_comment("alice", "PhD student")
        with self.db_connection() as conn:
            row = conn.execute(
                "SELECT quota_cpu_minutes, quota_gpu_minutes, comment FROM users "
                "WHERE username = ?",
                ("alice",),
            ).fetchone()
        self.assertEqual(row, (100, -1, "PhD student"))

    def test_set_account_comment_preserves_quotas(self):
        init_database()
        set_account_quota("hpc", 500)
        set_account_comment("hpc", "Project X")
        set_account_comment("hpc", "Project Y")
        with self.db_connection() as conn:
            row = conn.execute(
                "SELECT quota_cpu_minutes, comment FROM accounts WHERE account = ?",
                ("hpc",),
            ).fetchone()
        self.assertEqual(row, (500, "Project Y"))

    def test_set_comment_clears_with_none_or_empty(self):
        init_database()
        set_user_comment("alice", "PhD student")
        set_user_comment("alice", None)
        set_account_comment("hpc", "Project X")
        set_account_comment("hpc", "")
        with self.db_connection() as conn:
            self.assertIsNone(self.comment(conn, "users", "username", "alice"))
            self.assertIsNone(self.comment(conn, "accounts", "account", "hpc"))

    def test_append_user_comment(self):
        init_database()
        set_user_quota("alice", 100)
        append_user_comment("alice", "first")
        append_user_comment("alice", "second")
        with self.db_connection() as conn:
            self.assertEqual(
                self.comment(conn, "users", "username", "alice"), "first | second"
            )

    def test_append_account_comment_after_existing_comment(self):
        init_database()
        set_account_comment("hpc", "Project X")
        append_account_comment("hpc", "extension approved")
        with self.db_connection() as conn:
            self.assertEqual(
                self.comment(conn, "accounts", "account", "hpc"),
                "Project X | extension approved",
            )

    def test_append_comment_ignores_missing_entity(self):
        init_database()
        append_user_comment("ghost", "text")
        append_account_comment("ghost", "text")
        with self.db_connection() as conn:
            self.assertIsNone(
                conn.execute("SELECT 1 FROM users WHERE username = 'ghost'").fetchone()
            )
            self.assertIsNone(
                conn.execute(
                    "SELECT 1 FROM accounts WHERE account = 'ghost'"
                ).fetchone()
            )

    def test_aggregates_return_comments(self):
        init_database()
        with self.db_connection() as conn:
            self.insert_consumption(conn, "alice", "hpc")
            self.insert_consumption(conn, "bob", "hpc")
            conn.commit()
        set_user_comment("alice", "PhD student")
        set_account_comment("hpc", "Project X")
        with self.db_connection() as conn:
            users = query_users_aggregate(conn)
            accounts = query_accounts_aggregate(conn)
        self.assertEqual(
            [(user["username"], user["comment"]) for user in users],
            [("alice", "PhD student"), ("bob", None)],
        )
        self.assertEqual(accounts[0]["comment"], "Project X")

    def test_aggregates_without_comments(self):
        init_database()
        with self.db_connection() as conn:
            self.insert_consumption(conn, "alice", "hpc", cpu_minutes=1)
            conn.commit()
        set_user_comment("alice", "PhD student")
        set_account_comment("hpc", "Project X")
        with self.db_connection() as conn:
            (user,) = query_users_aggregate(conn, include_comments=False)
            (account,) = query_accounts_aggregate(conn, include_comments=False)
        for row in (user, account):
            self.assertIsNone(row["comment"])
            self.assertIsNone(row["comment_updated_at"])
            self.assertEqual(row["total_consumed_cpu_seconds"], 60)

    @staticmethod
    def comment_updated_at(conn, table: str, key: str, name: str):
        return conn.execute(
            f"SELECT comment_updated_at FROM {table} WHERE {key} = ?", (name,)
        ).fetchone()[0]

    def test_set_comment_updates_date(self):
        init_database()
        with patch("slurm_quota.database.time.time", return_value=1000.5):
            set_user_comment("alice", "PhD student")
            set_account_comment("hpc", "Project X")
        with patch("slurm_quota.database.time.time", return_value=2000):
            set_account_comment("hpc", "Project Y")
        with self.db_connection() as conn:
            self.assertEqual(
                self.comment_updated_at(conn, "users", "username", "alice"), 1000
            )
            self.assertEqual(
                self.comment_updated_at(conn, "accounts", "account", "hpc"), 2000
            )

    def test_clear_comment_clears_date(self):
        init_database()
        set_user_comment("alice", "PhD student")
        set_user_comment("alice", None)
        set_account_comment("hpc", "Project X")
        set_account_comment("hpc", "")
        with self.db_connection() as conn:
            self.assertIsNone(
                self.comment_updated_at(conn, "users", "username", "alice")
            )
            self.assertIsNone(
                self.comment_updated_at(conn, "accounts", "account", "hpc")
            )

    def test_append_comment_updates_date(self):
        init_database()
        set_user_quota("alice", 100)
        with patch("slurm_quota.database.time.time", return_value=1000):
            set_account_comment("hpc", "Project X")
        with patch("slurm_quota.database.time.time", return_value=3000):
            append_user_comment("alice", "first")
            append_account_comment("hpc", "extension approved")
        with self.db_connection() as conn:
            self.assertEqual(
                self.comment_updated_at(conn, "users", "username", "alice"), 3000
            )
            self.assertEqual(
                self.comment_updated_at(conn, "accounts", "account", "hpc"), 3000
            )

    def test_aggregates_return_comment_dates(self):
        init_database()
        with self.db_connection() as conn:
            self.insert_consumption(conn, "alice", "hpc")
            self.insert_consumption(conn, "bob", "hpc")
            conn.commit()
        with patch("slurm_quota.database.time.time", return_value=1000):
            set_user_comment("alice", "PhD student")
            set_account_comment("hpc", "Project X")
        with self.db_connection() as conn:
            users = query_users_aggregate(conn)
            accounts = query_accounts_aggregate(conn)
        self.assertEqual(
            [(user["username"], user["comment_updated_at"]) for user in users],
            [("alice", 1000), ("bob", None)],
        )
        self.assertEqual(accounts[0]["comment_updated_at"], 1000)


class TestAdjustConsumedSeconds(SlurmQuotaTestCase):
    def test_adjust_pair_cpu_adds_seconds(self):
        init_database()
        with self.db_connection() as conn:
            self.insert_consumption(conn, "alice", "hpc", cpu_minutes=100)
            self.insert_consumption(conn, "alice", "dev", cpu_minutes=7)
            conn.commit()

        new_value = adjust_consumed_seconds("alice", "hpc", "cpu", 1500)
        self.assertEqual(new_value, 7500)

        with self.db_connection() as conn:
            self.assertEqual(self.pair_consumption(conn, "alice", "hpc"), (7500, 0))
            self.assertEqual(self.pair_consumption(conn, "alice", "dev"), (420, 0))

    def test_adjust_creates_missing_pair(self):
        init_database()
        with self.db_connection() as conn:
            self.insert_consumption(conn, "alice", "hpc", cpu_minutes=10)
            self.insert_consumption(conn, "bob", "dev", gpu_minutes=10)
            conn.commit()

        new_value = adjust_consumed_seconds("alice", "dev", "gpu", 180)
        self.assertEqual(new_value, 180)

        with self.db_connection() as conn:
            self.assertEqual(self.pair_consumption(conn, "alice", "dev"), (0, 180))

    def test_adjust_pair_gpu_clamps_to_zero(self):
        init_database()
        with self.db_connection() as conn:
            self.insert_consumption(conn, "alice", "hpc", gpu_minutes=40)
            conn.commit()

        new_value = adjust_consumed_seconds("alice", "hpc", "gpu", -6000)
        self.assertEqual(new_value, 0)

        with self.db_connection() as conn:
            self.assertEqual(self.pair_consumption(conn, "alice", "hpc"), (0, 0))

    def test_adjust_adds_sub_minute_seconds(self):
        init_database()
        with self.db_connection() as conn:
            self.insert_consumption(conn, "alice", "hpc")
            conn.execute(
                "UPDATE user_account_consumption SET consumed_cpu_seconds = 119"
            )
            conn.commit()

        self.assertEqual(adjust_consumed_seconds("alice", "hpc", "cpu", 1), 120)
        with self.db_connection() as conn:
            self.assertEqual(self.pair_consumption(conn, "alice", "hpc"), (120, 0))

    def test_adjust_raises_for_missing_user(self):
        init_database()
        with self.db_connection() as conn:
            conn.execute("INSERT INTO accounts (account) VALUES ('hpc')")
            conn.commit()
        with self.assertRaisesRegex(ValueError, "User not found: missing"):
            adjust_consumed_seconds("missing", "hpc", "cpu", 1)

    def test_adjust_raises_for_missing_account(self):
        init_database()
        with self.db_connection() as conn:
            conn.execute("INSERT INTO users (username) VALUES ('alice')")
            conn.commit()
        with self.assertRaisesRegex(ValueError, "Account not found: missing"):
            adjust_consumed_seconds("alice", "missing", "cpu", 1)

    def test_adjust_rejects_invalid_resource_type(self):
        with self.assertRaisesRegex(ValueError, "Invalid resource type: mem"):
            adjust_consumed_seconds("alice", "hpc", "mem", 1)


class TestAdjustQuotaMinutes(SlurmQuotaTestCase):
    def _quotas(self, table: str, key: str, name: str) -> tuple[int, int]:
        with self.db_connection() as conn:
            return conn.execute(
                f"SELECT quota_cpu_minutes, quota_gpu_minutes FROM {table} "
                f"WHERE {key} = ?",
                (name,),
            ).fetchone()

    def test_adjust_user_cpu_quota(self):
        init_database()
        set_user_quota("alice", 600)
        set_user_gpu_quota("alice", 60)
        self.assertEqual(adjust_quota_minutes("user", "alice", "cpu", 120), 720)
        self.assertEqual(self._quotas("users", "username", "alice"), (720, 60))

    def test_adjust_user_gpu_quota_down(self):
        init_database()
        set_user_quota("alice", 600)
        set_user_gpu_quota("alice", 60)
        self.assertEqual(adjust_quota_minutes("user", "alice", "gpu", -60), 0)
        self.assertEqual(self._quotas("users", "username", "alice"), (600, 0))

    def test_adjust_account_quotas(self):
        init_database()
        set_account_quota("hpc", 1000)
        set_account_gpu_quota("hpc", 100)
        self.assertEqual(adjust_quota_minutes("account", "hpc", "cpu", -400), 600)
        self.assertEqual(adjust_quota_minutes("account", "hpc", "gpu", 50), 150)
        self.assertEqual(self._quotas("accounts", "account", "hpc"), (600, 150))

    def test_adjust_rejects_unlimited_quota(self):
        init_database()
        set_user_quota("alice", -1)
        with self.assertRaisesRegex(ValueError, "CPU quota of user alice is unlimited"):
            adjust_quota_minutes("user", "alice", "cpu", 60)
        self.assertEqual(self._quotas("users", "username", "alice")[0], -1)

    def test_adjust_rejects_negative_result(self):
        init_database()
        set_account_gpu_quota("hpc", 30)
        with self.assertRaisesRegex(
            ValueError,
            r"GPU quota of account hpc would become negative \(30 -31 minutes\)",
        ):
            adjust_quota_minutes("account", "hpc", "gpu", -31)
        self.assertEqual(self._quotas("accounts", "account", "hpc")[1], 30)

    def test_adjust_rejects_missing_user(self):
        init_database()
        with self.assertRaisesRegex(ValueError, "User not found: missing"):
            adjust_quota_minutes("user", "missing", "cpu", 60)

    def test_adjust_rejects_missing_account(self):
        init_database()
        with self.assertRaisesRegex(ValueError, "Account not found: missing"):
            adjust_quota_minutes("account", "missing", "cpu", 60)

    def test_adjust_rejects_invalid_entity_and_resource(self):
        with self.assertRaisesRegex(ValueError, "Invalid entity type: group"):
            adjust_quota_minutes("group", "alice", "cpu", 1)
        with self.assertRaisesRegex(ValueError, "Invalid resource type: mem"):
            adjust_quota_minutes("user", "alice", "mem", 1)

    def test_concurrent_adjustments_are_not_lost(self):
        init_database()
        set_user_quota("alice", 1000)
        errors: list[BaseException] = []

        def worker(delta: int) -> None:
            try:
                for _ in range(10):
                    adjust_quota_minutes("user", "alice", "cpu", delta)
            except BaseException as exc:  # pragma: no cover - reported below
                errors.append(exc)

        threads = [
            threading.Thread(target=worker, args=(delta,))
            for delta in (1, 2, 3, -1, 5, 10, -2, 7)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        self.assertEqual(self._quotas("users", "username", "alice")[0], 1000 + 10 * 25)


class TestUserAccountConsumption(SlurmQuotaTestCase):
    def test_charge_records_seconds_per_pair(self):
        init_database()
        update_user_and_account_resources("u1", "a1", 90, None, 30)
        update_user_and_account_resources("u1", "a1", 10, None, 0)
        update_user_and_account_resources("u1", "a2", 600, None, 0)
        with self.db_connection() as conn:
            self.assertEqual(self.pair_consumption(conn, "u1", "a1"), (100, 30))
            self.assertEqual(self.pair_consumption(conn, "u1", "a2"), (600, 0))

    def test_aggregates_sum_pairs_in_seconds(self):
        init_database()
        update_user_and_account_resources("u1", "a1", 90, None, 130)
        update_user_and_account_resources("u1", "a2", 600, None, 0)
        update_user_and_account_resources("u2", "a1", 60, None, 0)
        with self.db_connection() as conn:
            users = {u["username"]: u for u in query_users_aggregate(conn)}
            accounts = {a["account"]: a for a in query_accounts_aggregate(conn)}
        # Sums are not rounded to minutes
        self.assertEqual(users["u1"]["total_consumed_cpu_seconds"], 690)
        self.assertEqual(users["u1"]["total_consumed_gpu_seconds"], 130)
        self.assertEqual(users["u2"]["total_consumed_cpu_seconds"], 60)
        self.assertEqual(accounts["a1"]["total_consumed_cpu_seconds"], 150)
        self.assertEqual(accounts["a2"]["total_consumed_cpu_seconds"], 600)

    def test_aggregates_do_not_multiply_consumption_with_preallocations(self):
        init_database()
        with self.db_connection() as conn:
            self.insert_consumption(conn, "u1", "a1", cpu_minutes=10)
            self.insert_consumption(conn, "u1", "a2", cpu_minutes=5)
            conn.executemany(
                """
                INSERT INTO jobs_preallocations (
                    job_uuid, username, account, preallocated_cpu_seconds, array_size
                ) VALUES (?, ?, ?, ?, ?)
                """,
                [("j1", "u1", "a1", 300, 2), ("j2", "u1", "a1", 60, 1)],
            )
            conn.commit()
            users = query_users_aggregate(conn, {"u1"})
            accounts = query_accounts_aggregate(conn, {"a1"})
        self.assertEqual(users[0]["total_consumed_cpu_seconds"], 900)
        self.assertEqual(users[0]["total_preallocated_cpu_seconds"], 660)
        self.assertEqual(users[0]["job_count"], 3)
        self.assertEqual(accounts[0]["total_consumed_cpu_seconds"], 600)
        self.assertEqual(accounts[0]["total_preallocated_cpu_seconds"], 660)

    def test_prune_removes_zero_pairs_with_user(self):
        init_database()
        with self.db_connection() as conn:
            self.insert_consumption(conn, "u_zero", "a1")
            self.insert_consumption(conn, "u_busy", "a1", cpu_minutes=1)
            conn.commit()
        counts = prune_resources({"users", "accounts"})
        self.assertEqual(counts, {"preallocs": 0, "users": 1, "accounts": 0})
        with self.db_connection() as conn:
            pairs = conn.execute(
                "SELECT username, account FROM user_account_consumption"
            ).fetchall()
        self.assertEqual(pairs, [("u_busy", "a1")])


class TestQueryUsersAggregate(SlurmQuotaTestCase):
    def test_query_users_aggregate(self):
        init_database()
        with self.db_connection() as conn:
            self.insert_consumption(conn, "u1", "a1", cpu_minutes=10)
            conn.execute(
                "INSERT INTO jobs_preallocations (job_uuid, username, account, preallocated_cpu_seconds, array_size) VALUES (?, ?, ?, ?, ?)",
                ("j1", "u1", "a1", 300, 2),
            )
            conn.commit()
            users = query_users_aggregate(conn)
        self.assertEqual(users[0]["total_consumed_cpu_seconds"], 600)
        self.assertEqual(users[0]["total_preallocated_cpu_seconds"], 600)
        self.assertEqual(users[0]["job_count"], 2)

    def test_query_users_aggregate_sums_preallocated_seconds(self):
        init_database()
        with self.db_connection() as conn:
            self.insert_consumption(conn, "u1", "a1")
            conn.executemany(
                """
                INSERT INTO jobs_preallocations (
                    job_uuid, username, account, preallocated_cpu_seconds,
                    preallocated_gpu_seconds, array_size
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                [("j1", "u1", "a1", 90, 45, 1), ("j2", "u1", "a1", 50, 25, 2)],
            )
            conn.commit()
            users = query_users_aggregate(conn)
        # Seconds are summed over jobs and array elements, not rounded
        self.assertEqual(users[0]["total_preallocated_cpu_seconds"], 190)
        self.assertEqual(users[0]["total_preallocated_gpu_seconds"], 95)


class TestQueryAccountsAggregate(SlurmQuotaTestCase):
    def test_query_accounts_aggregate(self):
        init_database()
        with self.db_connection() as conn:
            self.insert_consumption(conn, "u1", "a1", cpu_minutes=20)
            conn.execute(
                "INSERT INTO jobs_preallocations (job_uuid, username, account, preallocated_cpu_seconds, array_size) VALUES (?, ?, ?, ?, ?)",
                ("j1", "u1", "a1", 300, 2),
            )
            conn.commit()
            accounts = query_accounts_aggregate(conn, {"a1"})
        self.assertEqual(accounts[0]["account"], "a1")
        self.assertEqual(accounts[0]["total_consumed_cpu_seconds"], 1200)


class TestQueryConsumptionBreakdown(SlurmQuotaTestCase):
    def setUp(self):
        super().setUp()
        init_database()
        update_user_and_account_resources("u1", "a1", 90, None, 30)
        update_user_and_account_resources("u1", "a2", 600, None, 0)
        update_user_and_account_resources("u2", "a1", 60, None, 0)
        update_user_and_account_resources("u3", "a3", 5, None, 0)

    def _pairs(self, usernames=None, accounts=None):
        with self.db_connection() as conn:
            rows = query_consumption_breakdown(conn, usernames, accounts)
        return [(r["username"], r["account"]) for r in rows]

    def test_all_pairs_without_filter(self):
        self.assertEqual(
            self._pairs(), [("u1", "a1"), ("u1", "a2"), ("u2", "a1"), ("u3", "a3")]
        )

    def test_pair_values_in_seconds(self):
        with self.db_connection() as conn:
            rows = query_consumption_breakdown(conn, {"u1"}, None)
        self.assertEqual(rows[0]["consumed_cpu_seconds"], 90)
        self.assertEqual(rows[0]["consumed_gpu_seconds"], 30)
        self.assertIsNotNone(rows[0]["last_updated"])

    def test_filter_by_usernames(self):
        self.assertEqual(self._pairs(usernames={"u1"}), [("u1", "a1"), ("u1", "a2")])

    def test_filter_by_accounts(self):
        self.assertEqual(self._pairs(accounts={"a1"}), [("u1", "a1"), ("u2", "a1")])

    def test_filters_are_combined_with_or(self):
        self.assertEqual(
            self._pairs(usernames={"u3"}, accounts={"a1"}),
            [("u1", "a1"), ("u2", "a1"), ("u3", "a3")],
        )

    def test_empty_filters_select_nothing(self):
        self.assertEqual(self._pairs(usernames=set()), [])
        self.assertEqual(self._pairs(usernames=set(), accounts=set()), [])
        self.assertEqual(self._pairs(usernames=set(), accounts={"a3"}), [("u3", "a3")])


class TestOperatorsAndManagers(SlurmQuotaTestCase):
    def setUp(self):
        super().setUp()
        init_database()

    def test_is_operator_false_until_granted(self):
        with self.db_connection() as conn:
            self.assertFalse(is_operator(conn, "carol"))
            grant_operator(conn, "carol")
            self.assertTrue(is_operator(conn, "carol"))

    def test_list_operators_returns_sorted_usernames(self):
        with self.db_connection() as conn:
            self.assertEqual(list_operators(conn), [])
            grant_operator(conn, "carol")
            grant_operator(conn, "bob")
            self.assertEqual(list_operators(conn), ["bob", "carol"])

    def test_grant_operator_is_idempotent(self):
        with self.db_connection() as conn:
            grant_operator(conn, "bob")
            grant_operator(conn, "bob")
            self.assertEqual(list_operators(conn), ["bob"])

    def test_revoke_operator_removes_entry(self):
        with self.db_connection() as conn:
            grant_operator(conn, "bob")
            revoke_operator(conn, "bob")
            self.assertFalse(is_operator(conn, "bob"))
            self.assertEqual(list_operators(conn), [])

    def test_is_manager_false_until_granted(self):
        with self.db_connection() as conn:
            self.assertFalse(is_manager(conn, "carol"))
            grant_manager(conn, "carol")
            self.assertTrue(is_manager(conn, "carol"))

    def test_list_managers_returns_sorted_usernames(self):
        with self.db_connection() as conn:
            self.assertEqual(list_managers(conn), [])
            grant_manager(conn, "carol")
            grant_manager(conn, "bob")
            self.assertEqual(list_managers(conn), ["bob", "carol"])

    def test_manager_accounts_round_trip(self):
        with self.db_connection() as conn:
            grant_manager(conn, "bob")
            grant_manager_account(conn, "bob", "hpc")
            grant_manager_account(conn, "bob", "dev")
            self.assertEqual(list_manager_accounts(conn, "bob"), ["dev", "hpc"])
            revoke_manager_account(conn, "bob", "dev")
            self.assertEqual(list_manager_accounts(conn, "bob"), ["hpc"])

    def test_revoke_manager_cascades_accounts(self):
        with self.db_connection() as conn:
            grant_manager(conn, "bob")
            grant_manager_account(conn, "bob", "hpc")
            revoke_manager(conn, "bob")
            self.assertFalse(is_manager(conn, "bob"))
            self.assertEqual(list_manager_accounts(conn, "bob"), [])

    def test_list_users_with_roles_merges_users_admins_operators_and_managers(self):
        with self.db_connection() as conn:
            self.insert_consumption(conn, "bob", "hpc", cpu_minutes=10)
            grant_operator(conn, "carol")
            grant_manager(conn, "dave")
            grant_manager_account(conn, "dave", "hpc")
            conn.commit()

            entries = {
                entry["username"]: entry
                for entry in list_users_with_roles(conn, {"alice"})
            }
        self.assertEqual(entries["alice"]["role"], "admin")
        self.assertEqual(entries["bob"]["role"], "user")
        self.assertEqual(entries["carol"]["role"], "operator")
        self.assertEqual(entries["dave"]["role"], "manager")
        self.assertEqual(entries["dave"]["accounts"], ["hpc"])

    def test_list_users_with_roles_includes_admin_without_db_user_row(self):
        with self.db_connection() as conn:
            roles = list_users_with_roles(conn, {"alice"})
        self.assertEqual(roles, [{"username": "alice", "role": "admin"}])


class TestDatabaseConfiguration(SlurmQuotaTestCase):
    def test_connect_database_sets_busy_timeout(self):
        init_database()
        with connect_database() as conn:
            timeout = conn.execute("PRAGMA busy_timeout").fetchone()[0]
            self.assertEqual(int(timeout), 5000)

    def test_connect_database_enables_foreign_keys(self):
        init_database()
        with connect_database() as conn, self.assertRaises(sqlite3.IntegrityError):
            conn.execute(
                """
                    INSERT INTO jobs_preallocations (
                        job_uuid, username, account, preallocated_cpu_seconds
                    ) VALUES (?, ?, ?, ?)
                    """,
                ("job1", "missing_user", "missing_account", 600),
            )

    def test_init_database_enables_wal(self):
        init_database()
        with self.db_connection() as conn:
            mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
            self.assertEqual(mode.lower(), "wal")

    def test_init_database_enables_wal_on_existing_db(self):
        with sqlite3.connect(self.db_path) as conn:
            conn.execute("CREATE TABLE users (username TEXT PRIMARY KEY)")
            conn.commit()
        with self.db_connection() as conn:
            mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
            self.assertNotEqual(mode.lower(), "wal")

        init_database()

        with self.db_connection() as conn:
            mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
            self.assertEqual(mode.lower(), "wal")


class TestSyncAssociations(SlurmQuotaTestCase):
    def setUp(self):
        super().setUp()
        init_database()

    def _associations(self) -> set[tuple[str, str]]:
        with self.db_connection() as conn:
            return set(conn.execute("SELECT username, account FROM slurm_associations"))

    def test_sync_inserts_associations_in_empty_cache(self):
        result = sync_associations({("alice", "hpc"), ("bob", "hpc")})
        self.assertEqual(result.added, [("alice", "hpc"), ("bob", "hpc")])
        self.assertEqual(result.removed, [])
        self.assertEqual(self._associations(), {("alice", "hpc"), ("bob", "hpc")})

    def test_sync_replaces_associations(self):
        sync_associations({("alice", "hpc"), ("bob", "hpc")})
        result = sync_associations({("alice", "hpc"), ("alice", "dev")})
        self.assertEqual(result.added, [("alice", "dev")])
        self.assertEqual(result.removed, [("bob", "hpc")])
        self.assertEqual(self._associations(), {("alice", "hpc"), ("alice", "dev")})

    def test_sync_empty_associations(self):
        sync_associations({("alice", "hpc")})
        result = sync_associations(set())
        self.assertEqual(result.added, [])
        self.assertEqual(result.removed, [("alice", "hpc")])
        self.assertEqual(self._associations(), set())

    def test_list_user_accounts_and_account_users(self):
        sync_associations({("alice", "hpc"), ("alice", "dev"), ("bob", "hpc")})
        with self.db_connection() as conn:
            self.assertEqual(list_user_accounts(conn, "alice"), {"hpc", "dev"})
            self.assertEqual(list_user_accounts(conn, "carol"), set())
            self.assertEqual(list_account_users(conn, "hpc"), {"alice", "bob"})
            self.assertEqual(list_account_users(conn, "other"), set())
