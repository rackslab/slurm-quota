"""Unit tests for slurm_quota.client."""

from __future__ import annotations

import errno
import json
import socket
import ssl
import tempfile
from pathlib import Path
from unittest.mock import patch
from urllib.error import URLError

from slurm_quota.client import APIClient, ServiceHTTPError, ServiceUnreachableError
from slurm_quota.token import ClientToken
from tests.test_support import SlurmQuotaTestCase
from tests.testing_utils import fake_http_error
from tests.unit.serve.support import write_test_tls_certs


class _FakeUrlopenResponse:
    def __init__(self, payload=None, status=200):
        self.status = status
        self._payload = payload if payload is not None else {}

    def read(self):
        return json.dumps(self._payload).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _sample_payload():
    return {
        "users": [
            {
                "username": "alice",
                "job_count": 2,
                "last_updated": "2024-06-01T10:00:00",
                "total_consumed_cpu_seconds": 7200,
                "total_preallocated_cpu_seconds": 3600,
                "quota_cpu_minutes": 600,
                "total_consumed_gpu_seconds": 0,
                "total_preallocated_gpu_seconds": 0,
                "quota_gpu_minutes": -1,
            }
        ],
        "accounts": [
            {
                "account": "acct1",
                "job_count": 0,
                "last_updated": None,
                "total_consumed_cpu_seconds": 60,
                "total_preallocated_cpu_seconds": 0,
                "quota_cpu_minutes": -1,
                "total_consumed_gpu_seconds": 0,
                "total_preallocated_gpu_seconds": 0,
                "quota_gpu_minutes": -1,
            }
        ],
    }


class TestAPIClientStats(SlurmQuotaTestCase):
    def test_returns_users_and_accounts(self):
        payload = _sample_payload()
        with patch(
            "slurm_quota.client.urlopen", return_value=_FakeUrlopenResponse(payload)
        ):
            users, accounts, breakdown, comments_visible = APIClient(token="jwt").stats(
                "alice", None, False
            )
        self.assertEqual(breakdown, [])
        self.assertTrue(comments_visible)
        self.assertEqual(len(users), 1)
        self.assertEqual(users[0]["username"], "alice")
        self.assertEqual(len(accounts), 1)
        self.assertEqual(accounts[0]["account"], "acct1")

    def test_empty_payload_lists_when_keys_missing(self):
        with patch("slurm_quota.client.urlopen", return_value=_FakeUrlopenResponse({})):
            users, accounts, breakdown, _ = APIClient(token="jwt").stats(
                None, None, True
            )
        self.assertEqual(users, [])
        self.assertEqual(accounts, [])
        self.assertEqual(breakdown, [])

    def test_returns_comments_visibility(self):
        payload = _sample_payload()
        payload["comments_visible"] = False
        with patch(
            "slurm_quota.client.urlopen", return_value=_FakeUrlopenResponse(payload)
        ):
            stats = APIClient(token="jwt").stats("alice", None, False)
        self.assertFalse(stats.comments_visible)

    def test_returns_breakdown_when_requested(self):
        payload = _sample_payload()
        payload["breakdown"] = [
            {
                "username": "alice",
                "account": "acct1",
                "consumed_cpu_seconds": 60,
                "consumed_gpu_seconds": 0,
                "last_updated": None,
            }
        ]
        with patch(
            "slurm_quota.client.urlopen", return_value=_FakeUrlopenResponse(payload)
        ) as m_urlopen:
            _, _, breakdown, _ = APIClient(token="jwt").stats(
                "alice", None, False, include_breakdown=True
            )
        self.assertIn("breakdown=true", m_urlopen.call_args[0][0].full_url)
        self.assertEqual(breakdown, payload["breakdown"])

    def test_no_breakdown_query_by_default(self):
        with patch(
            "slurm_quota.client.urlopen",
            return_value=_FakeUrlopenResponse(_sample_payload()),
        ) as m_urlopen:
            APIClient(token="jwt").stats("alice", None, False)
        self.assertNotIn("breakdown", m_urlopen.call_args[0][0].full_url)

    def test_adds_username_query_when_filtered(self):
        with patch(
            "slurm_quota.client.urlopen",
            return_value=_FakeUrlopenResponse(_sample_payload()),
        ) as m_urlopen:
            APIClient(token="jwt").stats("alice", None, False)
        req = m_urlopen.call_args[0][0]
        self.assertIn("username=alice", req.full_url)

    def test_no_username_query_when_show_all(self):
        with patch(
            "slurm_quota.client.urlopen",
            return_value=_FakeUrlopenResponse(_sample_payload()),
        ) as m_urlopen:
            APIClient(token="jwt").stats("alice", None, True)
        req = m_urlopen.call_args[0][0]
        self.assertNotIn("username=", req.full_url)

    def test_adds_account_query_when_filtered(self):
        with patch(
            "slurm_quota.client.urlopen",
            return_value=_FakeUrlopenResponse(_sample_payload()),
        ) as m_urlopen:
            APIClient(token="jwt").stats(None, "projX", False)
        req = m_urlopen.call_args[0][0]
        self.assertIn("account=projX", req.full_url)

    def test_respects_base_url(self):
        with patch(
            "slurm_quota.client.urlopen",
            return_value=_FakeUrlopenResponse(_sample_payload()),
        ) as m_urlopen:
            APIClient(token="jwt", base_url="http://custom.example:9999/api/").stats(
                None, None, True
            )
        req = m_urlopen.call_args[0][0]
        self.assertTrue(
            req.full_url.startswith("http://custom.example:9999/api/"),
            req.full_url,
        )
        self.assertIn("/stats", req.full_url)

    def test_raises_stats_http_error_on_bad_status(self):
        with (
            patch(
                "slurm_quota.client.urlopen",
                side_effect=fake_http_error(500),
            ),
            self.assertRaises(ServiceHTTPError) as cm,
        ):
            APIClient(token="jwt").stats(None, None, True)
        self.assertEqual(cm.exception.status, 500)

    def test_urlerror_is_wrapped(self):
        with (
            patch("slurm_quota.client.urlopen", side_effect=URLError("boom")),
            self.assertRaises(ServiceUnreachableError) as cm,
        ):
            APIClient(token="jwt", base_url="http://api:9911/").stats(None, None, True)
        self.assertEqual(
            str(cm.exception),
            "Unable to reach slurm-quota REST API at http://api:9911/: boom",
        )

    def test_adds_authorization_header_when_token_set(self):
        with patch(
            "slurm_quota.client.urlopen",
            return_value=_FakeUrlopenResponse(_sample_payload()),
        ) as m_urlopen:
            APIClient(token="session-jwt").stats(None, None, True)
        req = m_urlopen.call_args[0][0]
        self.assertEqual(req.get_header("Authorization"), "Bearer session-jwt")

    def test_stats_raises_value_error_when_token_missing(self):
        with self.assertRaises(ValueError):
            APIClient(token=None).stats(None, None, True)


class TestAPIClientHTTPError(SlurmQuotaTestCase):
    def test_http_error_parses_expired_token_message(self):
        with (
            patch(
                "slurm_quota.client.urlopen",
                side_effect=fake_http_error(
                    401,
                    {
                        "error": "unauthorized",
                        "message": "Token is expired",
                    },
                ),
            ),
            self.assertRaises(ServiceHTTPError) as cm,
        ):
            APIClient(token="jwt").stats(None, None, True)
        exc = cm.exception
        self.assertEqual(exc.status, 401)
        self.assertEqual(exc.message, "Token is expired")
        self.assertEqual(exc.error, "unauthorized")

    def test_http_error_without_json_body(self):
        with (
            patch(
                "slurm_quota.client.urlopen",
                side_effect=fake_http_error(401, body=b""),
            ),
            self.assertRaises(ServiceHTTPError) as cm,
        ):
            APIClient(token="jwt").stats(None, None, True)
        exc = cm.exception
        self.assertEqual(exc.status, 401)
        self.assertIsNone(exc.message)
        self.assertIsNone(exc.error)

    def test_http_error_with_invalid_json_body(self):
        with (
            patch(
                "slurm_quota.client.urlopen",
                side_effect=fake_http_error(401, body=b"not-json"),
            ),
            self.assertRaises(ServiceHTTPError) as cm,
        ):
            APIClient(token="jwt").stats(None, None, True)
        self.assertEqual(cm.exception.status, 401)
        self.assertIsNone(cm.exception.message)


class TestAPIClientLogin(SlurmQuotaTestCase):
    def test_returns_payload_from_login_response(self):
        with patch(
            "slurm_quota.client.urlopen",
            return_value=_FakeUrlopenResponse(
                {"token": "jwt-token", "username": "alice", "role": "admin"}
            ),
        ) as m_urlopen:
            client = APIClient()
            payload = client.login("alice", "secret")
        self.assertEqual(payload["token"], "jwt-token")
        self.assertEqual(payload["role"], "admin")
        self.assertEqual(client.token, "jwt-token")
        req = m_urlopen.call_args[0][0]
        self.assertTrue(req.full_url.endswith("/login"))
        self.assertEqual(req.get_method(), "POST")
        self.assertEqual(req.get_header("Content-type"), "application/json")
        body = json.loads(req.data.decode("utf-8"))
        self.assertEqual(body, {"username": "alice", "password": "secret"})

    def test_respects_base_url(self):
        with patch(
            "slurm_quota.client.urlopen",
            return_value=_FakeUrlopenResponse({"token": "jwt-token"}),
        ) as m_urlopen:
            APIClient(base_url="http://custom.example:9999/api/").login(
                "alice", "secret"
            )
        req = m_urlopen.call_args[0][0]
        self.assertEqual(
            req.full_url,
            "http://custom.example:9999/api/login",
        )

    def test_raises_service_http_error_on_bad_status(self):
        with (
            patch(
                "slurm_quota.client.urlopen",
                side_effect=fake_http_error(401),
            ),
            self.assertRaises(ServiceHTTPError) as cm,
        ):
            APIClient().login("alice", "wrong")
        self.assertEqual(cm.exception.status, 401)

    def test_raises_value_error_when_token_missing(self):
        with (
            patch(
                "slurm_quota.client.urlopen",
                return_value=_FakeUrlopenResponse({}),
            ),
            self.assertRaises(ValueError),
        ):
            APIClient().login("alice", "secret")

    def test_urlerror_is_wrapped(self):
        with (
            patch("slurm_quota.client.urlopen", side_effect=URLError("boom")),
            self.assertRaises(ServiceUnreachableError) as cm,
        ):
            APIClient(base_url="http://api:9911/").login("alice", "secret")
        self.assertEqual(
            str(cm.exception),
            "Unable to reach slurm-quota REST API at http://api:9911/: boom",
        )

    def test_stats_uses_token_from_login(self):
        users_payload = _sample_payload()

        def urlopen_side_effect(request, **kwargs):
            if request.full_url.endswith("/login"):
                return _FakeUrlopenResponse({"token": "jwt-token"})
            return _FakeUrlopenResponse(users_payload)

        with patch(
            "slurm_quota.client.urlopen", side_effect=urlopen_side_effect
        ) as m_urlopen:
            client = APIClient()
            client.login("alice", "secret")
            client.stats(None, None, True)
        stats_req = m_urlopen.call_args[0][0]
        self.assertEqual(stats_req.get_header("Authorization"), "Bearer jwt-token")

    def test_cli_pattern_loads_token_from_file(self):
        config_home = self._tmp.name + "/xdg-config"
        self.env({"XDG_CONFIG_HOME": config_home})
        ClientToken("file-jwt", "").save()
        with patch(
            "slurm_quota.client.urlopen",
            return_value=_FakeUrlopenResponse(_sample_payload()),
        ) as m_urlopen:
            APIClient(token=ClientToken.load_value()).stats(None, None, True)
        req = m_urlopen.call_args[0][0]
        self.assertEqual(req.get_header("Authorization"), "Bearer file-jwt")


class TestAPIClientRoles(SlurmQuotaTestCase):
    def test_me_returns_payload(self):
        with patch(
            "slurm_quota.client.urlopen",
            return_value=_FakeUrlopenResponse({"username": "alice", "role": "admin"}),
        ):
            payload = APIClient(token="jwt").me()
        self.assertEqual(payload["role"], "admin")

    def test_me_raises_service_http_error_on_bad_status(self):
        with (
            patch(
                "slurm_quota.client.urlopen",
                side_effect=fake_http_error(403),
            ),
            self.assertRaises(ServiceHTTPError) as cm,
        ):
            APIClient(token="jwt").me()
        self.assertEqual(cm.exception.status, 403)

    def test_me_raises_value_error_when_token_missing(self):
        with self.assertRaises(ValueError):
            APIClient(token=None).me()

    def test_users_roles_returns_users(self):
        with patch(
            "slurm_quota.client.urlopen",
            return_value=_FakeUrlopenResponse(
                {"users": [{"username": "bob", "role": "user"}]}
            ),
        ):
            users = APIClient(token="jwt").users_roles()
        self.assertEqual(users[0]["username"], "bob")

    def test_users_roles_raises_service_http_error_on_bad_status(self):
        with (
            patch(
                "slurm_quota.client.urlopen",
                side_effect=fake_http_error(403),
            ),
            self.assertRaises(ServiceHTTPError) as cm,
        ):
            APIClient(token="jwt").users_roles()
        self.assertEqual(cm.exception.status, 403)

    def test_users_roles_raises_value_error_when_token_missing(self):
        with self.assertRaises(ValueError):
            APIClient(token=None).users_roles()

    def test_grant_role_sends_put(self):
        with patch(
            "slurm_quota.client.urlopen",
            return_value=_FakeUrlopenResponse({}, status=204),
        ) as m_urlopen:
            APIClient(token="jwt").grant_role("operator", "bob")
        req = m_urlopen.call_args[0][0]
        self.assertEqual(req.method, "PUT")
        self.assertIn("/roles/operators/bob", req.full_url)

        with patch(
            "slurm_quota.client.urlopen",
            return_value=_FakeUrlopenResponse({}, status=204),
        ) as m_urlopen:
            APIClient(token="jwt").grant_role("manager", "bob")
        req = m_urlopen.call_args[0][0]
        self.assertIn("/roles/managers/bob", req.full_url)

    def test_grant_role_raises_service_http_error_on_bad_status(self):
        with (
            patch(
                "slurm_quota.client.urlopen",
                side_effect=fake_http_error(403),
            ),
            self.assertRaises(ServiceHTTPError) as cm,
        ):
            APIClient(token="jwt").grant_role("manager", "bob")
        self.assertEqual(cm.exception.status, 403)

    def test_grant_role_raises_value_error_when_token_missing(self):
        with self.assertRaises(ValueError):
            APIClient(token=None).grant_role("manager", "bob")

    def test_revoke_role_sends_delete(self):
        with patch(
            "slurm_quota.client.urlopen",
            return_value=_FakeUrlopenResponse({}, status=204),
        ) as m_urlopen:
            APIClient(token="jwt").revoke_role("manager", "bob")
        req = m_urlopen.call_args[0][0]
        self.assertEqual(req.method, "DELETE")
        self.assertIn("/roles/managers/bob", req.full_url)

    def test_revoke_role_raises_service_http_error_on_bad_status(self):
        with (
            patch(
                "slurm_quota.client.urlopen",
                side_effect=fake_http_error(403),
            ),
            self.assertRaises(ServiceHTTPError) as cm,
        ):
            APIClient(token="jwt").revoke_role("manager", "bob")
        self.assertEqual(cm.exception.status, 403)

    def test_revoke_role_raises_value_error_when_token_missing(self):
        with self.assertRaises(ValueError):
            APIClient(token=None).revoke_role("manager", "bob")

    def test_list_manager_accounts_sends_get_and_returns_accounts(self):
        with patch(
            "slurm_quota.client.urlopen",
            return_value=_FakeUrlopenResponse({"accounts": ["dev", "hpc"]}),
        ) as m_urlopen:
            accounts = APIClient(token="jwt").list_manager_accounts("bob")
        self.assertEqual(accounts, ["dev", "hpc"])
        req = m_urlopen.call_args[0][0]
        self.assertEqual(req.method, "GET")
        self.assertIn("/roles/managers/bob/accounts", req.full_url)

    def test_list_manager_accounts_returns_empty_list_when_accounts_not_list(self):
        with patch(
            "slurm_quota.client.urlopen",
            return_value=_FakeUrlopenResponse({"accounts": "hpc"}),
        ):
            accounts = APIClient(token="jwt").list_manager_accounts("bob")
        self.assertEqual(accounts, [])

    def test_list_manager_accounts_raises_service_http_error_on_bad_status(self):
        with (
            patch(
                "slurm_quota.client.urlopen",
                side_effect=fake_http_error(403),
            ),
            self.assertRaises(ServiceHTTPError) as cm,
        ):
            APIClient(token="jwt").list_manager_accounts("bob")
        self.assertEqual(cm.exception.status, 403)

    def test_list_manager_accounts_raises_value_error_when_token_missing(self):
        with self.assertRaises(ValueError):
            APIClient(token=None).list_manager_accounts("bob")

    def test_add_manager_account_sends_put(self):
        with patch(
            "slurm_quota.client.urlopen",
            return_value=_FakeUrlopenResponse({}, status=204),
        ) as m_urlopen:
            APIClient(token="jwt").add_manager_account("bob", "hpc")
        req = m_urlopen.call_args[0][0]
        self.assertEqual(req.method, "PUT")
        self.assertIn("/roles/managers/bob/accounts/hpc", req.full_url)

    def test_add_manager_account_raises_service_http_error_on_bad_status(self):
        with (
            patch(
                "slurm_quota.client.urlopen",
                side_effect=fake_http_error(403),
            ),
            self.assertRaises(ServiceHTTPError) as cm,
        ):
            APIClient(token="jwt").add_manager_account("bob", "hpc")
        self.assertEqual(cm.exception.status, 403)

    def test_add_manager_account_raises_value_error_when_token_missing(self):
        with self.assertRaises(ValueError):
            APIClient(token=None).add_manager_account("bob", "hpc")

    def test_remove_manager_account_sends_delete(self):
        with patch(
            "slurm_quota.client.urlopen",
            return_value=_FakeUrlopenResponse({}, status=204),
        ) as m_urlopen:
            APIClient(token="jwt").remove_manager_account("bob", "hpc")
        req = m_urlopen.call_args[0][0]
        self.assertEqual(req.method, "DELETE")
        self.assertIn("/roles/managers/bob/accounts/hpc", req.full_url)

    def test_remove_manager_account_raises_service_http_error_on_bad_status(self):
        with (
            patch(
                "slurm_quota.client.urlopen",
                side_effect=fake_http_error(403),
            ),
            self.assertRaises(ServiceHTTPError) as cm,
        ):
            APIClient(token="jwt").remove_manager_account("bob", "hpc")
        self.assertEqual(cm.exception.status, 403)

    def test_remove_manager_account_raises_value_error_when_token_missing(self):
        with self.assertRaises(ValueError):
            APIClient(token=None).remove_manager_account("bob", "hpc")


class TestAPIClientQuotas(SlurmQuotaTestCase):
    def test_set_user_cpu_quota_sends_put(self):
        with patch(
            "slurm_quota.client.urlopen",
            return_value=_FakeUrlopenResponse({}, status=204),
        ) as m_urlopen:
            APIClient(token="jwt").set_user_cpu_quota("bob", 500)
        req = m_urlopen.call_args[0][0]
        self.assertEqual(req.method, "PUT")
        self.assertIn("/quotas/users/bob/cpu", req.full_url)
        body = json.loads(req.data.decode("utf-8"))
        self.assertEqual(body, {"quota_minutes": 500})

    def test_set_user_cpu_quota_sends_reason_when_provided(self):
        with patch(
            "slurm_quota.client.urlopen",
            return_value=_FakeUrlopenResponse({}, status=204),
        ) as m_urlopen:
            APIClient(token="jwt").set_user_cpu_quota(
                "bob", 500, reason="project extension"
            )
        req = m_urlopen.call_args[0][0]
        body = json.loads(req.data.decode("utf-8"))
        self.assertEqual(body, {"quota_minutes": 500, "reason": "project extension"})

    def test_set_user_cpu_quota_disables_append_reason(self):
        with patch(
            "slurm_quota.client.urlopen",
            return_value=_FakeUrlopenResponse({}, status=204),
        ) as m_urlopen:
            APIClient(token="jwt").set_user_cpu_quota(
                "bob", 500, reason="project extension", append_reason=False
            )
        req = m_urlopen.call_args[0][0]
        body = json.loads(req.data.decode("utf-8"))
        self.assertEqual(
            body,
            {
                "quota_minutes": 500,
                "reason": "project extension",
                "append_reason": False,
            },
        )

    def test_set_comments_send_put(self):
        for method, path, name in (
            ("set_user_comment", "/comments/users/bob%40lab", "bob@lab"),
            ("set_account_comment", "/comments/accounts/hpc", "hpc"),
        ):
            for comment in ("Project X", None):
                with (
                    self.subTest(method=method, comment=comment),
                    patch(
                        "slurm_quota.client.urlopen",
                        return_value=_FakeUrlopenResponse({}, status=204),
                    ) as m_urlopen,
                ):
                    getattr(APIClient(token="jwt"), method)(name, comment)
                req = m_urlopen.call_args[0][0]
                self.assertEqual(req.method, "PUT")
                self.assertTrue(req.full_url.endswith(path), req.full_url)
                body = json.loads(req.data.decode("utf-8"))
                self.assertEqual(body, {"comment": comment})

    def test_set_account_gpu_quota_sends_put(self):
        with patch(
            "slurm_quota.client.urlopen",
            return_value=_FakeUrlopenResponse({}, status=204),
        ) as m_urlopen:
            APIClient(token="jwt").set_account_gpu_quota("hpc", -1)
        req = m_urlopen.call_args[0][0]
        self.assertIn("/quotas/accounts/hpc/gpu", req.full_url)
        body = json.loads(req.data.decode("utf-8"))
        self.assertEqual(body, {"quota_minutes": -1})

    def test_set_account_cpu_quota_quotes_at_sign_in_path(self):
        with patch(
            "slurm_quota.client.urlopen",
            return_value=_FakeUrlopenResponse({}, status=204),
        ) as m_urlopen:
            APIClient(token="jwt").set_account_cpu_quota("lab@site", 100)
        req = m_urlopen.call_args[0][0]
        self.assertIn("/quotas/accounts/lab%40site/cpu", req.full_url)

    def test_set_user_gpu_quota_raises_service_http_error_on_bad_status(self):
        with (
            patch(
                "slurm_quota.client.urlopen",
                side_effect=fake_http_error(403),
            ),
            self.assertRaises(ServiceHTTPError) as cm,
        ):
            APIClient(token="jwt").set_user_gpu_quota("bob", 100)
        self.assertEqual(cm.exception.status, 403)

    def test_set_account_cpu_quota_raises_value_error_when_token_missing(self):
        with self.assertRaises(ValueError):
            APIClient(token=None).set_account_cpu_quota("hpc", 50)


class TestAPIClientDefaultQuotas(SlurmQuotaTestCase):
    def test_get_default_quotas_sends_get(self):
        payload = {
            "user_cpu_minutes": 100,
            "user_gpu_minutes": 200,
            "account_cpu_minutes": 300,
            "account_gpu_minutes": 400,
        }
        with patch(
            "slurm_quota.client.urlopen",
            return_value=_FakeUrlopenResponse(payload),
        ) as m_urlopen:
            result = APIClient(token="jwt").get_default_quotas()
        req = m_urlopen.call_args[0][0]
        self.assertEqual(req.method, "GET")
        self.assertIn("/quotas/defaults", req.full_url)
        self.assertEqual(result, payload)

    def test_set_default_quotas_sends_partial_put(self):
        with patch(
            "slurm_quota.client.urlopen",
            return_value=_FakeUrlopenResponse({}, status=204),
        ) as m_urlopen:
            APIClient(token="jwt").set_default_quotas(user_cpu=999)
        req = m_urlopen.call_args[0][0]
        self.assertEqual(req.method, "PUT")
        self.assertIn("/quotas/defaults", req.full_url)
        body = json.loads(req.data.decode("utf-8"))
        self.assertEqual(body, {"user_cpu_minutes": 999})

    def test_set_default_quotas_raises_service_http_error_on_bad_status(self):
        with (
            patch(
                "slurm_quota.client.urlopen",
                side_effect=fake_http_error(403),
            ),
            self.assertRaises(ServiceHTTPError) as cm,
        ):
            APIClient(token="jwt").set_default_quotas(account_cpu=50)
        self.assertEqual(cm.exception.status, 403)

    def test_get_default_quotas_raises_value_error_when_token_missing(self):
        with self.assertRaises(ValueError):
            APIClient(token=None).get_default_quotas()


class TestAPIClientGpuFactors(SlurmQuotaTestCase):
    def test_get_gpu_factors_sends_get(self):
        payload = {"default_factor": 1.0, "factors": {"h100": 0.5}}
        with patch(
            "slurm_quota.client.urlopen",
            return_value=_FakeUrlopenResponse(payload),
        ) as m_urlopen:
            result = APIClient(token="jwt").get_gpu_factors()
        req = m_urlopen.call_args[0][0]
        self.assertEqual(req.method, "GET")
        self.assertIn("/factors/gpu", req.full_url)
        self.assertEqual(result, {"default_factor": 1.0, "factors": {"h100": 0.5}})

    def test_get_gpu_factors_raises_value_error_when_default_factor_missing(self):
        with (
            patch(
                "slurm_quota.client.urlopen",
                return_value=_FakeUrlopenResponse({"factors": {}}),
            ),
            self.assertRaises(ValueError) as cm,
        ):
            APIClient(token="jwt").get_gpu_factors()
        self.assertEqual(
            str(cm.exception), "gpu factors response missing default_factor"
        )

    def test_get_gpu_factors_raises_value_error_when_factors_missing(self):
        with (
            patch(
                "slurm_quota.client.urlopen",
                return_value=_FakeUrlopenResponse({"default_factor": 1.0}),
            ),
            self.assertRaises(ValueError) as cm,
        ):
            APIClient(token="jwt").get_gpu_factors()
        self.assertEqual(str(cm.exception), "gpu factors response missing factors")

    def test_get_gpu_factors_raises_service_http_error_on_bad_status(self):
        with (
            patch(
                "slurm_quota.client.urlopen",
                side_effect=fake_http_error(403),
            ),
            self.assertRaises(ServiceHTTPError) as cm,
        ):
            APIClient(token="jwt").get_gpu_factors()
        self.assertEqual(cm.exception.status, 403)

    def test_set_gpu_factor_sends_put(self):
        with patch(
            "slurm_quota.client.urlopen",
            return_value=_FakeUrlopenResponse({}, status=204),
        ) as m_urlopen:
            APIClient(token="jwt").set_gpu_factor("h100", 0.25)
        req = m_urlopen.call_args[0][0]
        self.assertEqual(req.method, "PUT")
        self.assertIn("/factors/gpu/h100", req.full_url)
        body = json.loads(req.data.decode("utf-8"))
        self.assertEqual(body, {"factor": 0.25})

    def test_set_gpu_factor_raises_service_http_error_on_bad_status(self):
        with (
            patch(
                "slurm_quota.client.urlopen",
                side_effect=fake_http_error(403),
            ),
            self.assertRaises(ServiceHTTPError) as cm,
        ):
            APIClient(token="jwt").set_gpu_factor("h100", 0.5)
        self.assertEqual(cm.exception.status, 403)


class TestAPIClientConsumption(SlurmQuotaTestCase):
    def test_adjust_consumption_sends_patch_for_pair_cpu(self):
        with patch(
            "slurm_quota.client.urlopen",
            return_value=_FakeUrlopenResponse({"total_consumed_seconds": 7800}),
        ) as m_urlopen:
            total = APIClient(token="jwt").adjust_consumption("bob", "hpc", "cpu", 1800)
        self.assertEqual(total, 7800)
        req = m_urlopen.call_args[0][0]
        self.assertEqual(req.method, "PATCH")
        self.assertIn("/consumption/bob/hpc/cpu", req.full_url)
        body = json.loads(req.data.decode("utf-8"))
        self.assertEqual(body, {"delta_seconds": 1800})

    def test_adjust_consumption_disables_append_reason(self):
        with patch(
            "slurm_quota.client.urlopen",
            return_value=_FakeUrlopenResponse({"total_consumed_seconds": 7800}),
        ) as m_urlopen:
            APIClient(token="jwt").adjust_consumption(
                "bob", "hpc", "cpu", 1800, reason="fix", append_reason=False
            )
        req = m_urlopen.call_args[0][0]
        body = json.loads(req.data.decode("utf-8"))
        self.assertEqual(
            body, {"delta_seconds": 1800, "reason": "fix", "append_reason": False}
        )

    def test_adjust_consumption_sends_reason_when_provided(self):
        with patch(
            "slurm_quota.client.urlopen",
            return_value=_FakeUrlopenResponse({"total_consumed_seconds": 7800}),
        ) as m_urlopen:
            APIClient(token="jwt").adjust_consumption(
                "bob", "hpc", "cpu", 1800, reason="correct billing error"
            )
        req = m_urlopen.call_args[0][0]
        body = json.loads(req.data.decode("utf-8"))
        self.assertEqual(
            body, {"delta_seconds": 1800, "reason": "correct billing error"}
        )

    def test_adjust_consumption_sends_account_comment_target(self):
        for kwargs, expected in (
            (
                {"reason": "fix", "comment_target": "account"},
                {"delta_seconds": 1800, "reason": "fix", "append_reason": "account"},
            ),
            (
                {"reason": "fix", "comment_target": "user"},
                {"delta_seconds": 1800, "reason": "fix"},
            ),
            (
                {"reason": "fix", "append_reason": False, "comment_target": "account"},
                {"delta_seconds": 1800, "reason": "fix", "append_reason": False},
            ),
            ({"comment_target": "account"}, {"delta_seconds": 1800}),
        ):
            with (
                self.subTest(kwargs=kwargs),
                patch(
                    "slurm_quota.client.urlopen",
                    return_value=_FakeUrlopenResponse({"total_consumed_seconds": 7800}),
                ) as m_urlopen,
            ):
                APIClient(token="jwt").adjust_consumption(
                    "bob", "hpc", "cpu", 1800, **kwargs
                )
            body = json.loads(m_urlopen.call_args[0][0].data.decode("utf-8"))
            self.assertEqual(body, expected)

    def test_adjust_consumption_sends_patch_for_pair_gpu(self):
        with patch(
            "slurm_quota.client.urlopen",
            return_value=_FakeUrlopenResponse({"total_consumed_seconds": 0}),
        ) as m_urlopen:
            total = APIClient(token="jwt").adjust_consumption("bob", "hpc", "gpu", -600)
        self.assertEqual(total, 0)
        req = m_urlopen.call_args[0][0]
        self.assertIn("/consumption/bob/hpc/gpu", req.full_url)
        body = json.loads(req.data.decode("utf-8"))
        self.assertEqual(body, {"delta_seconds": -600})

    def test_adjust_raises_service_http_error_on_bad_status(self):
        with (
            patch(
                "slurm_quota.client.urlopen",
                side_effect=fake_http_error(403),
            ),
            self.assertRaises(ServiceHTTPError) as cm,
        ):
            APIClient(token="jwt").adjust_consumption("bob", "hpc", "gpu", 10)
        self.assertEqual(cm.exception.status, 403)

    def test_adjust_raises_value_error_when_token_missing(self):
        with self.assertRaises(ValueError):
            APIClient(token=None).adjust_consumption("bob", "hpc", "cpu", 10)

    def test_adjust_raises_value_error_when_total_missing(self):
        with (
            patch(
                "slurm_quota.client.urlopen",
                return_value=_FakeUrlopenResponse({}),
            ),
            self.assertRaises(ValueError),
        ):
            APIClient(token="jwt").adjust_consumption("bob", "hpc", "cpu", 10)


class TestAPIClientAdjustQuota(SlurmQuotaTestCase):
    def test_adjust_user_quota_sends_patch(self):
        with patch(
            "slurm_quota.client.urlopen",
            return_value=_FakeUrlopenResponse({"quota_minutes": 720}),
        ) as m_urlopen:
            quota = APIClient(token="jwt").adjust_quota("users", "bob", "cpu", 120)
        self.assertEqual(quota, 720)
        req = m_urlopen.call_args[0][0]
        self.assertEqual(req.method, "PATCH")
        self.assertIn("/quotas/users/bob/cpu", req.full_url)
        self.assertEqual(json.loads(req.data.decode("utf-8")), {"delta_minutes": 120})

    def test_adjust_account_quota_sends_reason(self):
        with patch(
            "slurm_quota.client.urlopen",
            return_value=_FakeUrlopenResponse({"quota_minutes": 0}),
        ) as m_urlopen:
            APIClient(token="jwt").adjust_quota(
                "accounts", "hpc", "gpu", -60, reason="end", append_reason=False
            )
        req = m_urlopen.call_args[0][0]
        self.assertIn("/quotas/accounts/hpc/gpu", req.full_url)
        self.assertEqual(
            json.loads(req.data.decode("utf-8")),
            {"delta_minutes": -60, "reason": "end", "append_reason": False},
        )

    def test_adjust_quota_raises_service_http_error(self):
        with (
            patch("slurm_quota.client.urlopen", side_effect=fake_http_error(400)),
            self.assertRaises(ServiceHTTPError) as cm,
        ):
            APIClient(token="jwt").adjust_quota("users", "bob", "cpu", 10)
        self.assertEqual(cm.exception.status, 400)

    def test_adjust_quota_raises_value_error_when_quota_missing(self):
        with (
            patch(
                "slurm_quota.client.urlopen",
                return_value=_FakeUrlopenResponse({}),
            ),
            self.assertRaises(ValueError),
        ):
            APIClient(token="jwt").adjust_quota("users", "bob", "cpu", 10)


class TestAPIClientTls(SlurmQuotaTestCase):
    def test_http_url_passes_no_ssl_context(self):
        with patch(
            "slurm_quota.client.urlopen",
            return_value=_FakeUrlopenResponse(_sample_payload()),
        ) as m_urlopen:
            APIClient(token="jwt").stats(None, None, True)
        self.assertIsNone(m_urlopen.call_args.kwargs.get("context"))

    def test_https_url_passes_ssl_context(self):
        with patch(
            "slurm_quota.client.urlopen",
            return_value=_FakeUrlopenResponse(_sample_payload()),
        ) as m_urlopen:
            APIClient(token="jwt", base_url="https://controller:9911/").stats(
                None, None, True
            )
        context = m_urlopen.call_args.kwargs.get("context")
        self.assertIsInstance(context, ssl.SSLContext)

    def test_ca_cert_env_passes_ssl_context(self):
        with tempfile.TemporaryDirectory() as tmp:
            cert, _key = write_test_tls_certs(Path(tmp))
            with (
                patch.dict("os.environ", {"SLURM_QUOTA_CA_CERT": str(cert)}),
                patch(
                    "slurm_quota.client.urlopen",
                    return_value=_FakeUrlopenResponse(_sample_payload()),
                ) as m_urlopen,
            ):
                APIClient(token="jwt").stats(None, None, True)
        context = m_urlopen.call_args.kwargs.get("context")
        self.assertIsInstance(context, ssl.SSLContext)


class TestAPIClientAppTokens(SlurmQuotaTestCase):
    def test_create_app_token(self):
        with patch(
            "slurm_quota.client.urlopen",
            return_value=_FakeUrlopenResponse({"id": "abc", "token": "t"}, status=201),
        ) as m_urlopen:
            payload = APIClient(token="jwt").create_app_token(
                "ci", ["stats:read:own"], 30
            )
        self.assertEqual(payload["token"], "t")
        req = m_urlopen.call_args[0][0]
        self.assertEqual(req.get_method(), "POST")
        self.assertTrue(req.full_url.endswith("/tokens"))
        self.assertEqual(
            json.loads(req.data.decode("utf-8")),
            {"name": "ci", "scopes": ["stats:read:own"], "duration": 30},
        )

    def test_create_app_token_without_duration(self):
        with patch(
            "slurm_quota.client.urlopen",
            return_value=_FakeUrlopenResponse({"id": "abc"}, status=201),
        ) as m_urlopen:
            APIClient(token="jwt").create_app_token("ci", ["stats:read:own"])
        body = json.loads(m_urlopen.call_args[0][0].data.decode("utf-8"))
        self.assertNotIn("duration", body)

    def test_list_app_tokens_of_user(self):
        with patch(
            "slurm_quota.client.urlopen",
            return_value=_FakeUrlopenResponse({"tokens": [{"id": "abc"}]}),
        ) as m_urlopen:
            tokens = APIClient(token="jwt").list_app_tokens("bob")
        self.assertEqual(tokens, [{"id": "abc"}])
        self.assertTrue(
            m_urlopen.call_args[0][0].full_url.endswith("/tokens?username=bob")
        )

    def test_revoke_app_token(self):
        with patch(
            "slurm_quota.client.urlopen",
            return_value=_FakeUrlopenResponse(status=204),
        ) as m_urlopen:
            APIClient(token="jwt").revoke_app_token("abc")
        req = m_urlopen.call_args[0][0]
        self.assertEqual(req.get_method(), "DELETE")
        self.assertTrue(req.full_url.endswith("/tokens/abc"))


class TestServiceUnreachableError(SlurmQuotaTestCase):
    URL = "http://controller:9911/"

    def _unreachable(self, reason):
        with (
            patch("slurm_quota.client.urlopen", side_effect=URLError(reason)),
            self.assertRaises(ServiceUnreachableError) as cm,
        ):
            APIClient(token="jwt", base_url=self.URL).stats(None, None, True)
        return cm.exception

    def test_os_error_reported_without_errno(self):
        exc = self._unreachable(
            ConnectionRefusedError(errno.ECONNREFUSED, "Connection refused")
        )
        self.assertEqual(exc.url, self.URL)
        self.assertEqual(exc.reason, "Connection refused")
        self.assertEqual(
            str(exc),
            "Unable to reach slurm-quota REST API at http://controller:9911/: "
            "Connection refused",
        )

    def test_name_resolution_error_reported_without_errno(self):
        exc = self._unreachable(
            socket.gaierror(socket.EAI_NONAME, "Name or service not known")
        )
        self.assertEqual(exc.reason, "Name or service not known")
