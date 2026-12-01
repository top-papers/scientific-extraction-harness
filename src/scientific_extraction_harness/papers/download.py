"""Save a selected open copy and its provenance in the local workspace."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from hashlib import sha256
from http.client import HTTPException
from http.cookiejar import CookieJar
import json
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
from threading import Lock
from time import monotonic
from typing import BinaryIO, Literal
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, quote, urlsplit
from urllib.request import HTTPCookieProcessor, HTTPRedirectHandler, Request, build_opener
import xml.etree.ElementTree as ET

from .contracts import normalize_doi
from .providers import openalex
from .providers._http import JsonClient, ProviderRequestError
from .providers.arxiv import parse_arxiv_id


DownloadStatus = Literal["downloaded", "cached", "unavailable", "rate_limited", "failed"]
_PMC_BUCKET = "https://pmc-oa-opendata.s3.amazonaws.com"
_PMC_ID = re.compile(r"(PMC[1-9][0-9]{0,15})(?:\.([1-9][0-9]{0,5}))?", re.IGNORECASE)
_OPENALEX_ID = re.compile(r"W[1-9][0-9]{0,19}", re.IGNORECASE)
_PMID = re.compile(r"[1-9][0-9]{0,14}")
_ACTAMED_HOSTS = {"actamedindones.org", "www.actamedindones.org"}
_ACTAMED_PDF = re.compile(r"/index\.php/ijim/article/download/[1-9][0-9]{0,10}/(?:pdf|[1-9][0-9]{0,10})")
_PLOS_FILE = re.compile(r"/plos[a-z]+/article/file")
_PLOS_DOI = re.compile(r"10\.1371/journal\.[a-z]+\.[0-9]+")
_NATURE_PDF = re.compile(r"/articles/[a-z0-9][a-z0-9-]{0,95}\.pdf")
_KCL_PDF = re.compile(r"/ws/files/[1-9][0-9]{0,15}/(?:[A-Za-z0-9_.()-]|%20){1,240}\.pdf")
_OXFORD_FILE = re.compile(r"/objects/uuid:[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}/files/m[a-f0-9]{32}")
_OPEN_LICENSE = re.compile(r"CC0|CC[- ]BY(?:[- ](?:SA|ND|NC(?:[- ](?:SA|ND))?))?")
_MAX_BYTES = 50 * 1024 * 1024
_CHUNK_SIZE = 64 * 1024
_PMC_CLIENT = JsonClient()
_DOWNLOAD_LOCK = Lock()


@dataclass(frozen=True)
class DownloadResult:
    ref: str
    status: DownloadStatus
    landing_url: str
    message: str
    path: str | None = None
    sha256: str | None = None

    def to_dict(self) -> dict[str, str | None]:
        return asdict(self)


@dataclass(frozen=True)
class _Copy:
    ref: str
    url: str
    license: str | None = None
    versioned: bool = True


class _Unavailable(Exception):
    pass


def _reference(ref: str) -> tuple[str, str, str]:
    kind, _, identifier = ref.strip().partition(":")
    if len(identifier) <= 64 and kind == "arxiv" and parse_arxiv_id(identifier) == identifier:
        return kind, identifier, f"https://arxiv.org/abs/{identifier}"
    if kind == "pmc" and (match := _PMC_ID.fullmatch(identifier)):
        return kind, identifier.upper(), f"https://pmc.ncbi.nlm.nih.gov/articles/{match[1].upper()}/"
    if kind == "openalex" and _OPENALEX_ID.fullmatch(identifier):
        return kind, identifier.upper(), f"https://openalex.org/{identifier.upper()}"
    if kind == "pmid" and _PMID.fullmatch(identifier):
        return kind, identifier, f"https://pubmed.ncbi.nlm.nih.gov/{identifier}/"
    if kind == "doi" and len(identifier) <= 256:
        doi = normalize_doi(identifier)
        if doi and not {".", ".."}.intersection(doi.split("/")):
            return kind, doi, f"https://doi.org/{quote(doi)}"
    raise ValueError("Укажите download_ref из поиска, например arxiv:…, pmc:…, doi:…, pmid:… или openalex:….")


def _pmc_versions(identifier: str) -> list[str]:
    if "." in identifier:
        return [identifier]
    payload = _PMC_CLIENT.get_bytes(_PMC_BUCKET + "/", {
        "list-type": "2", "prefix": f"{identifier}.", "delimiter": "/",
    }, headers={"Accept": "application/xml"})
    root = ET.fromstring(payload)
    if root.tag.rsplit("}", 1)[-1] != "ListBucketResult":
        raise ProviderRequestError("invalid_response")
    versions = set()
    for prefix in root.findall("{*}CommonPrefixes/{*}Prefix"):
        value = (prefix.text or "").rstrip("/")
        match = _PMC_ID.fullmatch(value)
        if match and match[1] == identifier and match[2]:
            versions.add(value)
    return sorted(versions, key=lambda version: int(version.rsplit(".", 1)[1]), reverse=True)


def _pmc_copy(identifier: str, deadline: float) -> _Copy:
    for version in _pmc_versions(identifier)[:5]:
        if monotonic() >= deadline:
            raise TimeoutError
        try:
            meta = _PMC_CLIENT.get(f"{_PMC_BUCKET}/metadata/{version}.json", {})
        except ProviderRequestError as error:
            if error.http_code == 404:
                continue
            raise
        license_code = meta.get("license_code")
        pdf = meta.get("pdf_url")
        expected_path = f"/{version}/{version}.pdf"
        if (
            meta.get("is_pmc_openaccess") is True
            and isinstance(license_code, str) and _OPEN_LICENSE.fullmatch(license_code.upper())
            and isinstance(pdf, str) and urlsplit(pdf).path == expected_path
        ):
            return _Copy(f"pmc:{version}", _PMC_BUCKET + expected_path, license_code)
    raise _Unavailable("PMC не предоставил PDF открытой версии с распознанной лицензией.")


def _repository_copy(kind: str, identifier: str, deadline: float) -> _Copy:
    if kind == "arxiv":
        return _Copy(
            f"arxiv:{identifier}", f"https://arxiv.org/pdf/{identifier}",
            versioned=re.search(r"v[1-9][0-9]*$", identifier) is not None,
        )
    return _pmc_copy(identifier, deadline)


def _publisher_pdf_identity(url: str) -> tuple[str, str] | None:
    try:
        target = urlsplit(url)
        if (
            target.scheme != "https" or target.port is not None
            or target.username is not None or target.password is not None or target.fragment
        ):
            return None
        if target.hostname in _ACTAMED_HOSTS and not target.query and _ACTAMED_PDF.fullmatch(target.path):
            return "actamed", target.path
        if not target.query:
            if target.hostname == "www.nature.com" and _NATURE_PDF.fullmatch(target.path):
                return "nature", target.path
            if target.hostname == "kclpure.kcl.ac.uk" and _KCL_PDF.fullmatch(target.path):
                return "kcl", target.path
            if target.hostname == "ora.ox.ac.uk" and _OXFORD_FILE.fullmatch(target.path):
                return "oxford", target.path
        if target.hostname == "journals.plos.org" and _PLOS_FILE.fullmatch(target.path):
            params = dict(parse_qsl(target.query, strict_parsing=True, max_num_fields=2))
            doi = params.get("id", "").removeprefix("info:doi/")
            if params.get("type") == "printable" and _PLOS_DOI.fullmatch(doi):
                return "plos", doi
    except ValueError:
        pass
    return None


class _PdfRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if identity := _publisher_pdf_identity(req.full_url):
            if identity == _publisher_pdf_identity(newurl):
                return super().redirect_request(req, fp, code, msg, headers, newurl)
            return None
        original = parse_arxiv_id(req.full_url)
        redirected = parse_arxiv_id(newurl)
        target = urlsplit(newurl)
        if (
            original and redirected and target.scheme == "https"
            and target.port is None and target.username is None and target.path.startswith("/pdf/")
            and not target.query and not target.fragment
        ):
            # A versioned URL may only resolve to that version; a bare ID may gain a version.
            if original == redirected or re.sub(r"v[1-9][0-9]*$", "", redirected) == original:
                return super().redirect_request(req, fp, code, msg, headers, newurl)
        return None


class _NatureRedirect(HTTPRedirectHandler):
    def __init__(self, pdf_url: str) -> None:
        self.pdf_url = pdf_url

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        try:
            origin = urlsplit(req.full_url)
            target = urlsplit(newurl)
            from_idp = origin.scheme == "https" and origin.netloc == "idp.nature.com"
            if newurl == self.pdf_url and from_idp and origin.path in {"/authorize", "/transit"}:
                return super().redirect_request(req, fp, code, msg, headers, newurl)
            if target.scheme != "https" or target.netloc != "idp.nature.com" or target.fragment:
                return None
            params = dict(parse_qsl(target.query, strict_parsing=True, max_num_fields=3))
        except ValueError:
            return None

        # The publisher can issue an anonymous browser cookie before returning the same public PDF.
        if target.path == "/authorize" and req.full_url == self.pdf_url:
            if params == {"response_type": "cookie", "client_id": "grover", "redirect_uri": self.pdf_url}:
                return super().redirect_request(req, fp, code, msg, headers, newurl)
        if target.path == "/transit" and from_idp and origin.path == "/authorize":
            if set(params) == {"code", "redirect_uri"} and params["redirect_uri"] == self.pdf_url:
                if 0 < len(params["code"]) <= 4096:
                    return super().redirect_request(req, fp, code, msg, headers, newurl)
        return None

_pdf_opener = build_opener(_PdfRedirect)


def _publisher_opener(url: str):
    identity = _publisher_pdf_identity(url)
    if identity and identity[0] == "nature":
        return build_opener(_NatureRedirect(url), HTTPCookieProcessor(CookieJar()))
    return _pdf_opener


def _output_directory(root: Path) -> Path:
    root = root.resolve()
    output = root / "data" / "raw" / "papers"
    if not output.resolve().is_relative_to(root):
        raise OSError("Paper storage is outside the workspace.")
    output.mkdir(parents=True, exist_ok=True)
    return output


def _cached_hash(pdf: Path, metadata: Path, copy: _Copy) -> str | None:
    if not copy.versioned or pdf.is_symlink() or metadata.is_symlink():
        return None
    try:
        if not pdf.is_file() or not metadata.is_file():
            return None
        if pdf.stat().st_size > _MAX_BYTES or metadata.stat().st_size > 64 * 1024:
            return None
        manifest = json.loads(metadata.read_text(encoding="utf-8"))
        if not isinstance(manifest, dict) or manifest.get("resolved_ref") != copy.ref:
            return None
        with pdf.open("rb") as file:
            first = file.read(_CHUNK_SIZE)
            if not first.lstrip().startswith(b"%PDF-"):
                return None
            digest = sha256(first)
            while chunk := file.read(_CHUNK_SIZE):
                digest.update(chunk)
        actual = digest.hexdigest()
        return actual if actual == manifest.get("sha256") else None
    except (OSError, ValueError, RecursionError):
        return None


def _stream_pdf(url: str, file: BinaryIO, deadline: float) -> str:
    time_left = deadline - monotonic()
    if time_left <= 0:
        raise TimeoutError
    deadline = min(deadline, monotonic() + 60)
    request = Request(url, headers={
        "Accept": "application/pdf",
        "User-Agent": "scientific-extraction-harness (https://github.com/top-papers/scientific-extraction-harness)",
    })
    digest = sha256()
    size = 0
    with _publisher_opener(url).open(request, timeout=min(10, time_left)) as response:
        length = response.headers.get("Content-Length")
        declared_size = int(length) if length and re.fullmatch(r"[0-9]{1,12}", length) else None
        if declared_size is not None and declared_size > _MAX_BYTES:
            raise _Unavailable("PDF превышает локальный лимит в 50 МиБ.")
        chunk = response.read(_CHUNK_SIZE)
        if response.headers.get_content_type() == "text/html" or not chunk.lstrip().startswith(b"%PDF-"):
            raise _Unavailable("Источник не вернул PDF. Откройте страницу статьи вручную.")
        while chunk:
            if monotonic() > deadline:
                raise TimeoutError
            size += len(chunk)
            if size > _MAX_BYTES:
                raise _Unavailable("PDF превышает локальный лимит в 50 МиБ.")
            digest.update(chunk)
            file.write(chunk)
            chunk = response.read(_CHUNK_SIZE)
        if declared_size is not None and size != declared_size:
            raise OSError("Incomplete PDF transfer.")
    return digest.hexdigest()


def _save_copy(copy: _Copy, ref: str, root: Path, output: Path, deadline: float) -> tuple[str, str, bool]:
    stem = copy.ref.replace(":", "-").replace("/", "_")
    pdf = output / f"{stem}.pdf"
    metadata = output / f"{stem}.json"
    path = pdf.relative_to(root.resolve()).as_posix()
    if digest := _cached_hash(pdf, metadata, copy):
        return path, digest, True

    temporary = []
    try:
        with NamedTemporaryFile(dir=output, suffix=".part", delete=False) as file:
            part = Path(file.name)
            temporary.append(part)
            digest = _stream_pdf(copy.url, file, deadline)
        info = {
            "requested_ref": ref,
            "resolved_ref": copy.ref,
            "url": copy.url,
            "license": copy.license,
            "downloaded_at": datetime.now(timezone.utc).isoformat(),
            "sha256": digest,
        }
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=output, suffix=".part", delete=False) as file:
            manifest = Path(file.name)
            temporary.append(manifest)
            json.dump(info, file, ensure_ascii=False, indent=2)
            file.write("\n")
        part.replace(pdf)
        manifest.replace(metadata)
    finally:
        for file in temporary:
            file.unlink(missing_ok=True)
    return path, digest, False


def _attempt(
    candidate: str | _Copy, ref: str, landing: str, root: Path, output: Path, deadline: float,
) -> DownloadResult:
    try:
        if monotonic() >= deadline:
            raise TimeoutError
        if isinstance(candidate, str):
            kind, identifier, _ = _reference(candidate)
            copy = _repository_copy(kind, identifier, deadline)
        else:
            copy = candidate
        path, digest, cached = _save_copy(copy, ref, root, output, deadline)
    except _Unavailable as error:
        return DownloadResult(ref, "unavailable", landing, str(error))
    except ProviderRequestError as error:
        return _lookup_failure(error, ref, landing)
    except HTTPError as error:
        error.close()
        if error.code == 429:
            return DownloadResult(ref, "rate_limited", landing, "Источник ограничил частоту запросов.")
        if error.code in {401, 403, 404, 410}:
            return DownloadResult(ref, "unavailable", landing, "Источник не предоставил открытый PDF.")
        return DownloadResult(ref, "failed", landing, "Ошибка ответа при загрузке PDF.")
    except TimeoutError:
        return DownloadResult(ref, "failed", landing, "Истекло время ожидания загрузки PDF.")
    except URLError as error:
        if isinstance(error.reason, TimeoutError):
            return DownloadResult(ref, "failed", landing, "Источник не ответил вовремя.")
        return DownloadResult(ref, "failed", landing, "Не удалось соединиться с источником.")
    except (HTTPException, OSError, ET.ParseError, ValueError):
        return DownloadResult(ref, "failed", landing, "Не удалось загрузить и сохранить PDF.")
    status = "cached" if cached else "downloaded"
    message = "Та же версия PDF уже сохранена." if cached else "PDF сохранён локально."
    return DownloadResult(ref, status, landing, message, path, digest)


def _lookup_failure(error: ProviderRequestError, ref: str, landing: str) -> DownloadResult:
    if error.http_code == 404:
        return DownloadResult(ref, "unavailable", landing, "Открытая копия не найдена.")
    if error.status == "rate_limited":
        return DownloadResult(ref, "rate_limited", landing, "Источник ограничил частоту запросов.")
    if error.status == "auth_required":
        return DownloadResult(ref, "failed", landing, "Источник требует действующий ключ API.")
    if error.status == "timeout":
        return DownloadResult(ref, "failed", landing, "Источник не ответил вовремя.")
    return DownloadResult(ref, "failed", landing, "Не удалось получить сведения об открытой копии.")


def _candidates(matches: openalex.DownloadCopies, tried: str | None) -> list[str | _Copy]:
    candidates: list[str | _Copy] = []
    for candidate in matches.refs:
        if candidate != tried:
            candidates.append(candidate)
    if matches.work_id:
        for pdf in matches.pdfs:
            if _publisher_pdf_identity(pdf.url):
                candidates.append(_Copy(f"openalex:{matches.work_id}", pdf.url, pdf.license, versioned=False))
    return candidates[:5]


def _download(
    kind: str, identifier: str, ref: str, landing: str, root: Path, output: Path,
) -> DownloadResult:
    deadline = monotonic() + 80
    tried = None
    failures = []
    if kind in {"arxiv", "pmc"}:
        tried = ref
        result = _attempt(ref, ref, landing, root, output, deadline)
        if result.path:
            return result
        failures.append(result)

    if monotonic() < deadline:
        lookup = identifier if kind == "openalex" else f"{'pmcid' if kind == 'pmc' else kind}:{identifier}"
        try:
            matches = openalex.download_copies(lookup)
        except ProviderRequestError as error:
            failures.append(_lookup_failure(error, ref, landing))
        else:
            for candidate in _candidates(matches, tried):
                result = _attempt(candidate, ref, landing, root, output, deadline)
                if result.path:
                    return result
                failures.append(result)

    if failures:
        return next((result for result in failures if result.status == "rate_limited"), failures[0])
    return DownloadResult(ref, "unavailable", landing, "Открытый PDF на поддерживаемой площадке не найден.")


def download_paper(reference: str, root: Path) -> DownloadResult:
    kind, identifier, landing = _reference(reference)
    ref = f"{kind}:{identifier}"
    try:
        output = _output_directory(root)
    except OSError:
        return DownloadResult(ref, "failed", landing, "Не удалось подготовить локальный каталог PDF.")
    with _DOWNLOAD_LOCK:
        return _download(kind, identifier, ref, landing, root, output)
