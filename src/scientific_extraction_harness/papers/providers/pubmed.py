# SPDX-FileCopyrightText: 2026 top-papers-graph contributors
# SPDX-License-Identifier: GPL-3.0-or-later

"""Search PubMed and hydrate the ranked PMIDs with one ESummary request.

E-utilities field mapping adapted from top-papers/top-papers-graph,
src/scireason/connectors/pubmed.py at 8d38091c4fa380863ed3e60d6692764211799013.
"""

from __future__ import annotations

import html
import os
import re

from ..contracts import Paper, ProviderResult, SearchRequest, normalize_doi
from ._http import JsonClient, ProviderRequestError, search_terms


_API_URL = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
_CLIENT = JsonClient(min_request_interval=0.35)
_PMID = re.compile(r"[1-9][0-9]*")
_PMCID = re.compile(r"PMC[1-9][0-9]*", re.IGNORECASE)


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def _paper(pmid: str, item: object) -> Paper | None:
    if not isinstance(item, dict) or "error" in item:
        return None
    title = " ".join(re.sub(r"</?[A-Za-z][^<>]*>", "", html.unescape(_text(item.get("title")))).split())
    if not title:
        return None

    ids = {"pmid": pmid}
    article_ids = item.get("articleids")
    for record in article_ids if isinstance(article_ids, list) else ():
        if not isinstance(record, dict):
            continue
        id_type = _text(record.get("idtype")).lower()
        value = _text(record.get("value"))
        if id_type == "doi" and (doi := normalize_doi(value)):
            ids.setdefault("doi", doi)
        elif id_type in {"pmc", "pmcid"} and _PMCID.fullmatch(value):
            ids.setdefault("pmcid", value.upper())
    location = _text(item.get("elocationid"))
    if "doi" not in ids and (doi := normalize_doi(location)):
        ids["doi"] = doi

    authors = item.get("authors")
    names = tuple(
        name for author in authors if isinstance(author, dict) and (name := _text(author.get("name")))
    ) if isinstance(authors, list) else ()
    date = _text(item.get("pubdate"))
    year = int(date[:4]) if re.match(r"[0-9]{4}\b", date) else None
    pmcid = ids.get("pmcid")
    return Paper(
        title=title, ids=ids, authors=names, year=year,
        landing_url=f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/",
        download_ref=f"pmc:{pmcid}" if pmcid else None,
    )


def _params() -> dict[str, str | int]:
    params: dict[str, str | int] = {
        "db": "pubmed", "retmode": "json", "tool": "scientific-extraction-harness",
    }
    for param, variable in (("api_key", "NCBI_API_KEY"), ("email", "NCBI_EMAIL")):
        if value := os.getenv(variable, "").strip():
            params[param] = value
    return params


def search_pubmed(request: SearchRequest, limit: int) -> ProviderResult:
    params = _params()
    try:
        data = _CLIENT.get(f"{_API_URL}/esearch.fcgi", {
            **params, "term": search_terms(request.query, request.keywords),
            "retmax": limit, "sort": "relevance",
        })
        result = data.get("esearchresult")
        if not isinstance(result, dict) or not isinstance(result.get("idlist"), list):
            return ProviderResult(status="invalid_response")
        rows = result["idlist"]
        pmids = [value for value in rows[:limit] if isinstance(value, str) and _PMID.fullmatch(value)]
        if rows and not pmids:
            return ProviderResult(status="invalid_response")
        if pmids:
            summary = _CLIENT.get(f"{_API_URL}/esummary.fcgi", {**params, "id": ",".join(pmids)})
        else:
            summary = {"result": {}}
    except ProviderRequestError as error:
        return ProviderResult(status=error.status)

    summaries = summary.get("result")
    if not isinstance(summaries, dict):
        return ProviderResult(status="invalid_response")
    papers = tuple(paper for pmid in pmids if (paper := _paper(pmid, summaries.get(pmid))) is not None)
    if pmids and not papers:
        return ProviderResult(status="invalid_response")
    if len(papers) < min(len(rows), limit):
        return ProviderResult(status="incomplete", papers=papers)

    count = result.get("count")
    has_more = True if len(rows) > limit else None
    if has_more is None and isinstance(count, str) and re.fullmatch(r"[0-9]{1,12}", count):
        has_more = int(count) > len(rows)
    return ProviderResult(papers=papers, has_more=has_more)
