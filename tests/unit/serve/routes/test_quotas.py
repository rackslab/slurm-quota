"""Unit tests for /quotas endpoints."""

from __future__ import annotations

import sqlite3
from unittest.mock import patch

from werkzeug.exceptions import NotFound

from slurm_quota.database import (
    grant_operator,
    init_database,
    set_account_gpu_quota,
    set_account_quota,
    set_user_gpu_quota,
    set_user_quota,
)
from tests.unit.serve.routes.base import ServeRoutesTestCase, app


class TestQuotasRoute(ServeRoutesTestCase):
    def _update_settings(self, **values: int) -> None:
        with self.db_connection() as conn:
            for key, value in values.items():
                conn.execute(
                    "UPDATE settings SET value = ? WHERE key = ?",
                    (str(value), key),
                )
            conn.commit()

    def test_admin_sets_user_cpu_quota(self):
        init_database()
        client = app.test_client()
        with self.assertLogs("slurm_quota", level="INFO") as log_cm:
            resp = client.put(
                "/quotas/users/bob/cpu",
                headers=self._headers("alice"),
                json={"quota_minutes": 500},
            )
        self.assertEqual(resp.status_code, 204)
        self.assertEqual(
            log_cm.output,
            [
                "INFO:slurm_quota:quota user cpu: by=alice name=bob value=500 reason=n/a",
            ],
        )
        with self.db_connection() as conn:
            row = conn.execute(
                "SELECT quota_cpu_minutes FROM users WHERE username = ?",
                ("bob",),
            ).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row[0], 500)

    def test_manager_sets_user_gpu_quota(self):
        init_database()
        with self.db_connection() as conn:
            grant_operator(conn, "carol")
            conn.commit()
        client = app.test_client()
        with self.assertLogs("slurm_quota", level="INFO") as log_cm:
            resp = client.put(
                "/quotas/users/bob/gpu",
                headers=self._headers("carol"),
                json={"quota_minutes": 120},
            )
        self.assertEqual(resp.status_code, 204)
        self.assertEqual(
            log_cm.output,
            [
                "INFO:slurm_quota:quota user gpu: by=carol name=bob value=120 reason=n/a",
            ],
        )
        with self.db_connection() as conn:
            row = conn.execute(
                "SELECT quota_gpu_minutes FROM users WHERE username = ?",
                ("bob",),
            ).fetchone()
        self.assertEqual(row[0], 120)

    def test_admin_sets_account_cpu_quota(self):
        init_database()
        client = app.test_client()
        with self.assertLogs("slurm_quota", level="INFO") as log_cm:
            resp = client.put(
                "/quotas/accounts/hpc/cpu",
                headers=self._headers("alice"),
                json={"quota_minutes": -1},
            )
        self.assertEqual(resp.status_code, 204)
        self.assertEqual(
            log_cm.output,
            [
                "INFO:slurm_quota:quota account cpu: by=alice name=hpc value=-1 reason=n/a",
            ],
        )
        with self.db_connection() as conn:
            row = conn.execute(
                "SELECT quota_cpu_minutes FROM accounts WHERE account = ?",
                ("hpc",),
            ).fetchone()
        self.assertEqual(row[0], -1)

    def test_manager_sets_account_gpu_quota(self):
        init_database()
        with self.db_connection() as conn:
            grant_operator(conn, "carol")
            conn.commit()
        client = app.test_client()
        with self.assertLogs("slurm_quota", level="INFO") as log_cm:
            resp = client.put(
                "/quotas/accounts/hpc/gpu",
                headers=self._headers("carol"),
                json={"quota_minutes": 900},
            )
        self.assertEqual(resp.status_code, 204)
        self.assertEqual(
            log_cm.output,
            [
                "INFO:slurm_quota:quota account gpu: by=carol name=hpc value=900 reason=n/a",
            ],
        )
        with self.db_connection() as conn:
            row = conn.execute(
                "SELECT quota_gpu_minutes FROM accounts WHERE account = ?",
                ("hpc",),
            ).fetchone()
        self.assertEqual(row[0], 900)

    def test_user_cannot_set_quota(self):
        init_database()
        self._request_expecting_abort(
            "PUT",
            "/quotas/users/bob/cpu",
            403,
            description="Insufficient permissions",
            headers=self._headers("bob"),
            json={"quota_minutes": 100},
        )

    def test_invalid_username_returns_400(self):
        self._request_expecting_abort(
            "PUT",
            "/quotas/users/bad name/cpu",
            400,
            description="Invalid username",
            headers=self._headers("alice"),
            json={"quota_minutes": 100},
        )

    def test_invalid_account_returns_400(self):
        self._request_expecting_abort(
            "PUT",
            "/quotas/accounts/bad account/cpu",
            400,
            description="Invalid account",
            headers=self._headers("alice"),
            json={"quota_minutes": 100},
        )

    def test_admin_sets_user_cpu_quota_with_at_sign(self):
        init_database()
        client = app.test_client()
        resp = client.put(
            "/quotas/users/alice@site/cpu",
            headers=self._headers("alice"),
            json={"quota_minutes": 500},
        )
        self.assertEqual(resp.status_code, 204)
        with self.db_connection() as conn:
            row = conn.execute(
                "SELECT quota_cpu_minutes FROM users WHERE username = ?",
                ("alice@site",),
            ).fetchone()
        self.assertEqual(row[0], 500)

    def test_admin_sets_account_cpu_quota_with_at_sign(self):
        init_database()
        client = app.test_client()
        resp = client.put(
            "/quotas/accounts/lab@site/cpu",
            headers=self._headers("alice"),
            json={"quota_minutes": 900},
        )
        self.assertEqual(resp.status_code, 204)
        with self.db_connection() as conn:
            row = conn.execute(
                "SELECT quota_cpu_minutes FROM accounts WHERE account = ?",
                ("lab@site",),
            ).fetchone()
        self.assertEqual(row[0], 900)

    def test_invalid_body_returns_400(self):
        resp = self._request_expecting_abort(
            "PUT",
            "/quotas/users/bob/cpu",
            400,
            description="quota_minutes must be an integer >= -1",
            headers=self._headers("alice"),
            json={"quota_minutes": -2},
        )
        self.assertEqual(
            resp.get_json(),
            {
                "error": "bad_request",
                "message": "quota_minutes must be an integer >= -1",
            },
        )

    def test_missing_quota_minutes_returns_400(self):
        self._request_expecting_abort(
            "PUT",
            "/quotas/users/bob/cpu",
            400,
            description="quota_minutes must be an integer >= -1",
            headers=self._headers("alice"),
            json={},
        )

    def test_set_quota_logs_reason_when_provided(self):
        init_database()
        client = app.test_client()
        with self.assertLogs("slurm_quota", level="INFO") as log_cm:
            resp = client.put(
                "/quotas/users/bob/cpu",
                headers=self._headers("alice"),
                json={"quota_minutes": 500, "reason": "project extension approved"},
            )
        self.assertEqual(resp.status_code, 204)
        self.assertEqual(
            log_cm.output,
            [
                "INFO:slurm_quota:quota user cpu: by=alice name=bob value=500 "
                "reason='project extension approved'",
            ],
        )

    def test_set_quota_rejects_empty_reason(self):
        resp = self._request_expecting_abort(
            "PUT",
            "/quotas/users/bob/cpu",
            400,
            description="reason must not be empty",
            headers=self._headers("alice"),
            json={"quota_minutes": 500, "reason": "   "},
        )
        self.assertEqual(
            resp.get_json(),
            {"error": "bad_request", "message": "reason must not be empty"},
        )

    def test_set_quota_rejects_non_string_reason(self):
        resp = self._request_expecting_abort(
            "PUT",
            "/quotas/users/bob/cpu",
            400,
            description="reason must be a string",
            headers=self._headers("alice"),
            json={"quota_minutes": 500, "reason": 42},
        )
        self.assertEqual(
            resp.get_json(),
            {"error": "bad_request", "message": "reason must be a string"},
        )

    def test_set_quota_rejects_too_long_reason(self):
        resp = self._request_expecting_abort(
            "PUT",
            "/quotas/users/bob/cpu",
            400,
            description="reason must be at most 500 characters",
            headers=self._headers("alice"),
            json={"quota_minutes": 500, "reason": "x" * 501},
        )
        self.assertEqual(
            resp.get_json(),
            {
                "error": "bad_request",
                "message": "reason must be at most 500 characters",
            },
        )

    def test_set_quota_rejects_multiline_reason(self):
        resp = self._request_expecting_abort(
            "PUT",
            "/quotas/users/bob/cpu",
            400,
            description="reason must be a single line",
            headers=self._headers("alice"),
            json={"quota_minutes": 500, "reason": "line one\nline two"},
        )
        self.assertEqual(
            resp.get_json(),
            {"error": "bad_request", "message": "reason must be a single line"},
        )

    def test_user_cpu_quota_applies_default_gpu_on_create(self):
        self._update_settings(default_user_quota_gpu_minutes=4242)
        client = app.test_client()
        resp = client.put(
            "/quotas/users/marcus/cpu",
            headers=self._headers("alice"),
            json={"quota_minutes": 500},
        )
        self.assertEqual(resp.status_code, 204)
        with self.db_connection() as conn:
            row = conn.execute(
                "SELECT quota_cpu_minutes, quota_gpu_minutes FROM users WHERE username = ?",
                ("marcus",),
            ).fetchone()
        self.assertEqual(row, (500, 4242))

    def test_user_cpu_quota_preserves_gpu_on_update(self):
        with self.db_connection() as conn:
            conn.execute(
                """
                INSERT INTO users (username, quota_cpu_minutes, quota_gpu_minutes)
                VALUES (?, ?, ?)
                """,
                ("sofia", 10, 8888),
            )
            conn.commit()
        self._update_settings(default_user_quota_gpu_minutes=99999)
        client = app.test_client()
        resp = client.put(
            "/quotas/users/sofia/cpu",
            headers=self._headers("alice"),
            json={"quota_minutes": 500},
        )
        self.assertEqual(resp.status_code, 204)
        with self.db_connection() as conn:
            row = conn.execute(
                "SELECT quota_cpu_minutes, quota_gpu_minutes FROM users WHERE username = ?",
                ("sofia",),
            ).fetchone()
        self.assertEqual(row, (500, 8888))

    def test_user_gpu_quota_applies_default_cpu_on_create(self):
        self._update_settings(default_user_quota_cpu_minutes=5151)
        client = app.test_client()
        resp = client.put(
            "/quotas/users/liam/gpu",
            headers=self._headers("alice"),
            json={"quota_minutes": 100},
        )
        self.assertEqual(resp.status_code, 204)
        with self.db_connection() as conn:
            row = conn.execute(
                "SELECT quota_cpu_minutes, quota_gpu_minutes FROM users WHERE username = ?",
                ("liam",),
            ).fetchone()
        self.assertEqual(row, (5151, 100))

    def test_user_gpu_quota_preserves_cpu_on_update(self):
        with self.db_connection() as conn:
            conn.execute(
                """
                INSERT INTO users (username, quota_cpu_minutes, quota_gpu_minutes)
                VALUES (?, ?, ?)
                """,
                ("noah", 3333, 20),
            )
            conn.commit()
        self._update_settings(default_user_quota_cpu_minutes=77777)
        client = app.test_client()
        resp = client.put(
            "/quotas/users/noah/gpu",
            headers=self._headers("alice"),
            json={"quota_minutes": 100},
        )
        self.assertEqual(resp.status_code, 204)
        with self.db_connection() as conn:
            row = conn.execute(
                "SELECT quota_cpu_minutes, quota_gpu_minutes FROM users WHERE username = ?",
                ("noah",),
            ).fetchone()
        self.assertEqual(row, (3333, 100))

    def test_account_cpu_quota_applies_default_gpu_on_create(self):
        self._update_settings(default_account_quota_gpu_minutes=3333)
        client = app.test_client()
        resp = client.put(
            "/quotas/accounts/molecular_dynamics/cpu",
            headers=self._headers("alice"),
            json={"quota_minutes": 50},
        )
        self.assertEqual(resp.status_code, 204)
        with self.db_connection() as conn:
            row = conn.execute(
                "SELECT quota_cpu_minutes, quota_gpu_minutes FROM accounts WHERE account = ?",
                ("molecular_dynamics",),
            ).fetchone()
        self.assertEqual(row, (50, 3333))

    def test_account_cpu_quota_preserves_gpu_on_update(self):
        with self.db_connection() as conn:
            conn.execute(
                """
                INSERT INTO accounts (account, quota_cpu_minutes, quota_gpu_minutes)
                VALUES (?, ?, ?)
                """,
                ("oceanography", 100, 4444),
            )
            conn.commit()
        self._update_settings(default_account_quota_gpu_minutes=88888)
        client = app.test_client()
        resp = client.put(
            "/quotas/accounts/oceanography/cpu",
            headers=self._headers("alice"),
            json={"quota_minutes": -1},
        )
        self.assertEqual(resp.status_code, 204)
        with self.db_connection() as conn:
            row = conn.execute(
                "SELECT quota_cpu_minutes, quota_gpu_minutes FROM accounts WHERE account = ?",
                ("oceanography",),
            ).fetchone()
        self.assertEqual(row, (-1, 4444))

    def test_account_gpu_quota_applies_default_cpu_on_create(self):
        self._update_settings(default_account_quota_cpu_minutes=6666)
        client = app.test_client()
        resp = client.put(
            "/quotas/accounts/neuro_render/gpu",
            headers=self._headers("alice"),
            json={"quota_minutes": 80},
        )
        self.assertEqual(resp.status_code, 204)
        with self.db_connection() as conn:
            row = conn.execute(
                "SELECT quota_cpu_minutes, quota_gpu_minutes FROM accounts WHERE account = ?",
                ("neuro_render",),
            ).fetchone()
        self.assertEqual(row, (6666, 80))

    def test_account_gpu_quota_preserves_cpu_on_update(self):
        with self.db_connection() as conn:
            conn.execute(
                """
                INSERT INTO accounts (account, quota_cpu_minutes, quota_gpu_minutes)
                VALUES (?, ?, ?)
                """,
                ("weather_cluster", 2222, 50),
            )
            conn.commit()
        self._update_settings(default_account_quota_cpu_minutes=55555)
        client = app.test_client()
        resp = client.put(
            "/quotas/accounts/weather_cluster/gpu",
            headers=self._headers("alice"),
            json={"quota_minutes": 200},
        )
        self.assertEqual(resp.status_code, 204)
        with self.db_connection() as conn:
            row = conn.execute(
                "SELECT quota_cpu_minutes, quota_gpu_minutes FROM accounts WHERE account = ?",
                ("weather_cluster",),
            ).fetchone()
        self.assertEqual(row, (2222, 200))


class TestAdjustQuotaRoute(ServeRoutesTestCase):
    def _quotas(self, table: str, key: str, name: str) -> tuple[int, int]:
        with self.db_connection() as conn:
            return conn.execute(
                f"SELECT quota_cpu_minutes, quota_gpu_minutes FROM {table} "
                f"WHERE {key} = ?",
                (name,),
            ).fetchone()

    def test_admin_adjusts_user_cpu_quota(self):
        init_database()
        set_user_quota("bob", 600)
        client = app.test_client()
        with self.assertLogs("slurm_quota", level="INFO") as log_cm:
            resp = client.patch(
                "/quotas/users/bob/cpu",
                headers=self._headers("alice"),
                json={"delta_minutes": 120},
            )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json(), {"quota_minutes": 720})
        self.assertEqual(
            log_cm.output,
            [
                "INFO:slurm_quota:quota user cpu: by=alice name=bob delta=+120 "
                "total=720 reason=n/a",
            ],
        )
        self.assertEqual(self._quotas("users", "username", "bob")[0], 720)

    def test_operator_adjusts_user_gpu_quota(self):
        init_database()
        set_user_gpu_quota("bob", 100)
        with self.db_connection() as conn:
            grant_operator(conn, "carol")
            conn.commit()
        client = app.test_client()
        resp = client.patch(
            "/quotas/users/bob/gpu",
            headers=self._headers("carol"),
            json={"delta_minutes": -40},
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json(), {"quota_minutes": 60})
        self.assertEqual(self._quotas("users", "username", "bob")[1], 60)

    def test_admin_adjusts_account_quotas(self):
        init_database()
        set_account_quota("hpc", 1000)
        set_account_gpu_quota("hpc", 10)
        client = app.test_client()
        with self.assertLogs("slurm_quota", level="INFO") as log_cm:
            resp_cpu = client.patch(
                "/quotas/accounts/hpc/cpu",
                headers=self._headers("alice"),
                json={"delta_minutes": -1000, "reason": "end of grant"},
            )
            resp_gpu = client.patch(
                "/quotas/accounts/hpc/gpu",
                headers=self._headers("alice"),
                json={"delta_minutes": 5, "append_reason": False},
            )
        self.assertEqual(resp_cpu.get_json(), {"quota_minutes": 0})
        self.assertEqual(resp_gpu.get_json(), {"quota_minutes": 15})
        self.assertEqual(
            log_cm.output,
            [
                "INFO:slurm_quota:quota account cpu: by=alice name=hpc delta=-1000 "
                "total=0 reason='end of grant'",
                "INFO:slurm_quota:quota account gpu: by=alice name=hpc delta=+5 "
                "total=15 reason=n/a",
            ],
        )
        self.assertEqual(self._quotas("accounts", "account", "hpc"), (0, 15))

    def test_admin_adjusts_quota_with_at_sign(self):
        init_database()
        set_account_quota("lab@site", 10)
        client = app.test_client()
        resp = client.patch(
            "/quotas/accounts/lab@site/cpu",
            headers=self._headers("alice"),
            json={"delta_minutes": 5},
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json(), {"quota_minutes": 15})

    def test_user_cannot_adjust_quota(self):
        init_database()
        set_user_quota("bob", 600)
        self._request_expecting_abort(
            "PATCH",
            "/quotas/users/bob/cpu",
            403,
            description="Insufficient permissions",
            headers=self._headers("bob"),
            json={"delta_minutes": 60},
        )
        self.assertEqual(self._quotas("users", "username", "bob")[0], 600)

    def test_unlimited_quota_returns_400(self):
        init_database()
        set_user_quota("bob", -1)
        self._request_expecting_abort(
            "PATCH",
            "/quotas/users/bob/cpu",
            400,
            description="CPU quota of user bob is unlimited",
            headers=self._headers("alice"),
            json={"delta_minutes": 60},
        )

    def test_negative_quota_returns_400(self):
        init_database()
        set_account_quota("hpc", 30)
        self._request_expecting_abort(
            "PATCH",
            "/quotas/accounts/hpc/cpu",
            400,
            description=(
                "CPU quota of account hpc would become negative (30 -60 minutes)"
            ),
            headers=self._headers("alice"),
            json={"delta_minutes": -60},
        )
        self.assertEqual(self._quotas("accounts", "account", "hpc")[0], 30)

    def test_missing_user_returns_400(self):
        init_database()
        self._request_expecting_abort(
            "PATCH",
            "/quotas/users/missing/cpu",
            400,
            description="User not found: missing",
            headers=self._headers("alice"),
            json={"delta_minutes": 60},
        )

    def test_invalid_username_returns_400(self):
        self._request_expecting_abort(
            "PATCH",
            "/quotas/users/bad name/cpu",
            400,
            description="Invalid username",
            headers=self._headers("alice"),
            json={"delta_minutes": 60},
        )

    def test_unknown_entity_returns_404(self):
        self._request_expecting_abort(
            "PATCH",
            "/quotas/groups/bob/cpu",
            404,
            description=NotFound.description,
            headers=self._headers("alice"),
            json={"delta_minutes": 60},
        )

    def test_invalid_resource_returns_400(self):
        self._request_expecting_abort(
            "PATCH",
            "/quotas/users/bob/mem",
            400,
            description="Invalid resource",
            headers=self._headers("alice"),
            json={"delta_minutes": 60},
        )

    def test_invalid_delta_returns_400(self):
        for body in (
            {},
            {"delta_minutes": "60"},
            {"delta_minutes": 1.5},
            {"delta_minutes": True},
        ):
            with self.subTest(body=body):
                self._request_expecting_abort(
                    "PATCH",
                    "/quotas/users/bob/cpu",
                    400,
                    description="delta_minutes must be an integer",
                    headers=self._headers("alice"),
                    json=body,
                )

    def test_db_error_returns_500(self):
        init_database()
        with patch(
            "slurm_quota.serve.routes.db_adjust_quota_minutes",
            side_effect=sqlite3.Error("boom"),
        ):
            client = app.test_client()
            resp = client.patch(
                "/quotas/users/bob/cpu",
                headers=self._headers("alice"),
                json={"delta_minutes": 60},
            )
        self.assertEqual(resp.status_code, 500)
        self.assertEqual(resp.get_json(), {"error": "db_error"})
