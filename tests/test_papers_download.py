from email.message import Message
from hashlib import sha256
from io import BytesIO
import json
from urllib.error import HTTPError

import pytest

from scientific_extraction_harness.cli import main
from scientific_extraction_harness.papers import download


PDF = b"%PDF-1.4\nsample document\n%%EOF\n"


@pytest.fixture
def no_openalex(monkeypatch):
    monkeypatch.setattr(download.openalex, "download_copies", lambda _lookup: download.openalex.DownloadCopies())


class Response(BytesIO):
    def __init__(self, content, content_type="application/pdf", size=None):
        super().__init__(content)
        self.headers = Message()
        self.headers["Content-Type"] = content_type
        self.headers["Content-Length"] = str(len(content) if size is None else size)


def test_cli_saves_versioned_arxiv_pdf_and_reuses_valid_cache(tmp_path, monkeypatch, capsys):
    requests = []

    def fetch(request, *, timeout):
        requests.append(request.full_url)
        return Response(PDF)

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(download._pdf_opener, "open", fetch)
    args = ["papers", "download", "--ref", "arxiv:hep-th/9901001v2"]
    assert main(args) == 0
    result = json.loads(capsys.readouterr().out)
    pdf = tmp_path / result["path"]
    assert result["status"] == "downloaded"
    assert result["sha256"] == sha256(PDF).hexdigest()
    assert pdf.read_bytes() == PDF
    metadata = json.loads(pdf.with_suffix(".json").read_text())
    assert metadata["sha256"] == result["sha256"]
    assert metadata["resolved_ref"] == "arxiv:hep-th/9901001v2"
    assert requests == ["https://arxiv.org/pdf/hep-th/9901001v2"]

    assert main(args) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "cached"
    assert len(requests) == 1

    pdf.write_bytes(b"corrupted")
    assert main(args) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "downloaded"
    assert pdf.read_bytes() == PDF


def test_pmc_uses_open_licensed_version_from_official_bucket(tmp_path, monkeypatch):
    metadata_requested = []
    calls = []

    def listing(url, params, *, headers):
        assert url == download._PMC_BUCKET + "/" and params["prefix"] == "PMC123."
        return b"""<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">
          <CommonPrefixes><Prefix>PMC123.1/</Prefix></CommonPrefixes>
          <CommonPrefixes><Prefix>PMC123.2/</Prefix></CommonPrefixes>
          <CommonPrefixes><Prefix>PMC1234.1/</Prefix></CommonPrefixes>
        </ListBucketResult>"""

    def metadata(url, _params):
        metadata_requested.append(url)
        if url.endswith("/PMC123.2.json"):
            return {"is_pmc_openaccess": False, "license_code": "TDM"}
        return {
            "is_pmc_openaccess": True, "license_code": "CC BY-NC",
            "pdf_url": "s3://pmc-oa-opendata/PMC123.1/PMC123.1.pdf?md5=fixture",
        }

    def fetch(request, **_kwargs):
        calls.append(request.full_url)
        return Response(PDF)

    monkeypatch.setattr(download._PMC_CLIENT, "get_bytes", listing)
    monkeypatch.setattr(download._PMC_CLIENT, "get", metadata)
    monkeypatch.setattr(download._pdf_opener, "open", fetch)
    result = download.download_paper("pmc:PMC123", tmp_path)
    assert metadata_requested == [
        download._PMC_BUCKET + "/metadata/PMC123.2.json",
        download._PMC_BUCKET + "/metadata/PMC123.1.json",
    ]
    assert result.status == "downloaded" and result.path is not None
    assert result.path.endswith("pmc-PMC123.1.pdf")
    assert calls == [download._PMC_BUCKET + "/PMC123.1/PMC123.1.pdf"]
    assert json.loads((tmp_path / result.path).with_suffix(".json").read_text())["license"] == "CC BY-NC"


def test_openalex_finds_selected_repository_copy(tmp_path, monkeypatch):
    def lookup(url, params, *, headers):
        assert url == "https://api.openalex.org/works/W123"
        return {"best_oa_location": {"is_oa": True, "landing_page_url": "https://arxiv.org/abs/1607.04202v1"}}

    monkeypatch.setattr(download.openalex._CLIENT, "get", lookup)
    monkeypatch.setattr(download._pdf_opener, "open", lambda *args, **kwargs: Response(PDF))
    result = download.download_paper("openalex:W123", tmp_path)
    assert result.status == "downloaded"
    assert result.ref == "openalex:W123" and result.landing_url == "https://openalex.org/W123"
    assert result.path == "data/raw/papers/arxiv-1607.04202v1.pdf"


@pytest.mark.parametrize("status", [404, 429])
def test_upstream_failure_preserves_article_link(tmp_path, monkeypatch, no_openalex, status):
    def fail(request, **_kwargs):
        raise HTTPError(request.full_url, status, "fixture", {}, None)

    monkeypatch.setattr(download._pdf_opener, "open", fail)
    result = download.download_paper("arxiv:1607.04202v1", tmp_path)
    assert result.status == ("rate_limited" if status == 429 else "unavailable")
    assert result.landing_url == "https://arxiv.org/abs/1607.04202v1"
    assert not list((tmp_path / "data/raw/papers").iterdir())


@pytest.mark.parametrize(("response", "status"), [
    (Response(b"<!DOCTYPE html>", "text/html"), "unavailable"),
    (Response(PDF, size=len(PDF) + 10), "failed"),
    (Response(PDF, size=51 * 1024 * 1024), "unavailable"),
])
def test_rejects_non_pdf_and_incomplete_or_oversized_download(tmp_path, monkeypatch, no_openalex, response, status):
    monkeypatch.setattr(download._pdf_opener, "open", lambda *args, **kwargs: response)
    result = download.download_paper("arxiv:1607.04202v1", tmp_path)
    assert result.status == status
    assert not list((tmp_path / "data/raw/papers").iterdir())


def test_rejects_arbitrary_urls_and_storage_outside_workspace(tmp_path, monkeypatch):
    with pytest.raises(ValueError):
        download.download_paper("arxiv:https://arxiv.org/pdf/1607.04202v1", tmp_path)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "data").symlink_to(tmp_path, target_is_directory=True)
    monkeypatch.setattr(download._pdf_opener, "open", lambda *args, **kwargs: pytest.fail("unexpected request"))
    result = download.download_paper("arxiv:1607.04202v1", workspace)
    assert result.status == "failed"
    assert not (tmp_path / "raw").exists()


ACTAMED_PDF = "https://actamedindones.org/index.php/ijim/article/download/979/pdf"


@pytest.mark.parametrize(("ref", "lookup_path"), [
    ("pmid:34251351", "/works/pmid:34251351"),
    ("doi:10.5555/demo", "/works/doi:10.5555/demo"),
])
def test_resolves_open_publisher_pdf_by_identifier(tmp_path, monkeypatch, ref, lookup_path):
    def lookup(url, params, *, headers):
        assert url == "https://api.openalex.org" + lookup_path
        return {
            "id": "https://openalex.org/W3181097953",
            "best_oa_location": {"is_oa": True, "pdf_url": ACTAMED_PDF, "license": "cc-by-nc"},
            "locations": [{"is_oa": True, "pdf_url": "https://www.gbv.de/dms/bowker/toc/book.pdf"}],
        }

    def fetch(request, **_kwargs):
        assert request.full_url == ACTAMED_PDF
        return Response(PDF)

    monkeypatch.setattr(download.openalex._CLIENT, "get", lookup)
    monkeypatch.setattr(download._pdf_opener, "open", fetch)
    result = download.download_paper(ref, tmp_path)
    assert result.status == "downloaded"
    assert result.path == "data/raw/papers/openalex-W3181097953.pdf"
    metadata = json.loads((tmp_path / result.path).with_suffix(".json").read_text())
    assert metadata["requested_ref"] == ref
    assert metadata["url"] == ACTAMED_PDF and metadata["license"] == "cc-by-nc"


def test_retries_another_open_copy_when_arxiv_is_unavailable(tmp_path, monkeypatch):
    attempts = []

    def lookup(url, params, *, headers):
        assert url == "https://api.openalex.org/works/arxiv:1607.04202v1"
        return {
            "id": "https://openalex.org/W12",
            "ids": {"arxiv": "1607.04202v1"},
            "locations": [{"is_oa": True, "pdf_url": ACTAMED_PDF}],
        }

    def fetch(request, **_kwargs):
        attempts.append(request.full_url)
        if request.full_url.startswith("https://arxiv.org/"):
            raise HTTPError(request.full_url, 429, "fixture", {}, None)
        assert request.full_url == ACTAMED_PDF
        return Response(PDF)

    monkeypatch.setattr(download.openalex._CLIENT, "get", lookup)
    monkeypatch.setattr(download._pdf_opener, "open", fetch)
    result = download.download_paper("arxiv:1607.04202v1", tmp_path)
    assert result.status == "downloaded"
    assert attempts == ["https://arxiv.org/pdf/1607.04202v1", ACTAMED_PDF]


def test_catalog_hints_do_not_allow_unverified_hosts_or_closed_files(tmp_path, monkeypatch):
    monkeypatch.setattr(download.openalex._CLIENT, "get", lambda *args, **kwargs: {
        "id": "https://openalex.org/W123",
        "locations": [
            {"is_oa": True, "pdf_url": "https://www.gbv.de/dms/bowker/toc/book.pdf"},
            {"is_oa": True, "pdf_url": ACTAMED_PDF + "?redirect=example.org"},
            {"is_oa": True, "pdf_url": ACTAMED_PDF.replace("https://", "http://")},
            {"is_oa": True, "pdf_url": ACTAMED_PDF.replace(".org", ".org.example.org")},
            {"is_oa": False, "pdf_url": ACTAMED_PDF},
        ],
    })
    monkeypatch.setattr(download._pdf_opener, "open", lambda *args, **kwargs: pytest.fail("unexpected request"))
    result = download.download_paper("openalex:W123", tmp_path)
    assert result.status == "unavailable"
    assert not list((tmp_path / "data/raw/papers").iterdir())


def test_plos_only_accepts_article_pdf_query_and_same_article_redirect():
    url = "https://journals.plos.org/ploscompbiol/article/file?id=10.1371/journal.pcbi.1004961&type=printable"
    assert download._publisher_pdf_identity(url) == ("plos", "10.1371/journal.pcbi.1004961")
    assert download._publisher_pdf_identity(url.replace("printable", "supplement")) is None
    assert download._publisher_pdf_identity(url + "&redirect=https://example.org") is None
    assert download._publisher_pdf_identity(url.replace("/file?", "/other?")) is None
    request = download._PdfRedirect().redirect_request(
        download.Request(url), None, 303, "fixture", {},
        url.replace("1004961", "1004962"),
    )
    assert request is None


def test_resolves_pmc_from_catalog_pdf_link():
    work = {
        "locations": [{
            "is_oa": True, "landing_page_url": "https://doi.org/10.5555/sample",
            "pdf_url": "https://pmc.ncbi.nlm.nih.gov/articles/PMC1234/pdf/article.pdf",
        }],
    }
    assert download.openalex._repository_ids(work, {}) == ("", "PMC1234")


def test_nature_redirect_permits_anonymous_cookie_only_for_same_pdf():
    from urllib.parse import urlencode

    pdf = "https://www.nature.com/articles/s41586-019-1129-z.pdf"
    auth = "https://idp.nature.com/authorize?" + urlencode({
        "response_type": "cookie", "client_id": "grover", "redirect_uri": pdf,
    })
    redirect = download._NatureRedirect(pdf)
    to_auth = redirect.redirect_request(download.Request(pdf), None, 303, "fixture", {}, auth)
    assert to_auth and to_auth.full_url == auth
    transit = "https://idp.nature.com/transit?" + urlencode({"code": "fixture", "redirect_uri": pdf})
    to_transit = redirect.redirect_request(to_auth, None, 302, "fixture", {}, transit)
    assert to_transit and to_transit.full_url == transit
    to_pdf = redirect.redirect_request(to_transit, None, 302, "fixture", {}, pdf)
    assert to_pdf and to_pdf.full_url == pdf
    assert redirect.redirect_request(to_auth, None, 302, "fixture", {}, transit.replace("1129", "1130")) is None
    assert redirect.redirect_request(download.Request(pdf), None, 302, "fixture", {}, transit) is None
    assert redirect.redirect_request(to_auth, None, 302, "fixture", {}, pdf.replace("1129", "1130")) is None
    assert redirect.redirect_request(
        download.Request(pdf), None, 303, "fixture", {}, auth.replace("1129", "1130"),
    ) is None
    assert redirect.redirect_request(download.Request(pdf), None, 303, "fixture", {}, auth + "&code=fixture") is None


@pytest.mark.parametrize(("url", "origin"), [
    ("https://kclpure.kcl.ac.uk/ws/files/56759636/accepted_article.pdf", "kcl"),
    ("https://ora.ox.ac.uk/objects/uuid:ec024820-f022-4d09-aec8-1d945c878afe/files/m258d63cbccc4b613742308cbfcaca822", "oxford"),
])
def test_university_allowlist_checks_full_pdf_path(url, origin):
    assert download._publisher_pdf_identity(url)[0] == origin
    assert download._publisher_pdf_identity(url + "?url=https://localhost") is None
    assert download._publisher_pdf_identity(url.replace("/files/", "/files/../")) is None
