"""Functional tests: `adjust consumption` and `adjust quota` subcommands."""

from __future__ import annotations

import io
import json
from unittest.mock import patch
from urllib.error import URLError

from slurm_quota.token import ClientToken
from tests.functional.functional_base import (
    FakeJsonUrlopenResponse,
    FunctionalAPICliBase,
)
from tests.testing_utils import fake_http_error


class TestAdjustConsumptionCommand(FunctionalAPICliBase):
    def _adjust_urlopen_side_effect(self, request, **_kwargs):
        url = request.full_url
        method = request.get_method()
        if method == "PATCH" and url.endswith("/consumption/alice/hpc/cpu"):
            body = json.loads(request.data.decode("utf-8"))
            self.assertIn("delta_seconds", body)
            return FakeJsonUrlopenResponse({"total_consumed_seconds": 7800})
        if method == "PATCH" and url.endswith("/consumption/alice/hpc/gpu"):
            body = json.loads(request.data.decode("utf-8"))
            self.assertIn("delta_seconds", body)
            return FakeJsonUrlopenResponse({"total_consumed_seconds": 12630})
        raise AssertionError(f"unexpected request: {method} {url}")

    def test_adjust_pair_cpu_minutes(self):
        with (
            patch(
                "slurm_quota.client.urlopen",
                side_effect=self._adjust_urlopen_side_effect,
            ) as m_urlopen,
            self.capture_stdout() as out,
        ):
            self.run_cli_main(
                [
                    "slurm-quota",
                    "adjust",
                    "consumption",
                    "--user",
                    "alice",
                    "--account",
                    "hpc",
                    "--cpu",
                    "--minutes",
                    "+30",
                ]
            )
        self.assertEqual(
            out.getvalue(),
            (
                "Successfully adjusted CPU consumed time for user alice on "
                "account hpc: "
                "+30 minutes (new total: 130 minutes)\n"
            ),
        )
        req = m_urlopen.call_args[0][0]
        self.assertEqual(req.get_method(), "PATCH")
        self.assertTrue(req.full_url.endswith("/consumption/alice/hpc/cpu"))
        self.assertEqual(req.get_header("Authorization"), "Bearer saved-jwt")
        body = json.loads(req.data.decode("utf-8"))
        self.assertEqual(body, {"delta_seconds": 1800})

    def test_adjust_pair_gpu_hours(self):
        with (
            patch(
                "slurm_quota.client.urlopen",
                side_effect=self._adjust_urlopen_side_effect,
            ) as m_urlopen,
            self.capture_stdout() as out,
        ):
            self.run_cli_main(
                [
                    "slurm-quota",
                    "adjust",
                    "consumption",
                    "--user",
                    "alice",
                    "--account",
                    "hpc",
                    "--gpu",
                    "--hours",
                    "+2",
                ]
            )
        self.assertEqual(
            out.getvalue(),
            (
                "Successfully adjusted GPU consumed time for user alice on "
                "account hpc: "
                "+2 hours (new total: 210 minutes)\n"
            ),
        )
        req = m_urlopen.call_args[0][0]
        self.assertTrue(req.full_url.endswith("/consumption/alice/hpc/gpu"))
        body = json.loads(req.data.decode("utf-8"))
        self.assertEqual(body, {"delta_seconds": 7200})

    def test_adjust_pair_cpu_seconds(self):
        with (
            patch(
                "slurm_quota.client.urlopen",
                side_effect=self._adjust_urlopen_side_effect,
            ) as m_urlopen,
            self.capture_stdout() as out,
        ):
            self.run_cli_main(
                [
                    "slurm-quota",
                    "adjust",
                    "consumption",
                    "--user",
                    "alice",
                    "--account",
                    "hpc",
                    "--cpu",
                    "--seconds",
                    "-45",
                ]
            )
        self.assertEqual(
            out.getvalue(),
            (
                "Successfully adjusted CPU consumed time for user alice on "
                "account hpc: "
                "-45 seconds (new total: 7800 seconds)\n"
            ),
        )
        body = json.loads(m_urlopen.call_args[0][0].data.decode("utf-8"))
        self.assertEqual(body, {"delta_seconds": -45})

    def test_adjust_requires_token(self):
        ClientToken.path().unlink()
        with self.assertLogs("slurm_quota", level="ERROR") as log_cm:
            self.run_cli_main_exit(
                [
                    "slurm-quota",
                    "adjust",
                    "consumption",
                    "--user",
                    "alice",
                    "--account",
                    "hpc",
                    "--cpu",
                    "--minutes",
                    "+10",
                ],
                1,
            )
        self.assertIn("No API token available", log_cm.output[0])

    def test_adjust_reports_access_denied_on_forbidden(self):
        def _forbidden(request, **_kwargs):
            raise fake_http_error(403, url=request.full_url)

        with (
            patch("slurm_quota.client.urlopen", side_effect=_forbidden),
            self.assertLogs("slurm_quota", level="ERROR") as log_cm,
        ):
            self.run_cli_main_exit(
                [
                    "slurm-quota",
                    "adjust",
                    "consumption",
                    "--user",
                    "alice",
                    "--account",
                    "hpc",
                    "--cpu",
                    "--minutes",
                    "+10",
                ],
                1,
            )
        self.assertEqual(
            log_cm.output,
            [
                "ERROR:slurm_quota:Access denied: operator or admin role required "
                "to adjust consumption",
            ],
        )

    def test_adjust_reports_unreachable_service(self):
        with (
            patch("slurm_quota.client.urlopen", side_effect=URLError("boom")),
            self.assertLogs("slurm_quota", level="ERROR") as log_cm,
        ):
            self.run_cli_main_exit(
                [
                    "slurm-quota",
                    "adjust",
                    "consumption",
                    "--user",
                    "alice",
                    "--account",
                    "hpc",
                    "--cpu",
                    "--minutes",
                    "+10",
                ],
                1,
            )
        self.assertIn("Unable to reach slurm-quota REST API at", log_cm.output[0])

    def test_adjust_rejects_unsigned_delta(self):
        self.run_cli_main_exit(
            [
                "slurm-quota",
                "adjust",
                "consumption",
                "--user",
                "alice",
                "--account",
                "hpc",
                "--cpu",
                "--minutes",
                "30",
            ],
            2,
        )

    def test_adjust_requires_user_and_account(self):
        for argv in (
            [
                "slurm-quota",
                "adjust",
                "consumption",
                "--user",
                "alice",
                "--cpu",
                "--minutes",
                "+1",
            ],
            [
                "slurm-quota",
                "adjust",
                "consumption",
                "--account",
                "hpc",
                "--cpu",
                "--minutes",
                "+1",
            ],
        ):
            with self.subTest(argv=argv):
                self.run_cli_main_exit(argv, 2)

    def test_adjust_reports_api_error_on_missing_target(self):
        def _bad_request(request, **_kwargs):
            raise fake_http_error(400, url=request.full_url)

        with (
            patch("slurm_quota.client.urlopen", side_effect=_bad_request),
            self.assertLogs("slurm_quota", level="ERROR") as log_cm,
        ):
            self.run_cli_main_exit(
                [
                    "slurm-quota",
                    "adjust",
                    "consumption",
                    "--user",
                    "alice",
                    "--account",
                    "missing",
                    "--cpu",
                    "--minutes",
                    "+5",
                ],
                1,
            )
        self.assertEqual(
            log_cm.output,
            ["ERROR:slurm_quota:API request failed: HTTP 400"],
        )


class TestAdjustWithoutSubcommand(FunctionalAPICliBase):
    def test_adjust_without_subcommand_fails_with_usage(self):
        for argv in (
            ["slurm-quota", "adjust"],
            [
                "slurm-quota",
                "adjust",
                "--user",
                "alice",
                "--account",
                "hpc",
                "--cpu",
                "--minutes",
                "+30",
            ],
        ):
            with (
                self.subTest(argv=argv),
                patch("slurm_quota.client.urlopen") as m_urlopen,
                patch("sys.stderr", new_callable=io.StringIO) as err,
            ):
                self.run_cli_main_exit(argv, 2)
                self.assertIn("usage: slurm-quota adjust", err.getvalue())
                m_urlopen.assert_not_called()


class TestAdjustQuotaCommand(FunctionalAPICliBase):
    def _quota_urlopen_side_effect(self, request, **_kwargs):
        url = request.full_url
        method = request.get_method()
        if method == "PATCH" and url.endswith("/quotas/users/alice/cpu"):
            return FakeJsonUrlopenResponse({"quota_minutes": 1200})
        if method == "PATCH" and url.endswith("/quotas/accounts/hpc/gpu"):
            return FakeJsonUrlopenResponse({"quota_minutes": 300})
        raise AssertionError(f"unexpected request: {method} {url}")

    def test_adjust_user_cpu_quota_hours(self):
        with (
            patch(
                "slurm_quota.client.urlopen",
                side_effect=self._quota_urlopen_side_effect,
            ) as m_urlopen,
            self.capture_stdout() as out,
        ):
            self.run_cli_main(
                [
                    "slurm-quota",
                    "adjust",
                    "quota",
                    "--user",
                    "alice",
                    "--cpu",
                    "--hours",
                    "+10",
                ]
            )
        self.assertEqual(
            out.getvalue(),
            "Successfully adjusted CPU quota for user alice: +10 hours "
            "(new quota: 20.00 hours)\n",
        )
        req = m_urlopen.call_args[0][0]
        self.assertEqual(req.get_method(), "PATCH")
        self.assertEqual(req.get_header("Authorization"), "Bearer saved-jwt")
        self.assertEqual(json.loads(req.data.decode("utf-8")), {"delta_minutes": 600})

    def test_adjust_account_gpu_quota_minutes_with_reason(self):
        with (
            patch(
                "slurm_quota.client.urlopen",
                side_effect=self._quota_urlopen_side_effect,
            ) as m_urlopen,
            self.capture_stdout() as out,
        ):
            self.run_cli_main(
                [
                    "slurm-quota",
                    "adjust",
                    "quota",
                    "--account",
                    "hpc",
                    "--gpu",
                    "--minutes",
                    "-60",
                    "--reason",
                    "end of grant",
                    "--no-save-comment",
                ]
            )
        self.assertEqual(
            out.getvalue(),
            "Successfully adjusted GPU quota for account hpc: -60 minutes "
            "(new quota: 300 minutes)\n",
        )
        self.assertEqual(
            json.loads(m_urlopen.call_args[0][0].data.decode("utf-8")),
            {"delta_minutes": -60, "reason": "end of grant", "append_reason": False},
        )

    def test_adjust_quota_reports_api_error(self):
        def _bad_request(request, **_kwargs):
            raise fake_http_error(400, url=request.full_url)

        with (
            patch("slurm_quota.client.urlopen", side_effect=_bad_request),
            self.assertLogs("slurm_quota", level="ERROR") as log_cm,
        ):
            self.run_cli_main_exit(
                [
                    "slurm-quota",
                    "adjust",
                    "quota",
                    "--user",
                    "alice",
                    "--cpu",
                    "--minutes",
                    "+10",
                ],
                1,
            )
        self.assertIn("API request failed: HTTP 400", log_cm.output[0])

    def test_adjust_quota_rejects_invalid_arguments(self):
        for argv in (
            ["slurm-quota", "adjust", "quota", "--cpu", "--minutes", "+1"],
            [
                "slurm-quota",
                "adjust",
                "quota",
                "--user",
                "alice",
                "--account",
                "hpc",
                "--cpu",
                "--minutes",
                "+1",
            ],
            ["slurm-quota", "adjust", "quota", "--user", "alice", "--minutes", "+1"],
            [
                "slurm-quota",
                "adjust",
                "quota",
                "--user",
                "alice",
                "--cpu",
                "--minutes",
                "1",
            ],
        ):
            with self.subTest(argv=argv), patch("sys.stderr", new_callable=io.StringIO):
                self.run_cli_main_exit(argv, 2)

    def test_adjust_quota_rejects_partial_minutes(self):
        with (
            patch("slurm_quota.client.urlopen") as m_urlopen,
            self.assertLogs("slurm_quota", level="ERROR") as log_cm,
        ):
            self.run_cli_main_exit(
                [
                    "slurm-quota",
                    "adjust",
                    "quota",
                    "--user",
                    "alice",
                    "--cpu",
                    "--seconds",
                    "+90",
                ],
                1,
            )
        self.assertEqual(
            log_cm.output,
            ["ERROR:slurm_quota:Quota delta must be a whole number of minutes."],
        )
        m_urlopen.assert_not_called()
