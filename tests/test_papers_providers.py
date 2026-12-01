from io import BytesIO
import json
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit

import pytest

from scientific_extraction_harness.cli import main
from scientific_extraction_harness.papers.contracts import ProviderResult, SearchRequest
from scientific_extraction_harness.papers.providers import _http, arxiv, openalex, pubmed


WORK = {
    "id": "https://openalex.org/W123",
    "title": "Wave detection with radar",
    "publication_year": 2024,
    "ids": {"doi": "https://doi.org/10.5555/SHARED", "pmid": "https://pubmed.ncbi.nlm.nih.gov/42/"},
    "authorships": [{"author": {"display_name": "Example Researcher"}}],
    "locations": [
        {"is_oa": False, "landing_page_url": "https://arxiv.org/abs/2401.99999v1"},
        {"is_oa": True, "pdf_url": "https://arxiv.org/pdf/hep-th/9901001v2.pdf"},
    ],
}

SUMMARY = {
    "title": "Wave detection with <i>radar</i>",
    "pubdate": "2024 Aug",
    "articleids": [
        {"idtype": "doi", "value": "10.5555/shared"},
        {"idtype": "pmc", "value": "PMC1234"},
    ],
    "authors": [{"name": "Researcher E"}],
}


def test_openalex_parses_ids_and_reports_remaining_rows(monkeypatch):
    monkeypatch.setenv("OPENALEX_API_KEY", "fixture-key")

    def get(url, params, *, headers):
        assert url == "https://api.openalex.org/works"
        assert params["search"] == '"wave detection" AND "radar"'
        assert params["per-page"] == 2 and "api_key" not in params
        assert headers == {"Authorization": "Bearer fixture-key"}
        return {"results": [WORK], "meta": {"count": 6}}

    monkeypatch.setattr(openalex._CLIENT, "get", get)
    result = openalex.search_openalex(SearchRequest(keywords=("wave detection", "radar")), 2)
    assert result.status == "ok" and result.has_more is True
    assert result.papers[0].to_dict() == {
        "id": "doi:10.5555/shared",
        "title": "Wave detection with radar",
        "year": 2024,
        "authors": ["Example Researcher"],
        "ids": {"openalex": "W123", "pmid": "42", "arxiv": "hep-th/9901001", "doi": "10.5555/shared"},
        "sources": [],
        "landing_url": "https://doi.org/10.5555/shared",
        "download_ref": "arxiv:hep-th/9901001v2",
    }


def test_openalex_keeps_results_of_an_incomplete_response(monkeypatch):
    monkeypatch.setattr(
        openalex._CLIENT, "get",
        lambda *args, **kwargs: {"results": [WORK], "meta": {"count": 8, "timed_out": True}},
    )
    result = openalex.search_openalex(SearchRequest(query="radar"), 2)
    assert result.status == "incomplete"
    assert result.has_more is None
    assert len(result.papers) == 1


def test_pubmed_batches_summaries_and_keeps_esearch_order(monkeypatch):
    monkeypatch.setenv("NCBI_API_KEY", "fixture-key")
    monkeypatch.delenv("NCBI_EMAIL", raising=False)
    calls = []

    def get(url, params):
        calls.append(url.rsplit("/", 1)[-1])
        assert params["db"] == "pubmed" and params["retmode"] == "json"
        assert params["api_key"] == "fixture-key"
        if url.endswith("/esearch.fcgi"):
            assert params["term"] == '"respiration monitoring" AND "radar"'
            assert params["sort"] == "relevance" and params["retmax"] == 3
            return {"esearchresult": {"idlist": ["42", "41"], "count": "6"}}
        assert params["id"] == "42,41"
        return {"result": {
            "uids": ["41", "42"], "41": {"title": "Second ranked article"}, "42": SUMMARY,
        }}

    monkeypatch.setattr(pubmed._CLIENT, "get", get)
    result = pubmed.search_pubmed(SearchRequest(keywords=("respiration monitoring", "radar")), 3)
    assert calls == ["esearch.fcgi", "esummary.fcgi"]
    assert result.status == "ok" and result.has_more is True
    assert [paper.ids["pmid"] for paper in result.papers] == ["42", "41"]
    assert result.papers[0].title == "Wave detection with radar"
    assert result.papers[0].year == 2024
    assert result.papers[0].download_ref == "pmc:PMC1234"


def test_pubmed_skips_summary_when_there_are_no_ids(monkeypatch):
    def get(url, params):
        assert url.endswith("/esearch.fcgi")
        return {"esearchresult": {"count": "0", "idlist": []}}

    monkeypatch.setattr(pubmed._CLIENT, "get", get)
    result = pubmed.search_pubmed(SearchRequest(query="radar"), 4)
    assert result == ProviderResult(has_more=False)


def test_pubmed_keeps_valid_summaries_when_some_records_are_missing(monkeypatch):
    responses = iter((
        {"esearchresult": {"count": "2", "idlist": ["42", "41"]}},
        {"result": {"uids": ["42"], "42": SUMMARY}},
    ))
    monkeypatch.setattr(pubmed._CLIENT, "get", lambda *args: next(responses))
    result = pubmed.search_pubmed(SearchRequest(query="radar"), 4)
    assert result.status == "incomplete"
    assert len(result.papers) == 1 and result.has_more is None


@pytest.mark.parametrize(("error", "status"), [
    (HTTPError("https://example.org", 401, "unauthorized", {}, None), "auth_required"),
    (HTTPError("https://example.org", 429, "too many requests", {}, None), "rate_limited"),
    (URLError(TimeoutError()), "timeout"),
    (ValueError("invalid header with fixture-key"), "upstream_error"),
])
def test_json_api_errors_return_safe_status(monkeypatch, error, status):
    def request(*args, **kwargs):
        raise error

    monkeypatch.setattr(_http._opener, "open", request)
    with pytest.raises(_http.ProviderRequestError, match=f"^{status}$"):
        _http.JsonClient().get("https://example.org", {"api_key": "fixture"})


def test_cli_queries_all_three_sources_and_merges_their_results(monkeypatch, capsys):
    requested = []

    monkeypatch.setattr(arxiv, "_read_feed", lambda *_: b"""<feed xmlns="http://www.w3.org/2005/Atom"
        xmlns:arxiv="http://arxiv.org/schemas/atom" xmlns:o="http://a9.com/-/spec/opensearch/1.1/">
        <o:totalResults>2</o:totalResults>
        <entry><id>https://arxiv.org/abs/hep-th/9901001v2</id><title>Preprint</title>
            <arxiv:doi>10.5555/SHARED</arxiv:doi></entry>
        <entry><id>https://arxiv.org/abs/2401.00001</id><title>Second preprint</title></entry>
    </feed>""")

    def request(request, *, timeout):
        parts = urlsplit(request.full_url)
        params = parse_qs(parts.query)
        requested.append(parts.path)
        if parts.netloc == "api.openalex.org":
            assert params["search"] == ["wave detection"] and params["per-page"] == ["3"]
            payload = {"results": [WORK], "meta": {"count": 1}}
        elif parts.path.endswith("/esearch.fcgi"):
            assert params["term"] == ["wave detection"] and params["retmax"] == ["3"]
            payload = {"esearchresult": {"idlist": ["42"], "count": "1"}}
        else:
            assert parts.path.endswith("/esummary.fcgi") and params["id"] == ["42"]
            payload = {"result": {"42": SUMMARY}}
        return BytesIO(json.dumps(payload).encode())

    monkeypatch.setattr(_http._opener, "open", request)
    monkeypatch.setattr(_http, "sleep", lambda _: None)
    for variable in ("OPENALEX_API_KEY", "NCBI_API_KEY", "NCBI_EMAIL"):
        monkeypatch.delenv(variable, raising=False)

    assert main(["papers", "search", "--query", "wave detection", "--limit", "2"]) == 0
    response = json.loads(capsys.readouterr().out)
    assert response["status"] == "ok" and not response["limited"]
    assert sorted(requested) == ["/entrez/eutils/esearch.fcgi", "/entrez/eutils/esummary.fcgi", "/works"]
    assert len(response["papers"]) == 2
    assert response["papers"][0]["sources"] == ["arxiv", "openalex", "pubmed"]
    assert response["papers"][0]["ids"]["pmcid"] == "PMC1234"
