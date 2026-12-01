# SPDX-FileCopyrightText: 2026 top-papers-graph contributors
# SPDX-License-Identifier: GPL-3.0-or-later

"""Search OpenAlex Works and map records into the shared paper contract.

Field mapping adapted from top-papers/top-papers-graph,
src/scireason/connectors/openalex.py at 8d38091c4fa380863ed3e60d6692764211799013.
"""

from __future__ import annotations

from dataclasses import dataclass
import os
import re
from urllib.parse import quote, urlsplit

from ..contracts import Paper, ProviderResult, SearchRequest, normalize_doi
from ._http import JsonClient, ProviderRequestError, search_terms
from .arxiv import parse_arxiv_id


_API_URL = "https://api.openalex.org/works"
_SELECT = "id,doi,title,display_name,publication_year,ids,authorships,best_oa_location,locations"
_CLIENT = JsonClient()
_WORK_ID = re.compile(r"(?:https?://openalex\.org/)?(W[1-9][0-9]*)/?", re.IGNORECASE)
_PMID = re.compile(r"(?:https?://(?:pubmed\.ncbi\.nlm\.nih\.gov/|www\.ncbi\.nlm\.nih\.gov/pubmed/))?([1-9][0-9]*)/?")
_PMC_ID = re.compile(r"PMC[1-9][0-9]*", re.IGNORECASE)
_PMC_URL_PREFIX = {
    "pmc.ncbi.nlm.nih.gov": "/articles/",
    "www.ncbi.nlm.nih.gov": "/pmc/articles/",
    "europepmc.org": "/articles/",
}


def _mapping(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def _array(value: object) -> list:
    return value if isinstance(value, list) else []


def _text(value: object) -> str:
    return " ".join(value.split()) if isinstance(value, str) else ""


def _identifier(pattern: re.Pattern, value: object) -> str:
    match = pattern.fullmatch(_text(value))
    return match.group(1) if match else ""


def _pmcid(value: object) -> str:
    text = _text(value)
    if _PMC_ID.fullmatch(text):
        return text.upper()
    try:
        url = urlsplit(text)
    except ValueError:
        return ""
    prefix = _PMC_URL_PREFIX.get(url.hostname or "")
    if url.scheme not in {"https", "http"} or not prefix or not url.path.startswith(prefix):
        return ""
    identifier = url.path.removeprefix(prefix).split("/", 1)[0]
    return identifier.upper() if _PMC_ID.fullmatch(identifier) else ""


def _repository_ids(work: dict, identifiers: dict) -> tuple[str, str]:
    arxiv = parse_arxiv_id(_text(identifiers.get("arxiv")))
    pmcid = _pmcid(identifiers.get("pmcid"))
    for location in [_mapping(work.get("best_oa_location")), *_array(work.get("locations"))]:
        if not isinstance(location, dict) or location.get("is_oa") is False:
            continue
        landing = location.get("landing_page_url")
        if not arxiv:
            arxiv = parse_arxiv_id(_text(landing)) or parse_arxiv_id(_text(location.get("pdf_url")))
        pmcid = pmcid or _pmcid(landing) or _pmcid(location.get("pdf_url"))
        if arxiv and pmcid:
            break
    return arxiv or "", pmcid


def _paper(work: object) -> Paper | None:
    if not isinstance(work, dict):
        return None
    ids = _mapping(work.get("ids"))
    identifier = _identifier(_WORK_ID, work.get("id")) or _identifier(_WORK_ID, ids.get("openalex"))
    title = _text(work.get("title")) or _text(work.get("display_name"))
    if not identifier or not title:
        return None

    identifier = identifier.upper()
    doi = normalize_doi(_text(ids.get("doi"))) or normalize_doi(_text(work.get("doi")))
    arxiv, pmcid = _repository_ids(work, ids)
    pmid = _identifier(_PMID, ids.get("pmid"))
    authors = []
    for authorship in _array(work.get("authorships")):
        author = _mapping(_mapping(authorship).get("author"))
        name = _text(author.get("display_name"))
        if name:
            authors.append(name)
    year = work.get("publication_year")
    download_ref = None
    if arxiv:
        download_ref = f"arxiv:{arxiv}"
    elif pmcid:
        download_ref = f"pmc:{pmcid}"
    return Paper(
        title=title,
        ids={"openalex": identifier, "doi": doi or "", "pmid": pmid, "pmcid": pmcid, "arxiv": arxiv},
        authors=tuple(authors),
        year=year if type(year) is int and year > 0 else None,
        landing_url=f"https://doi.org/{quote(doi)}" if doi else f"https://openalex.org/{identifier}",
        download_ref=download_ref,
    )


def _headers() -> dict[str, str] | None:
    api_key = os.getenv("OPENALEX_API_KEY", "").strip()
    return {"Authorization": f"Bearer {api_key}"} if api_key else None


@dataclass(frozen=True)
class OpenPdf:
    url: str
    license: str | None = None


@dataclass(frozen=True)
class DownloadCopies:
    work_id: str = ""
    refs: tuple[str, ...] = ()
    pdfs: tuple[OpenPdf, ...] = ()


def download_copies(identifier: str) -> DownloadCopies:
    key = quote(identifier, safe=":/")
    work = _CLIENT.get(
        f"{_API_URL}/{key}", {"select": "id,ids,best_oa_location,locations"}, headers=_headers(),
    )
    arxiv, pmcid = _repository_ids(work, _mapping(work.get("ids")))
    refs = tuple(ref for ref in (f"arxiv:{arxiv}" if arxiv else "", f"pmc:{pmcid}" if pmcid else "") if ref)
    work_id = _identifier(_WORK_ID, work.get("id")) or _identifier(_WORK_ID, identifier)

    # Publisher URLs remain hints. The download layer controls the actual destinations.
    pdfs = {}
    locations = [_mapping(work.get("best_oa_location")), *_array(work.get("locations"))]
    for location in locations:
        if isinstance(location, dict) and location.get("is_oa") is True:
            if url := _text(location.get("pdf_url")):
                pdfs.setdefault(url, OpenPdf(url, _text(location.get("license")) or None))
    return DownloadCopies(work_id.upper(), refs, tuple(pdfs.values()))


def search_openalex(request: SearchRequest, limit: int) -> ProviderResult:
    params: dict[str, str | int] = {
        "search": search_terms(request.query, request.keywords), "per-page": limit, "select": _SELECT,
    }
    try:
        data = _CLIENT.get(_API_URL, params, headers=_headers())
    except ProviderRequestError as error:
        return ProviderResult(status=error.status)

    rows = data.get("results")
    if not isinstance(rows, list):
        return ProviderResult(status="invalid_response")
    papers = tuple(paper for row in rows[:limit] if (paper := _paper(row)) is not None)
    if rows and not papers:
        return ProviderResult(status="invalid_response")
    meta = _mapping(data.get("meta"))
    if meta.get("timed_out") is True or len(papers) < min(len(rows), limit):
        return ProviderResult(status="incomplete", papers=papers)
    count = meta.get("count")
    has_more = True if len(rows) > limit else None
    if has_more is None and type(count) is int and count >= 0:
        has_more = count > len(rows)
    return ProviderResult(papers=papers, has_more=has_more)
