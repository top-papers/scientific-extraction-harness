from io import BytesIO
import json
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit

import pytest

from scientific_extraction_harness.cli import main
from scientific_extraction_harness.papers.contracts import Paper, ProviderResult, SearchRequest
from scientific_extraction_harness.papers.providers import arxiv
from scientific_extraction_harness.papers.search import search_papers


ENTRY = """
  <entry>
    <id>http://arxiv.org/abs/{arxiv_id}</id>
    <title>Test title\n     with a second line</title>
    <published>1999-01-08T00:00:00Z</published>
    <author><name>Example Author</name></author>
    {extra}
  </entry>
"""


def feed(*entries: str, total: int) -> bytes:
    return f"""
      <feed xmlns="http://www.w3.org/2005/Atom"
            xmlns:opensearch="http://a9.com/-/spec/opensearch/1.1/"
            xmlns:arxiv="http://arxiv.org/schemas/atom">
        <opensearch:totalResults>{total}</opensearch:totalResults>
        {''.join(entries)}
      </feed>
    """.encode()


def test_cli_search_requests_atom_and_limits_unique_results(monkeypatch, capsys):
    def urlopen(request, *, timeout):
        url = urlsplit(request.full_url)
        assert url.scheme == "https" and url.netloc == "export.arxiv.org"
        assert url.path == "/api/query" and timeout == 10
        assert parse_qs(url.query) == {
            "search_query": ['all:"Doppler radar" AND all:"respiration"'],
            "start": ["0"], "max_results": ["2"], "sortBy": ["relevance"],
            "sortOrder": ["descending"],
        }
        return BytesIO(feed(
            ENTRY.format(arxiv_id="hep-th/9901001v2", extra="<arxiv:doi>10.5555/EXAMPLE</arxiv:doi>"),
            ENTRY.format(arxiv_id="2601.99999v1", extra=""),
            total=8,
        ))

    monkeypatch.setattr(arxiv, "_last_request_started", None)
    monkeypatch.setattr(arxiv, "urlopen", urlopen)
    assert main([
        "papers", "search", "--keyword", "Doppler radar", "--keyword", "respiration",
        "--limit", "1", "--sources", "arxiv",
    ]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "ok" and result["limited"] is True
    assert result["sources"] == {"arxiv": {"status": "ok", "fetched": 2, "has_more": True}}
    assert result["papers"] == [{
        "id": "doi:10.5555/example",
        "title": "Test title with a second line",
        "authors": ["Example Author"],
        "year": 1999,
        "ids": {"doi": "10.5555/example", "arxiv": "hep-th/9901001"},
        "sources": ["arxiv"],
        "landing_url": "https://arxiv.org/abs/hep-th/9901001v2",
        "download_ref": "arxiv:hep-th/9901001v2",
    }]


def test_cli_distinguishes_empty_search_from_a_bad_response(monkeypatch, capsys):
    def empty(expression, limit):
        assert expression == 'all:"gravitational" AND all:"waves"'
        return feed(total=0)

    monkeypatch.setattr(arxiv, "_read_feed", empty)
    args = ["papers", "search", "--query", "gravitational waves", "--sources", "arxiv"]
    assert main(args) == 0
    empty_result = json.loads(capsys.readouterr().out)
    assert empty_result["status"] == "ok"
    assert empty_result["papers"] == []
    assert empty_result["sources"]["arxiv"]["has_more"] is False

    monkeypatch.setattr(arxiv, "_read_feed", lambda *_: b"<html>Error</html>")
    assert main(args) == 1
    failure = json.loads(capsys.readouterr().out)
    assert failure["status"] == "failed"
    assert failure["sources"]["arxiv"]["status"] == "invalid_response"


@pytest.mark.parametrize("option,value", [("--limit", "51"), ("--sources", "crossref"), ("--sources", "arxiv,")])
def test_cli_rejects_invalid_inputs_before_request(monkeypatch, option, value):
    monkeypatch.setattr(arxiv, "_read_feed", lambda *_: pytest.fail("unexpected API request"))
    assert main(["papers", "search", "--query", "gravitational waves", option, value]) == 2


@pytest.mark.parametrize("error,status", [
    (HTTPError("https://example.org", 429, "too many requests", {}, None), "rate_limited"),
    (HTTPError("https://example.org", 503, "unavailable", {}, None), "upstream_error"),
    (URLError(TimeoutError()), "timeout"),
])
def test_arxiv_maps_request_errors(monkeypatch, error, status):
    def fail(*_):
        raise error

    monkeypatch.setattr(arxiv, "_read_feed", fail)
    assert arxiv.search_arxiv(SearchRequest(query="radar"), 2).status == status


def test_arxiv_reports_incomplete_feed_and_keeps_valid_entries():
    payload = feed(
        ENTRY.format(arxiv_id="2601.99999v1", extra=""),
        ENTRY.format(arxiv_id="invalid", extra=""),
        total=2,
    )
    result = arxiv._parse_feed(payload, 2)
    assert result.status == "incomplete" and result.has_more is None
    assert [paper.id for paper in result.papers] == ["arxiv:2601.99999"]


def test_arxiv_waits_between_requests(monkeypatch):
    ticks = iter((10.0, 11.0, 13.0))
    sleeps = []
    monkeypatch.setattr(arxiv, "_last_request_started", None)
    monkeypatch.setattr(arxiv.time, "monotonic", lambda: next(ticks))
    monkeypatch.setattr(arxiv.time, "sleep", sleeps.append)
    monkeypatch.setattr(arxiv, "urlopen", lambda *_args, **_kwargs: BytesIO(feed(total=0)))
    arxiv._read_feed('all:"radar"', 2)
    arxiv._read_feed('all:"waves"', 2)
    assert sleeps == [2.0]


def provider(*papers, status="ok"):
    return lambda _, limit: ProviderResult(status=status, papers=papers[:limit], has_more=False)


def test_combined_search_merges_doi_and_preserves_provider_order_and_status():
    arxiv_papers = (
        Paper("Shared", {"arxiv": "2601.00001v1", "doi": "https://doi.org/10.5555/ONE"}),
        Paper("arXiv second", {"arxiv": "2601.00002"}),
        Paper("arXiv third", {"arxiv": "2601.00003"}),
    )
    openalex_papers = (
        Paper("Same publication", {"openalex": "W1", "doi": "10.5555/one"}, authors=("Author",)),
        Paper("OpenAlex second", {"openalex": "W2"}),
    )
    request = SearchRequest(query="radar", limit=2)
    result = search_papers(request, {
        "openalex": provider(*openalex_papers),
        "pubmed": provider(status="timeout"),
        "arxiv": provider(*arxiv_papers),
    })
    assert result.status == "partial" and result.limited
    assert [paper.id for paper in result.papers] == ["doi:10.5555/one", "openalex:W2"]
    assert result.papers[0].sources == ("arxiv", "openalex")
    assert result.papers[0].authors == ("Author",)
    assert result.papers[0].ids == {"arxiv": "2601.00001", "doi": "10.5555/one", "openalex": "W1"}
    assert result.sources["pubmed"].status == "timeout"


def test_combined_search_joins_overlapping_ids_without_merging_distinct_dois():
    request = SearchRequest(query="radar", limit=5)
    result = search_papers(request, {
        "arxiv": provider(Paper("First", {"arxiv": "2601.00001"})),
        "openalex": provider(
            Paper("First indexed", {"openalex": "W1"}),
            Paper("Related version", {"openalex": "W2", "doi": "10.5555/other"}),
        ),
        "pubmed": provider(
            Paper("First journal", {"doi": "10.5555/one", "arxiv": "2601.00001", "openalex": "W1"}),
            Paper("Separate version", {"doi": "10.5555/other", "arxiv": "2601.00001", "openalex": "W2"}),
        ),
    })
    assert [paper.id for paper in result.papers] == ["doi:10.5555/one", "doi:10.5555/other"]
    assert result.papers[0].sources == ("arxiv", "openalex", "pubmed")


def test_search_offers_identifier_lookup_when_provider_has_no_download_ref():
    result = search_papers(SearchRequest(query="radar"), {"pubmed": provider(
        Paper("DOI available", {"doi": "10.5555/example", "pmid": "4"}),
        Paper("PMID only", {"pmid": "5"}),
    )})
    assert [paper.download_ref for paper in result.papers] == ["doi:10.5555/example", "pmid:5"]


def test_search_prefers_concrete_repository_over_openalex_lookup():
    result = search_papers(SearchRequest(query="radar"), {
        "openalex": provider(Paper("Indexed work", {"doi": "10.5555/shared", "openalex": "W1"},
            download_ref="openalex:W1")),
        "pubmed": provider(Paper("Same work", {"doi": "10.5555/shared", "pmid": "2", "pmcid": "PMC3"},
            download_ref="pmc:PMC3")),
    })
    assert len(result.papers) == 1
    assert result.papers[0].download_ref == "pmc:PMC3"
