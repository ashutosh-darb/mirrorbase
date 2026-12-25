"""mirrorbase serve | sync | search | repos"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import time

from qdrant_client.http.exceptions import ResponseHandlingException

from mirrorbase.config import Settings
from mirrorbase.indexer import Indexer, SyncResult, sync_all
from mirrorbase.scheduler import Scheduler
from mirrorbase.server import Tools, build_server, transport_security
from mirrorbase.state import StateFile
from mirrorbase.store import Store

log = logging.getLogger("mirrorbase")


def _build(settings: Settings) -> Indexer:
    store = Store(settings.qdrant_url, settings.collection_prefix)
    state = StateFile(settings.data_dir / "state.json")
    return Indexer(settings, store, state)


def _wait_for_qdrant(store: Store, seconds: int = 60) -> None:
    deadline = time.monotonic() + seconds
    while True:
        try:
            store.ensure()
            return
        except (ResponseHandlingException, OSError) as error:
            if time.monotonic() > deadline:
                raise SystemExit(f"Qdrant is not reachable: {error}") from error
            log.info("waiting for Qdrant...")
            time.sleep(2)


def _print_result(result: SyncResult | Exception) -> None:
    if isinstance(result, Exception):
        print(f"  error: {result}")
        return
    print(
        f"  {result.repo}: {result.mode} at {(result.commit or '')[:12]}, "
        f"{result.files_indexed} files, {result.chunks} chunks, "
        f"{result.files_removed} removed, {result.chunks_dropped_for_secrets} dropped for secrets, "
        f"{result.seconds}s"
    )


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="mirrorbase", description="Private code search over MCP.")
    sub = parser.add_subparsers(dest="command", required=True)
    serve = sub.add_parser("serve", help="run the MCP server and the hourly sync")
    serve.add_argument("--no-sync", action="store_true", help="serve only; do not sync")
    sync = sub.add_parser("sync", help="sync now and exit")
    sync.add_argument("--repo", help="only this repository")
    sync.add_argument("--full", action="store_true", help="re-index everything")
    search = sub.add_parser("search", help="search from the command line")
    search.add_argument("query")
    search.add_argument("--repo")
    search.add_argument("--path")
    search.add_argument("--limit", type=int, default=10)
    sub.add_parser("repos", help="show what is indexed")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    settings = Settings.from_env()
    indexer = _build(settings)
    _wait_for_qdrant(indexer.store)

    if args.command == "sync":
        repos = settings.repos()
        if args.repo:
            repos = [r for r in repos if r.name == args.repo]
            if not repos:
                raise SystemExit(f"unknown repo {args.repo}")
        if args.full:
            results: list[SyncResult | Exception] = []
            for repo in repos:
                try:
                    results.append(indexer.sync(repo, full=True))
                except Exception as error:
                    results.append(error)
        else:
            results = sync_all(indexer, repos)
        print("Sync:")
        for result in results:
            _print_result(result)
        if any(isinstance(r, Exception) for r in results):
            sys.exit(1)
        return

    tools = Tools(settings, indexer)
    if args.command == "search":
        started = time.monotonic()
        out = tools.search_code(args.query, args.repo, args.path, None, args.limit)
        ms = (time.monotonic() - started) * 1000
        for r in out["results"]:
            where = f"{r['repo']}:{r['path']}:{r['lines'][0]}-{r['lines'][1]}"
            print(f"{r['score']:7.2f}  {where}  {r['symbol'] or ''} ({r['kind']})")
        print(f"{out['count']} results in {ms:.0f} ms")
        return
    if args.command == "repos":
        print(json.dumps(tools.list_repos(), indent=2))
        return

    scheduler = Scheduler(settings, indexer)
    if not args.no_sync:
        scheduler.start()
    server = build_server(settings, tools)
    log.info("MCP server on http://%s:%d/mcp", settings.mcp_host, settings.mcp_port)
    server.run(
        "streamable-http",
        host=settings.mcp_host,
        port=settings.mcp_port,
        transport_security=transport_security(settings),
    )
