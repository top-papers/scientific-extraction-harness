"""Локальный интерфейс командной строки для извлечения, проверки и оценки."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any, Mapping

from .adapters.table import TableAdapter
from .adapters.text import TextAdapter, TextFieldRule
from .evaluate import CaseManifest, evaluate
from .evidence import EvidenceRecord
from .manifest import ManifestLoader
from .pipeline import run_extract
from .review import ReviewStore, ReviewEvent
from .expert_app import create_server
from .opencode_bootstrap import install_bundled_agent
from .papers.contracts import DEFAULT_LIMIT, SearchRequest
from .papers.download import download_paper
from .papers.search import available_sources, search_papers
from .tutorial import check_environment, render_tutorial_text


def _json_dump(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _write_json(value: object, path: str | None) -> None:
    text = _json_dump(value) + "\n"
    if path:
        Path(path).write_text(text, encoding="utf-8", newline="\n")
    else:
        print(text, end="")


def _read_json(value: str) -> Any:
    path = Path(value)
    if path.is_file():
        return json.loads(path.read_text(encoding="utf-8"))
    return json.loads(value)


def _text_adapter_rules(args: argparse.Namespace, config: Mapping[str, Any]) -> list[TextFieldRule]:
    raw = args.rules
    if raw is None:
        raw = config.get("rules", config.get("text_rules", []))
    elif isinstance(raw, str):
        raw = _read_json(raw)
    if not isinstance(raw, list):
        raise ValueError("text adapter requires --rules as a JSON list or a rules file")
    rules = []
    for item in raw:
        if not isinstance(item, Mapping):
            raise ValueError("each text rule must be an object")
        rules.append(TextFieldRule(
            field=str(item.get("field", "")), pattern=str(item.get("pattern", "")),
            unit=item.get("unit"), confidence=float(item.get("confidence", 0.9)),
            flags=int(item.get("flags", 0)),
        ))
    return rules


def _extract(args: argparse.Namespace) -> int:
    config: dict[str, Any] = {"external_calls": False}
    if args.config:
        loaded = _read_json(args.config)
        if not isinstance(loaded, Mapping):
            raise ValueError("--config must contain a JSON object")
        config.update(loaded)
    config["external_calls"] = False
    loader = ManifestLoader(Path(args.input_root))
    manifest = loader.load(args.manifest)
    document = loader.load_document(args.manifest)
    if args.adapter == "text":
        adapter = TextAdapter(_text_adapter_rules(args, config))
    else:
        adapter = TableAdapter()
    result = run_extract(document, adapter, run_id=args.run_id or manifest.document_id,
                         seed=args.seed, config=config, normalize=False)
    report = result.to_dict()
    report["document_id"] = manifest.document_id
    report["adapter"] = args.adapter
    if args.candidates:
        _write_json([candidate.to_dict() for candidate in result.candidates], args.candidates)
    _write_json(report, args.output)
    return 0 if result.ok else 1


def _review(args: argparse.Namespace) -> int:
    replacement = None
    if args.replacement is not None:
        payload = _read_json(args.replacement)
        if not isinstance(payload, Mapping):
            raise ValueError("replacement must be a JSON object")
        replacement = EvidenceRecord(**dict(payload))
    event = ReviewEvent.create(args.run_id, args.candidate_id, args.action, args.reviewer_id,
                               note=args.note, replacement=replacement)
    ReviewStore(Path(args.review_jsonl)).append(event)
    _write_json(event.to_dict(), args.output)
    return 0


def _load_predictions(path: str) -> dict[str, list[EvidenceRecord]]:
    source = Path(path)
    if source.suffix.lower() != ".jsonl":
        payload = json.loads(source.read_text(encoding="utf-8"))
        if not isinstance(payload, Mapping):
            raise ValueError("predictions must be a JSON object mapping case IDs to records")
        raw_map = payload
    else:
        raw_map: dict[str, list[Any]] = {}
        for line_number, line in enumerate(source.read_text(encoding="utf-8").splitlines(), 1):
            if not line.strip():
                continue
            item = json.loads(line)
            if not isinstance(item, Mapping) or not isinstance(item.get("case_id"), str):
                raise ValueError(f"prediction line {line_number} requires case_id")
            record = item.get("record", item.get("prediction", item.get("evidence")))
            if record is None and "document_id" in item:
                record = item
            if isinstance(record, list):
                raw_map.setdefault(item["case_id"], []).extend(record)
            elif isinstance(record, Mapping):
                raw_map.setdefault(item["case_id"], []).append(record)
            else:
                raise ValueError(f"prediction line {line_number} requires a record")
    result: dict[str, list[EvidenceRecord]] = {}
    for case_id, records in raw_map.items():
        if not isinstance(case_id, str) or not isinstance(records, list):
            raise ValueError("prediction mapping values must be lists of records")
        result[case_id] = [EvidenceRecord(**dict(record)) for record in records]
    return result


def _tutorial(args: argparse.Namespace) -> int:
    print(render_tutorial_text(check_environment()))
    return 0


def _install_agent(args: argparse.Namespace) -> int:
    destination = install_bundled_agent(args.project_root, force=args.force)
    print(f"Installed bundled OpenCode agent: {destination}")
    print("OpenCode reads project config from opencode.jsonc. Set OPENCODE_MODEL locally to a configured provider/model.")
    return 0


def _serve_expert(args: argparse.Namespace) -> int:
    # Install only the reviewed package resource; never fetch or execute remote content.
    if not args.no_install:
        destination = install_bundled_agent(args.project_root, force=args.force)
        print(f"Installed bundled OpenCode agent: {destination}")
    # Fail closed until callers inject a real, provenance-preserving extractor.
    server = create_server((args.host, args.port))
    print(f"ExpertApp listening at http://{args.host}:{server.server_address[1]}/")
    print("OpenCode model setup: set OPENCODE_MODEL to a provider/model configured in your local OpenCode installation.")
    print("Extraction service is unavailable until an embedding caller configures one; the review UI will refuse extraction.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        return 0
    finally:
        server.server_close()
    return 0


def _evaluate(args: argparse.Namespace) -> int:
    manifest = CaseManifest.load(Path(args.manifest))
    predictions = _load_predictions(args.predictions)
    report = evaluate(manifest, predictions)
    payload = {"schema_version": report.schema_version,
               "splits": {name: vars(metrics) for name, metrics in sorted(report.splits.items())}}
    _write_json(payload, args.output)
    return 0


def _papers_search(args: argparse.Namespace) -> int:
    sources = tuple(name.strip() for name in args.sources.split(",")) if args.sources is not None else None
    request = SearchRequest(
        query=args.query, keywords=tuple(args.keyword or ()), sources=sources, limit=args.limit,
    )
    result = search_papers(request)
    _write_json(result.to_dict(), None)
    return 1 if result.status == "failed" else 0


def _papers_download(args: argparse.Namespace) -> int:
    result = download_paper(args.ref, Path.cwd())
    _write_json(result.to_dict(), None)
    return 0 if result.status in ("downloaded", "cached") else 1


def _papers_mcp(_args: argparse.Namespace) -> int:
    try:
        from .papers.mcp_server import create_server
    except ModuleNotFoundError as error:
        if error.name != "mcp":
            raise
        raise ValueError("Установите сервер MCP командой pip install -e '.[mcp]'.") from None
    create_server(Path.cwd()).run(transport="stdio")
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="scientific-extraction-harness")
    sub = parser.add_subparsers(dest="command", required=True)
    extract = sub.add_parser("extract", help="извлечь кандидатов из локального документа")
    extract.add_argument("manifest", type=Path)
    extract.add_argument("input_root", type=Path)
    extract.add_argument("--adapter", choices=("text", "table"), required=True)
    extract.add_argument("--rules", help="список JSON или путь к правилам text adapter")
    extract.add_argument("--config", help="необязательная конфигурация pipeline в JSON")
    extract.add_argument("--run-id")
    extract.add_argument("--seed", type=int, default=0)
    extract.add_argument("--output")
    extract.add_argument("--candidates")
    extract.set_defaults(handler=_extract)

    review = sub.add_parser("review", help="добавить одно явно заданное событие проверки человеком")
    review.add_argument("review_jsonl", type=Path)
    review.add_argument("--run-id", required=True)
    review.add_argument("--candidate-id", required=True)
    review.add_argument("--action", choices=("approve", "reject", "correct"), required=True)
    review.add_argument("--reviewer-id", required=True)
    review.add_argument("--note")
    review.add_argument("--replacement", help="объект JSON или путь для correct")
    review.add_argument("--output")
    review.set_defaults(handler=_review)

    tutorial = sub.add_parser("tutorial", help="показать ограниченные проверки настройки Windows и команды для копирования")
    tutorial.set_defaults(handler=_tutorial)

    bootstrap = sub.add_parser("opencode-install", help="установить проверенного встроенного агента OpenCode")
    bootstrap.add_argument("--project-root", type=Path, default=Path("."))
    bootstrap.add_argument("--force", action="store_true", help="заменить существующего агента проекта")
    bootstrap.set_defaults(handler=_install_agent)

    expert = sub.add_parser("expert", help="запустить локальное приложение экспертной проверки")
    expert_sub = expert.add_subparsers(dest="expert_command", required=True)
    serve = expert_sub.add_parser("serve", help="запустить локальный ExpertApp (автоматически устанавливает проверенного агента, если не указан --no-install)")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)
    serve.add_argument("--project-root", type=Path, default=Path("."), help="корень проекта для установки агента (по умолчанию: cwd)")
    serve.add_argument("--force", action="store_true", help="заменить существующего агента")
    serve.add_argument("--no-install", action="store_true", help="пропустить установку встроенного агента")
    serve.set_defaults(handler=_serve_expert)

    evaluation = sub.add_parser("evaluate", help="оценить predictions по case manifest")
    evaluation.add_argument("manifest", type=Path)
    evaluation.add_argument("predictions", type=Path)
    evaluation.add_argument("--output")
    evaluation.set_defaults(handler=_evaluate)

    papers = sub.add_parser("papers", help="работа с научными публикациями")
    paper_commands = papers.add_subparsers(dest="paper_command", required=True)
    search = paper_commands.add_parser("search", help="найти научные публикации и вывести JSON")
    terms = search.add_mutually_exclusive_group(required=True)
    terms.add_argument("--query", help="поисковая фраза")
    terms.add_argument("--keyword", action="append", help="ключевое слово или фраза, можно повторять")
    search.add_argument("--limit", type=int, default=DEFAULT_LIMIT, help="общий лимит уникальных статей (1–50)")
    search.add_argument("--sources", help=f"источники через запятую. Доступны {', '.join(available_sources())}")
    search.set_defaults(handler=_papers_search)

    download = paper_commands.add_parser("download", help="скачать выбранный открытый PDF")
    download.add_argument("--ref", required=True, help="значение download_ref из поиска")
    download.set_defaults(handler=_papers_download)

    mcp = paper_commands.add_parser("mcp", help="запустить локальный MCP-сервер поверх stdio")
    mcp.set_defaults(handler=_papers_mcp)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    try:
        args = parser.parse_args(argv)
        return int(args.handler(args))
    except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
        print(_json_dump({"error": str(exc)}), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
