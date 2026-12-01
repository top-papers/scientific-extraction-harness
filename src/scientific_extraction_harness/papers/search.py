"""Search enabled sources and assemble a bounded, reproducible list."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

from .contracts import SOURCE_ORDER, Paper, ProviderResult, SearchRequest, SearchResult, SearchStatus
from .providers.arxiv import search_arxiv
from .providers.openalex import search_openalex
from .providers.pubmed import search_pubmed


Provider = Callable[[SearchRequest, int], ProviderResult]
_PROVIDERS: dict[str, Provider] = {
    "arxiv": search_arxiv,
    "openalex": search_openalex,
    "pubmed": search_pubmed,
}


def available_sources() -> tuple[str, ...]:
    return tuple(name for name in SOURCE_ORDER if name in _PROVIDERS)


@dataclass(eq=False)
class _Group:
    indices: list[int]
    ids: set[tuple[str, str]]
    doi: str | None


def _group_papers(records: list[tuple[str, Paper]]) -> list[_Group]:
    groups: list[_Group] = []
    for index, (_, paper) in enumerate(records):
        ids = set(paper.ids.items())
        doi = paper.ids.get("doi")
        matches = [
            group for group in groups
            if ids & group.ids and (not doi or not group.doi or doi == group.doi)
        ]
        known_dois = {group.doi for group in matches if group.doi}
        if not matches or len(known_dois) > 1:
            groups.append(_Group([index], ids, doi))
            continue

        first = matches[0]
        first.indices.append(index)
        first.ids.update(ids)
        first.doi = doi or next(iter(known_dois), None)
        for other in matches[1:]:
            first.indices.extend(other.indices)
            first.ids.update(other.ids)
            groups.remove(other)
    return groups


def _download_reference(refs: list[str], ids: dict[str, str]) -> str | None:
    for ref in refs:
        if ref.startswith(("arxiv:", "pmc:")):
            return ref
    if doi := ids.get("doi"):
        return f"doi:{doi}"
    if pmid := ids.get("pmid"):
        return f"pmid:{pmid}"
    if w_id := ids.get("openalex"):
        return f"openalex:{w_id}"
    return refs[0] if refs else None


def _merge_group(group: _Group, records: list[tuple[str, Paper]]) -> Paper:
    sources: list[str] = []
    ids: dict[str, str] = {}
    title = ""
    authors: tuple[str, ...] = ()
    year = None
    landing_url = None
    refs: list[str] = []
    for index in sorted(group.indices):
        source, paper = records[index]
        if source not in sources:
            sources.append(source)
        for name, value in paper.ids.items():
            ids.setdefault(name, value)
        title = title or paper.title
        authors = authors or paper.authors
        year = year or paper.year
        landing_url = landing_url or paper.landing_url
        if paper.download_ref:
            refs.append(paper.download_ref)
    download_ref = _download_reference(refs, ids)
    return Paper(title, ids, authors, year, tuple(sources), landing_url, download_ref)


def _rank_papers(
    sources: dict[str, ProviderResult], limit: int,
) -> tuple[tuple[Paper, ...], bool]:
    records = [(source, paper) for source, result in sources.items() for paper in result.papers]
    groups = _group_papers(records)
    group_by_index = {index: group for group in groups for index in group.indices}
    rankings: dict[str, list[_Group]] = {source: [] for source in sources}
    for index, (source, _) in enumerate(records):
        rankings[source].append(group_by_index[index])

    queues = [iter(ranking) for ranking in rankings.values()]
    selected: list[Paper] = []
    seen: set[_Group] = set()
    target = min(limit, len(groups))
    while len(selected) < target:
        for queue in queues:
            group = next((candidate for candidate in queue if candidate not in seen), None)
            if group is not None:
                seen.add(group)
                selected.append(_merge_group(group, records))
            if len(selected) == target:
                break
    return tuple(selected), len(groups) > limit


def search_papers(request: SearchRequest, providers: Mapping[str, Provider] | None = None) -> SearchResult:
    providers = _PROVIDERS if providers is None else providers
    enabled = request.sources if request.sources is not None else tuple(providers)
    unavailable = set(enabled).difference(providers).union(set(enabled).difference(SOURCE_ORDER))
    if unavailable:
        raise ValueError(f"недоступные источники: {', '.join(sorted(unavailable))}")
    if not enabled:
        raise ValueError("нет доступных источников")

    names = [name for name in SOURCE_ORDER if name in enabled]
    with ThreadPoolExecutor(max_workers=len(names)) as pool:
        pending = {name: pool.submit(providers[name], request, request.limit + 1) for name in names}
        sources = {name: future.result() for name, future in pending.items()}
    status: SearchStatus = "failed"
    if all(result.status == "ok" for result in sources.values()):
        status = "ok"
    elif any(result.status in ("ok", "incomplete") for result in sources.values()):
        status = "partial"
    papers, limited = _rank_papers(sources, request.limit)
    return SearchResult(request, status, sources, papers, limited)
