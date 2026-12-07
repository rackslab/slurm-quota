"""Unit tests for slurm_quota.cli."""

from __future__ import annotations

import argparse
import io
import sys
from contextlib import redirect_stderr
from unittest.mock import patch

from slurm_quota.cli import add_common_arguments, main, parse_signed_int
from tests.test_support import SlurmQuotaTestCase


class TestAddCommonArguments(SlurmQuotaTestCase):
    def test_registers_logging_flag_options(self):
        parser = argparse.ArgumentParser()
        add_common_arguments(parser)
        args = parser.parse_args(
            ["--debug", "--log-flags", "rfl", "--debug-flags", "werkzeug"]
        )

        self.assertTrue(args.debug)
        self.assertFalse(args.quiet)
        self.assertEqual(args.log_flags, ["rfl"])
        self.assertEqual(args.debug_flags, ["werkzeug"])


class TestParseSignedInt(SlurmQuotaTestCase):
    def test_accepts_positive_signed_value(self):
        self.assertEqual(parse_signed_int("+30"), 30)

    def test_accepts_negative_signed_value(self):
        self.assertEqual(parse_signed_int("-120"), -120)

    def test_rejects_unsigned_value(self):
        with self.assertRaises(argparse.ArgumentTypeError):
            parse_signed_int("30")

    def test_rejects_zero_without_sign(self):
        with self.assertRaises(argparse.ArgumentTypeError):
            parse_signed_int("0")

    def test_rejects_invalid_characters(self):
        with self.assertRaises(argparse.ArgumentTypeError):
            parse_signed_int("+3m")


class TestAdjustCommand(SlurmQuotaTestCase):
    def _main(self, *args: str):
        stderr = io.StringIO()
        with (
            patch.object(sys, "argv", ["slurm-quota", *args]),
            patch("slurm_quota.cli.setup_logging"),
            patch("slurm_quota.cli.adjust_consumption_command") as m_consumption,
            patch("slurm_quota.cli.adjust_quota_command") as m_quota,
            redirect_stderr(stderr),
        ):
            try:
                main()
                code = 0
            except SystemExit as exc:
                code = exc.code
        return code, stderr.getvalue(), m_consumption, m_quota

    def test_adjust_without_subcommand_fails_with_usage(self):
        for args in (
            ("adjust",),
            ("adjust", "--user", "alice", "--account", "hpc", "--cpu", "--minutes=+30"),
        ):
            with self.subTest(args=args):
                code, stderr, m_consumption, m_quota = self._main(*args)
                self.assertEqual(code, 2)
                self.assertIn("usage: slurm-quota adjust", stderr)
                m_consumption.assert_not_called()
                m_quota.assert_not_called()

    def test_adjust_consumption(self):
        code, _, m_consumption, m_quota = self._main(
            "adjust",
            "consumption",
            "--user",
            "alice",
            "--account",
            "hpc",
            "--gpu",
            "--hours=-2",
            "--reason",
            "refund",
        )
        self.assertEqual(code, 0)
        m_consumption.assert_called_once_with(
            "alice",
            "hpc",
            False,
            True,
            None,
            -2,
            "refund",
            seconds=None,
            append_reason=True,
            comment_target="user",
        )
        m_quota.assert_not_called()

    def test_adjust_consumption_comment_account(self):
        code, _, m_consumption, _ = self._main(
            "adjust",
            "consumption",
            "--user",
            "alice",
            "--account",
            "hpc",
            "--cpu",
            "--minutes=+1",
            "--reason",
            "refund",
            "--comment-account",
        )
        self.assertEqual(code, 0)
        self.assertEqual(m_consumption.call_args.kwargs["comment_target"], "account")

    def test_adjust_consumption_requires_user_and_account(self):
        code, stderr, m_consumption, _ = self._main(
            "adjust", "consumption", "--user", "alice", "--cpu", "--minutes=+1"
        )
        self.assertEqual(code, 2)
        self.assertIn("--account", stderr)
        m_consumption.assert_not_called()

    def test_adjust_quota_of_account(self):
        code, _, m_consumption, m_quota = self._main(
            "adjust",
            "quota",
            "--account",
            "hpc",
            "--cpu",
            "--minutes=+600",
            "--no-save-comment",
        )
        self.assertEqual(code, 0)
        m_quota.assert_called_once_with(
            None,
            "hpc",
            True,
            False,
            600,
            None,
            None,
            seconds=None,
            append_reason=False,
        )
        m_consumption.assert_not_called()

    def test_adjust_quota_rejects_user_and_account(self):
        code, stderr, _, m_quota = self._main(
            "adjust",
            "quota",
            "--user",
            "alice",
            "--account",
            "hpc",
            "--cpu",
            "--minutes=+1",
        )
        self.assertEqual(code, 2)
        self.assertIn("not allowed with argument", stderr)
        m_quota.assert_not_called()

    def test_adjust_quota_requires_target(self):
        code, stderr, _, m_quota = self._main(
            "adjust", "quota", "--cpu", "--minutes=+1"
        )
        self.assertEqual(code, 2)
        self.assertIn("one of the arguments --user --account is required", stderr)
        m_quota.assert_not_called()
