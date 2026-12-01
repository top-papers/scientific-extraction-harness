"""Shared contracts for publication search and individual sources."""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Literal


SOURCE_ORDER = ("arxiv", "openalex", "pubmed")
DEFAULT_LIMIT = 20
MAX_LIMIT = 50
SourceStatus = Literal[
    "ok", "incomplete", "rate_limited", "timeout", "auth_required",
    "upstream_error", "invalid_response",
]
SearchStatus = Literal["ok", "partial", "failed"]


def _search_text(value: str, max_length: int, label: str) -> str:
    normalized = " ".join(value.split())
    if len(normalized) > max_length or not any(char.isalnum() for char in normalized):
        raise ValueError(f"{label}: нужен текст длиной от 1 до {max_length} символов")
    return normalized


def normalize_doi(value: str) -> str | None:
    doi = re.sub(r"^(?:doi:\s*|https?://(?:dx\.)?doi\.org/)", "", value.strip(), flags=re.IGNORECASE)
    return doi.lower() if re.fullmatch(r"10\.\d{4,9}/\S+", doi) else None


@dataclass(frozen=True)
class SearchRequest:
    query: str | None = None
    keywords: tuple[str, ...] = ()
    sources: tuple[str, ...] | None = None
    limit: int = DEFAULT_LIMIT

    def __post_init__(self) -> None:
        has_query = self.query is not None
        if has_query == bool(self.keywords):
            raise ValueError("укажите либо поисковую фразу, либо ключевые слова")
        if self.query is not None:
            object.__setattr__(self, "query", _search_text(self.query, 500, "поисковая фраза"))
        if len(self.keywords) > 8:
            raise ValueError("можно указать до восьми ключевых слов или фраз")
        keywords = tuple(_search_text(keyword, 64, "ключевое слово") for keyword in self.keywords)
        object.__setattr__(self, "keywords", keywords)
        if self.sources is not None and (not self.sources or any(not source for source in self.sources)):
            raise ValueError("укажите хотя бы один источник без пустых имён")
        if type(self.limit) is not int or not 1 <= self.limit <= MAX_LIMIT:
            raise ValueError(f"лимит должен быть целым числом от 1 до {MAX_LIMIT}")


@dataclass(frozen=True)
class Paper:
    title: str
    ids: dict[str, str]
    authors: tuple[str, ...] = ()
    year: int | None = None
    sources: tuple[str, ...] = ()
    landing_url: str | None = None
    download_ref: str | None = None

    def __post_init__(self) -> None:
        ids = {name: value.strip() for name, value in self.ids.items() if value.strip()}
        doi = normalize_doi(ids.pop("doi", ""))
        if doi:
            ids["doi"] = doi
        if "arxiv" in ids:
            ids["arxiv"] = re.sub(r"v[1-9][0-9]*$", "", ids["arxiv"])
        if not any(ids.get(name) for name in ("doi", "pmid", "arxiv", "openalex", "pmcid")):
            raise ValueError("publication must have a stable identifier")
        object.__setattr__(self, "ids", ids)

    @property
    def id(self) -> str:
        for name in ("doi", "pmid", "arxiv", "openalex", "pmcid"):
            if name in self.ids:
                prefix = "pmc" if name == "pmcid" else name
                return f"{prefix}:{self.ids[name]}"
        raise ValueError("publication must have a stable identifier")

    def to_dict(self) -> dict[str, object]:
        return {
            "id": self.id,
            "title": self.title,
            "authors": list(self.authors),
            "year": self.year,
            "ids": dict(self.ids),
            "sources": list(self.sources),
            "landing_url": self.landing_url,
            "download_ref": self.download_ref,
        }


@dataclass(frozen=True)
class ProviderResult:
    status: SourceStatus = "ok"
    papers: tuple[Paper, ...] = ()
    has_more: bool | None = None

    def to_dict(self) -> dict[str, object]:
        return {"status": self.status, "fetched": len(self.papers), "has_more": self.has_more}


@dataclass(frozen=True)
class SearchResult:
    request: SearchRequest
    status: SearchStatus
    sources: dict[str, ProviderResult]
    papers: tuple[Paper, ...]
    limited: bool

    def to_dict(self) -> dict[str, object]:
        query = {"query": self.request.query} if self.request.query is not None else {
            "keywords": list(self.request.keywords),
        }
        return {
            **query,
            "status": self.status,
            "limit": self.request.limit,
            "limited": self.limited,
            "sources": {name: report.to_dict() for name, report in self.sources.items()},
            "papers": [paper.to_dict() for paper in self.papers],
        }
