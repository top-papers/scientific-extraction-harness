"""Bounded JSON requests to provider endpoints."""

from __future__ import annotations

from http.client import HTTPException
import json
from threading import Lock
from time import monotonic, sleep
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

from ..contracts import SourceStatus


_MAX_RESPONSE_BYTES = 8 * 1024 * 1024


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # API credentials are only meant for the original provider.
        return None


_opener = build_opener(_NoRedirect)


class ProviderRequestError(Exception):
    def __init__(self, status: SourceStatus, http_code: int | None = None) -> None:
        super().__init__(status)
        self.status = status
        self.http_code = http_code


class JsonClient:
    def __init__(self, *, min_request_interval: float = 0.0) -> None:
        self._interval = min_request_interval
        self._lock = Lock()
        self._last_request: float | None = None

    def get(
        self, url: str, params: dict[str, str | int], *, headers: dict[str, str] | None = None,
    ) -> dict:
        payload = self.get_bytes(url, params, headers=headers)
        try:
            data = json.loads(payload)
        except (ValueError, RecursionError):
            raise ProviderRequestError("invalid_response") from None
        if not isinstance(data, dict):
            raise ProviderRequestError("invalid_response")
        return data

    def get_bytes(
        self, url: str, params: dict[str, str | int], *, headers: dict[str, str] | None = None,
    ) -> bytes:
        request = Request(f"{url}?{urlencode(params)}" if params else url, headers={
            "Accept": "application/json",
            "User-Agent": "scientific-extraction-harness (https://github.com/top-papers/scientific-extraction-harness)",
            **(headers or {}),
        })
        try:
            with self._lock:
                if self._last_request is not None:
                    delay = self._interval - (monotonic() - self._last_request)
                    if delay > 0:
                        sleep(delay)
                self._last_request = monotonic()
                with _opener.open(request, timeout=10) as response:
                    payload = response.read(_MAX_RESPONSE_BYTES + 1)
        except HTTPError as error:
            error.close()
            statuses: dict[int, SourceStatus] = {
                401: "auth_required", 403: "auth_required", 429: "rate_limited",
            }
            raise ProviderRequestError(statuses.get(error.code, "upstream_error"), error.code) from None
        except URLError as error:
            status = "timeout" if isinstance(error.reason, TimeoutError) else "upstream_error"
            raise ProviderRequestError(status) from None
        except TimeoutError:
            raise ProviderRequestError("timeout") from None
        except (HTTPException, OSError, ValueError):
            raise ProviderRequestError("upstream_error") from None

        if len(payload) > _MAX_RESPONSE_BYTES:
            raise ProviderRequestError("invalid_response")
        return payload


def search_terms(query: str | None, keywords: tuple[str, ...]) -> str:
    if query is not None:
        return query
    return " AND ".join('"' + word.replace('"', ' ').strip() + '"' for word in keywords)
