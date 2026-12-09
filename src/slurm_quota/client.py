# Copyright (c) 2025 Rackslab
# Copyright (c) 2025 Université de Montpellier
# SPDX-License-Identifier: GPL-2.0-or-later

"""HTTP client for the slurm-quota stats API."""

from __future__ import annotations

import json
import logging
import os
import ssl
from http import HTTPStatus
from typing import Any, Literal, NamedTuple
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urljoin, urlparse
from urllib.request import Request, urlopen

logger = logging.getLogger("slurm_quota")


class StatsData(NamedTuple):
    """Rows of /stats, and whether the comments of users and accounts are
    visible to the requester (they are None otherwise)."""

    users: list[dict[str, Any]]
    accounts: list[dict[str, Any]]
    breakdown: list[dict[str, Any]]
    comments_visible: bool = True


class ServiceHTTPError(Exception):
    """Raised when an HTTP service endpoint returns a non-success status."""

    def __init__(
        self,
        status: int,
        *,
        message: str | None = None,
        error: str | None = None,
    ):
        self.status = status
        self.message = message
        self.error = error
        super().__init__(f"HTTP {status}")

    def status_text(self) -> str:
        """HTTP status, with the API JSON message appended when present."""
        if self.message:
            return f"HTTP {self.status}: {self.message}"
        return f"HTTP {self.status}"

    @classmethod
    def from_http_error(cls, exc: HTTPError) -> ServiceHTTPError:
        payload: dict[str, Any] = {}
        try:
            raw = exc.read()
            if raw:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    payload = parsed
        except (json.JSONDecodeError, OSError):
            pass
        message = payload.get("message")
        error = payload.get("error")
        return cls(
            exc.code,
            message=message if isinstance(message, str) else None,
            error=error if isinstance(error, str) else None,
        )


class ServiceUnreachableError(Exception):
    """Raised when the slurm-quota service cannot be reached."""

    def __init__(self, url: str, reason: str):
        self.url = url
        self.reason = reason
        super().__init__(f"Unable to reach slurm-quota REST API at {url}: {reason}")

    @classmethod
    def from_url_error(cls, exc: URLError, url: str) -> ServiceUnreachableError:
        reason = exc.reason
        if isinstance(reason, OSError) and reason.strerror:
            # Report error message without [Errno N] prefix
            return cls(url, reason.strerror)
        return cls(url, str(reason))


def _default_base_url() -> str:
    return os.environ.get("SLURM_QUOTA_URL", "http://127.0.0.1:9911/")


def _quote_name(value: str) -> str:
    return quote(value, safe="")


def _add_reason(body: dict[str, Any], reason: str | None, append_reason: bool) -> None:
    """Add reason to request body, with append_reason disabled when the reason
    must not be appended to comments (appended by default by the service)."""
    if reason is None:
        return
    body["reason"] = reason
    if not append_reason:
        body["append_reason"] = False


def _ssl_context(base_url: str) -> ssl.SSLContext | None:
    ca_cert = os.environ.get("SLURM_QUOTA_CA_CERT")
    if ca_cert:
        return ssl.create_default_context(cafile=ca_cert)
    if urlparse(base_url).scheme == "https":
        return ssl.create_default_context()
    return None


class APIClient:
    """HTTP client for the slurm-quota REST API."""

    def __init__(self, token: str | None = None, base_url: str | None = None):
        self.token = token
        self.base_url = base_url if base_url is not None else _default_base_url()

    def _request_headers(self, *, include_auth: bool = False) -> dict[str, str]:
        headers = {"Accept": "application/json"}
        if include_auth and self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        return headers

    def _api_request(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        params: dict[str, str] | None = None,
        require_token: bool = True,
        include_auth: bool | None = None,
        success_status: int = HTTPStatus.OK,
    ) -> dict[str, Any]:
        if require_token and not self.token:
            raise ValueError("API token is required")
        if include_auth is None:
            include_auth = require_token
        url = urljoin(self.base_url, path)
        if params:
            url = f"{url}?{urlencode(params)}"
        data = None
        headers = self._request_headers(include_auth=include_auth)
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = Request(url, data=data, headers=headers, method=method)
        try:
            with urlopen(request, context=_ssl_context(self.base_url)) as resp:
                status = resp.status
                raw = resp.read()
                payload: dict[str, Any] = {}
                if raw:
                    parsed = json.loads(raw)
                    if isinstance(parsed, dict):
                        payload = parsed
                if status != success_status:
                    raise ServiceHTTPError(status)
                return payload
        except HTTPError as exc:
            raise ServiceHTTPError.from_http_error(exc) from exc
        except URLError as exc:
            raise ServiceUnreachableError.from_url_error(exc, self.base_url) from exc

    def login(self, username: str, password: str) -> dict[str, Any]:
        """
        Request a JWT from POST /login and store it on this client.

        Args:
            username: LDAP username.
            password: LDAP password.

        Returns:
            Full JSON payload from the login response.

        Raises:
            ServiceHTTPError: Response status was not HTTP OK.
            ServiceUnreachableError: Network or URL handling failure from urlopen.
            ValueError: Response body did not contain a token.
        """
        payload = self._api_request(
            "POST",
            "login",
            body={"username": username, "password": password},
            require_token=False,
            include_auth=False,
        )

        token = payload.get("token")
        if not isinstance(token, str) or not token:
            raise ValueError("login response did not contain a token")
        self.token = token
        return payload

    def stats(
        self,
        selected_username: str | None,
        selected_account: str | None,
        show_all: bool,
        include_breakdown: bool = False,
    ) -> StatsData:
        """
        Request /stats and return user, account and breakdown rows, with the
        visibility of comments.

        Sends self.token as a Bearer header when set.

        Args:
            selected_username: User filter when not show_all (may be None if show_all).
            selected_account: Account filter to apply on account stats.
            show_all: If True, do not add a username query parameter.
            include_breakdown: If True, request the consumption breakdown per
                user/account pair.

        Returns:
            StatsData with users, accounts and breakdown lists from the JSON
            payload, breakdown being empty unless include_breakdown is True,
            and comments_visible, True when the service does not tell.

        Raises:
            ServiceHTTPError: Response status was not HTTP OK.
            ServiceUnreachableError: Network or URL handling failure from urlopen.
        """
        stats_params: dict[str, str] = {}
        if selected_username and not show_all:
            stats_params["username"] = selected_username
        if selected_account:
            stats_params["account"] = selected_account
        if include_breakdown:
            stats_params["breakdown"] = "true"
        stats_payload = self._api_request(
            "GET",
            "stats",
            params=stats_params or None,
            include_auth=True,
        )

        users_data: list[dict[str, Any]] = list(stats_payload.get("users", []))
        accounts_data: list[dict[str, Any]] = list(stats_payload.get("accounts", []))
        breakdown_data: list[dict[str, Any]] = list(stats_payload.get("breakdown", []))
        comments_visible = bool(stats_payload.get("comments_visible", True))
        return StatsData(users_data, accounts_data, breakdown_data, comments_visible)

    def me(self) -> dict[str, Any]:
        return self._api_request("GET", "me")

    def create_app_token(
        self, name: str, scopes: list[str], duration: int | None = None
    ) -> dict[str, Any]:
        """Create an application token, the response contains the token."""
        body: dict[str, Any] = {"name": name, "scopes": scopes}
        if duration is not None:
            body["duration"] = duration
        return self._api_request(
            "POST", "tokens", body=body, success_status=HTTPStatus.CREATED
        )

    def list_app_tokens(
        self, username: str | None = None, show_all: bool = False
    ) -> list[dict[str, Any]]:
        params: dict[str, str] = {}
        if username:
            params["username"] = username
        if show_all:
            params["all"] = "true"
        payload = self._api_request("GET", "tokens", params=params or None)
        tokens = payload.get("tokens", [])
        if not isinstance(tokens, list):
            return []
        return list(tokens)

    def revoke_app_token(self, token_id: str) -> None:
        self._api_request(
            "DELETE",
            f"tokens/{_quote_name(token_id)}",
            success_status=HTTPStatus.NO_CONTENT,
        )

    def users_roles(self) -> list[dict[str, Any]]:
        payload = self._api_request("GET", "roles")
        users = payload.get("users", [])
        if not isinstance(users, list):
            return []
        return list(users)

    def grant_role(self, role: Literal["operator", "manager"], username: str) -> None:
        self._api_request(
            "PUT",
            f"roles/{role}s/{_quote_name(username)}",
            require_token=True,
            success_status=HTTPStatus.NO_CONTENT,
        )

    def revoke_role(self, role: Literal["operator", "manager"], username: str) -> None:
        self._api_request(
            "DELETE",
            f"roles/{role}s/{_quote_name(username)}",
            require_token=True,
            success_status=HTTPStatus.NO_CONTENT,
        )

    def list_manager_accounts(self, username: str) -> list[str]:
        payload = self._api_request(
            "GET",
            f"roles/managers/{_quote_name(username)}/accounts",
            require_token=True,
        )
        accounts = payload.get("accounts", [])
        if not isinstance(accounts, list):
            return []
        return [str(account) for account in accounts]

    def add_manager_account(self, username: str, account: str) -> None:
        self._api_request(
            "PUT",
            f"roles/managers/{_quote_name(username)}/accounts/{_quote_name(account)}",
            require_token=True,
            success_status=HTTPStatus.NO_CONTENT,
        )

    def remove_manager_account(self, username: str, account: str) -> None:
        self._api_request(
            "DELETE",
            f"roles/managers/{_quote_name(username)}/accounts/{_quote_name(account)}",
            require_token=True,
            success_status=HTTPStatus.NO_CONTENT,
        )

    def set_user_cpu_quota(
        self,
        username: str,
        quota_minutes: int,
        *,
        reason: str | None = None,
        append_reason: bool = True,
    ) -> None:
        body: dict[str, Any] = {"quota_minutes": quota_minutes}
        _add_reason(body, reason, append_reason)
        self._api_request(
            "PUT",
            f"quotas/users/{_quote_name(username)}/cpu",
            body=body,
            require_token=True,
            success_status=HTTPStatus.NO_CONTENT,
        )

    def set_user_gpu_quota(
        self,
        username: str,
        quota_minutes: int,
        *,
        reason: str | None = None,
        append_reason: bool = True,
    ) -> None:
        body: dict[str, Any] = {"quota_minutes": quota_minutes}
        _add_reason(body, reason, append_reason)
        self._api_request(
            "PUT",
            f"quotas/users/{_quote_name(username)}/gpu",
            body=body,
            require_token=True,
            success_status=HTTPStatus.NO_CONTENT,
        )

    def set_account_cpu_quota(
        self,
        account: str,
        quota_minutes: int,
        *,
        reason: str | None = None,
        append_reason: bool = True,
    ) -> None:
        body: dict[str, Any] = {"quota_minutes": quota_minutes}
        _add_reason(body, reason, append_reason)
        self._api_request(
            "PUT",
            f"quotas/accounts/{_quote_name(account)}/cpu",
            body=body,
            require_token=True,
            success_status=HTTPStatus.NO_CONTENT,
        )

    def set_account_gpu_quota(
        self,
        account: str,
        quota_minutes: int,
        *,
        reason: str | None = None,
        append_reason: bool = True,
    ) -> None:
        body: dict[str, Any] = {"quota_minutes": quota_minutes}
        _add_reason(body, reason, append_reason)
        self._api_request(
            "PUT",
            f"quotas/accounts/{_quote_name(account)}/gpu",
            body=body,
            require_token=True,
            success_status=HTTPStatus.NO_CONTENT,
        )

    def adjust_quota(
        self,
        entity: Literal["users", "accounts"],
        name: str,
        resource: Literal["cpu", "gpu"],
        delta_minutes: int,
        *,
        reason: str | None = None,
        append_reason: bool = True,
    ) -> int:
        """Adjust the quota of a user or an account by a signed delta in
        minutes, return the new quota in minutes."""
        body: dict[str, Any] = {"delta_minutes": delta_minutes}
        _add_reason(body, reason, append_reason)
        payload = self._api_request(
            "PATCH",
            f"quotas/{entity}/{_quote_name(name)}/{resource}",
            body=body,
            require_token=True,
        )
        quota = payload.get("quota_minutes")
        if not isinstance(quota, int):
            raise ValueError("adjust response did not contain quota_minutes")
        return quota

    def set_user_comment(self, username: str, comment: str | None) -> None:
        """Set the comment of a user, None to clear it."""
        self._api_request(
            "PUT",
            f"comments/users/{_quote_name(username)}",
            body={"comment": comment},
            require_token=True,
            success_status=HTTPStatus.NO_CONTENT,
        )

    def set_account_comment(self, account: str, comment: str | None) -> None:
        """Set the comment of an account, None to clear it."""
        self._api_request(
            "PUT",
            f"comments/accounts/{_quote_name(account)}",
            body={"comment": comment},
            require_token=True,
            success_status=HTTPStatus.NO_CONTENT,
        )

    def get_default_quotas(self) -> dict[str, int]:
        payload = self._api_request("GET", "quotas/defaults", require_token=True)
        result: dict[str, int] = {}
        for field in (
            "user_cpu_minutes",
            "user_gpu_minutes",
            "account_cpu_minutes",
            "account_gpu_minutes",
        ):
            value = payload.get(field)
            if not isinstance(value, int):
                raise ValueError(f"default quotas response missing {field}")
            result[field] = value
        return result

    def set_default_quotas(
        self,
        *,
        user_cpu: int | None = None,
        user_gpu: int | None = None,
        account_cpu: int | None = None,
        account_gpu: int | None = None,
    ) -> None:
        body: dict[str, int] = {}
        if user_cpu is not None:
            body["user_cpu_minutes"] = user_cpu
        if user_gpu is not None:
            body["user_gpu_minutes"] = user_gpu
        if account_cpu is not None:
            body["account_cpu_minutes"] = account_cpu
        if account_gpu is not None:
            body["account_gpu_minutes"] = account_gpu
        self._api_request(
            "PUT",
            "quotas/defaults",
            body=body,
            require_token=True,
            success_status=HTTPStatus.NO_CONTENT,
        )

    def adjust_consumption(
        self,
        username: str,
        account: str,
        resource: Literal["cpu", "gpu"],
        delta_seconds: int,
        *,
        reason: str | None = None,
        append_reason: bool = True,
        comment_target: Literal["user", "account"] = "user",
    ) -> int:
        """Adjust consumption of a user on an account. The reason is appended
        to the comment of the user, or of the account with comment_target."""
        path = f"consumption/{_quote_name(username)}/{_quote_name(account)}/{resource}"
        body: dict[str, Any] = {"delta_seconds": delta_seconds}
        _add_reason(body, reason, append_reason)
        if reason is not None and append_reason and comment_target == "account":
            body["append_reason"] = "account"
        payload = self._api_request(
            "PATCH",
            path,
            body=body,
            require_token=True,
        )
        total = payload.get("total_consumed_seconds")
        if not isinstance(total, int):
            raise ValueError("adjust response did not contain total_consumed_seconds")
        return total

    def get_gpu_factors(self) -> dict[str, Any]:
        payload = self._api_request("GET", "factors/gpu", require_token=True)
        default_factor = payload.get("default_factor")
        factors = payload.get("factors")
        if not isinstance(default_factor, (int, float)):
            raise ValueError("gpu factors response missing default_factor")
        if not isinstance(factors, dict):
            raise ValueError("gpu factors response missing factors")
        return {
            "default_factor": float(default_factor),
            "factors": {str(k): float(v) for k, v in factors.items()},
        }

    def set_gpu_factor(self, gpu_type: str, factor: float) -> None:
        self._api_request(
            "PUT",
            f"factors/gpu/{gpu_type}",
            body={"factor": factor},
            require_token=True,
            success_status=HTTPStatus.NO_CONTENT,
        )
