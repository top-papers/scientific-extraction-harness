# SPDX-FileCopyrightText: 2026 top-papers-graph contributors
# SPDX-License-Identifier: GPL-3.0-or-later

"""Search the official arXiv Atom API.

Atom field mapping adapted from top-papers/top-papers-graph,
src/scireason/connectors/arxiv.py at 8d38091c4fa380863ed3e60d6692764211799013.
"""

from __future__ import annotations

from http.client import HTTPException
import re
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen
import xml.etree.ElementTree as ET

from ..contracts import Paper, ProviderResult, SearchRequest


_API_URL = "https://export.arxiv.org/api/query"
_NAMESPACES = {
    "atom": "http://www.w3.org/2005/Atom",
    "arxiv": "http://arxiv.org/schemas/atom",
    "opensearch": "http://a9.com/-/spec/opensearch/1.1/",
}
_HOSTS = {"arxiv.org", "www.arxiv.org", "export.arxiv.org"}
_ARXIV_ID = re.compile(r"(?:[0-9]{4}\.[0-9]{4,5}|[a-z][a-z0-9.-]*/[0-9]{7})(?:v[1-9][0-9]*)?")
_TERM = re.compile(r"[\w.+#-]+")
_MIN_REQUEST_INTERVAL = 3.0
_MAX_RESPONSE_BYTES = 4 * 1024 * 1024
_REQUEST_LOCK = threading.Lock()
_last_request_started: float | None = None


def _tokens(text: str) -> list[str]:
    return [token for token in _TERM.findall(text) if any(char.isalnum() for char in token)]


def _search_expression(request: SearchRequest) -> str:
    terms = (
        [" ".join(_tokens(keyword)) for keyword in request.keywords]
        if request.keywords else _tokens(request.query or "")
    )
    return " AND ".join(f'all:"{term}"' for term in terms)


def _read_feed(expression: str, limit: int) -> bytes:
    global _last_request_started

    params = urlencode({
        "search_query": expression,
        "start": 0,
        "max_results": limit,
        "sortBy": "relevance",
        "sortOrder": "descending",
    })
    request = Request(
        f"{_API_URL}?{params}",
        headers={
            "Accept": "application/atom+xml",
            "User-Agent": "scientific-extraction-harness (https://github.com/top-papers/scientific-extraction-harness)",
        },
    )
    with _REQUEST_LOCK:
        if _last_request_started is not None:
            remaining = _MIN_REQUEST_INTERVAL - (time.monotonic() - _last_request_started)
            if remaining > 0:
                time.sleep(remaining)
        _last_request_started = time.monotonic()
        with urlopen(request, timeout=10) as response:
            payload = response.read(_MAX_RESPONSE_BYTES + 1)
    if len(payload) > _MAX_RESPONSE_BYTES:
        raise ValueError("arXiv feed exceeds the size limit")
    return payload


def parse_arxiv_id(value: str) -> str | None:
    value = value.strip()
    if _ARXIV_ID.fullmatch(value):
        return value
    try:
        url = urlsplit(value)
    except ValueError:
        return None
    if url.scheme not in {"http", "https"} or url.hostname not in _HOSTS:
        return None
    if url.path.startswith("/abs/"):
        identifier = url.path.removeprefix("/abs/").rstrip("/")
    elif url.path.startswith("/pdf/"):
        identifier = url.path.removeprefix("/pdf/").rstrip("/").removesuffix(".pdf")
    else:
        return None
    return identifier if _ARXIV_ID.fullmatch(identifier) else None


def _paper(entry: ET.Element) -> Paper | None:
    raw_id = entry.findtext("atom:id", default="", namespaces=_NAMESPACES)
    arxiv_id = parse_arxiv_id(raw_id)
    title = " ".join(entry.findtext("atom:title", default="", namespaces=_NAMESPACES).split())
    if not arxiv_id or not title:
        return None

    authors = tuple(
        " ".join(name.text.split())
        for name in entry.findall("atom:author/atom:name", namespaces=_NAMESPACES)
        if name.text and name.text.strip()
    )
    published = entry.findtext("atom:published", default="", namespaces=_NAMESPACES).strip()
    year = int(published[:4]) if re.match(r"[0-9]{4}-", published) else None
    doi = entry.findtext("arxiv:doi", default="", namespaces=_NAMESPACES)
    return Paper(
        title=title, ids={"arxiv": arxiv_id, "doi": doi}, authors=authors, year=year,
        landing_url=f"https://arxiv.org/abs/{arxiv_id}", download_ref=f"arxiv:{arxiv_id}",
    )


def _parse_feed(payload: bytes, limit: int) -> ProviderResult:
    root = ET.fromstring(payload)
    if root.tag != f"{{{_NAMESPACES['atom']}}}feed":
        return ProviderResult(status="invalid_response")
    entries = root.findall("atom:entry", namespaces=_NAMESPACES)
    selected = entries[:limit]
    papers = tuple(paper for entry in selected if (paper := _paper(entry)) is not None)
    if len(papers) < len(selected):
        status = "incomplete" if papers else "invalid_response"
        return ProviderResult(status=status, papers=papers)

    total_text = root.findtext("opensearch:totalResults", default="", namespaces=_NAMESPACES).strip()
    has_more = True if len(entries) > limit else None
    if has_more is None and re.fullmatch(r"[0-9]{1,12}", total_text):
        has_more = int(total_text) > len(entries)
    return ProviderResult(papers=papers, has_more=has_more)


def search_arxiv(request: SearchRequest, limit: int) -> ProviderResult:
    expression = _search_expression(request)
    try:
        return _parse_feed(_read_feed(expression, limit), limit)
    except HTTPError as error:
        error.close()
        if error.code == 429:
            return ProviderResult(status="rate_limited")
        return ProviderResult(status="upstream_error")
    except URLError as error:
        status = "timeout" if isinstance(error.reason, TimeoutError) else "upstream_error"
        return ProviderResult(status=status)
    except TimeoutError:
        return ProviderResult(status="timeout")
    except (HTTPException, OSError):
        return ProviderResult(status="upstream_error")
    except (ET.ParseError, ValueError):
        return ProviderResult(status="invalid_response")
