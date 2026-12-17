"""Command line: run the MCP server and manage datasources.

``auto-ontology-mcp`` with no arguments serves MCP over stdio, which is what
Claude Desktop, Claude Code and Cursor launch.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import secrets
import shutil
import sys
from pathlib import Path

from . import __version__
from .config import split_patterns


TABLES_HELP = (
    "comma-separated table globs, e.g. 'SALES_*,HR.EMP*,!*_LOG' (default: AUTO_ONTOLOGY_SCAN_TABLES, else all tables)"
)

PII_HELP = (
    "comma-separated globs of columns holding personal data, e.g. 'email,users.phone,!users.nickname': never sampled "
    "or returned by the server's probes (added to AUTO_ONTOLOGY_PII_COLUMNS, saved with the datasource). Columns named "
    "like email, phone or ssn are tagged without it (not in the knowledge store); '!pattern' turns that off"
)


def _settings():
    from .config import Settings

    return Settings.from_env()


def _service():
    from .service import OntologyService

    return OntologyService(_settings())


def _print(data) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2, default=str))


def cmd_serve(args: argparse.Namespace) -> None:
    from .server import build_server

    if args.token:
        os.environ["AUTO_ONTOLOGY_MCP_TOKEN"] = args.token
    settings = _settings()
    mcp = build_server(settings)
    for spec in args.datasource or []:
        name, _, url = spec.partition("=")
        if not url:
            sys.exit(f"--datasource expects name=url, got {spec!r}")
        svc = mcp.service  # type: ignore[attr-defined]
        known = svc.store.datasource_by_name(name)
        if not known or known["url"] not in (url, svc.datasource_url(url)):
            logging.getLogger(__name__).info("registering datasource %s", name)
            svc.add_datasource(name, url, scan=True)

    if args.transport == "stdio":
        mcp.run(transport="stdio", show_banner=False)
        return

    from starlette.middleware import Middleware

    from .http_auth import TokenMiddleware

    mcp.service.serves_http = True  # type: ignore[attr-defined]
    host = args.host or settings.host
    port = args.port or settings.port
    svc = mcp.service  # type: ignore[attr-defined]
    access_policy = getattr(svc, "_access_policy", None)
    middleware = []
    if settings.token or access_policy is not None:
        middleware.append(Middleware(TokenMiddleware, token=settings.token, access_policy=access_policy))
    elif host not in ("127.0.0.1", "localhost", "::1"):
        print(
            "WARNING: serving on a non-local address without a token. Anyone who can reach this port can read "
            "your data. Set --token or AUTO_ONTOLOGY_MCP_TOKEN.",
            file=sys.stderr,
        )
    print(f"auto-ontology-mcp {__version__} on http://{host}:{port}/mcp", file=sys.stderr)
    if settings.token or access_policy is not None:
        print(f"  token required: Authorization: Bearer <token>, ?key=<token>, or http://{host}:{port}/<token>/mcp", file=sys.stderr)
    mcp.run(
        transport="http",
        host=host,
        port=port,
        show_banner=False,
        middleware=middleware,
        stateless_http=args.stateless,
        # Without a token, only accept requests addressed to localhost (DNS-rebinding
        # protection). With a token, tunnel hostnames must get through.
        host_origin_protection=False if (settings.token or access_policy is not None) else "auto",
    )


def cmd_demo(args: argparse.Namespace) -> None:
    from .demo import build_demo_database, run_demo_comparison
    from .demo_knowledge import remove_demo_knowledge, seed_demo_knowledge
    from .grounded import seed_promotion_knowledge

    settings = _settings()
    svc = _service()
    if args.remove:
        out: dict = {"knowledge": remove_demo_knowledge(svc)}
        ds = svc.store.datasource_by_name("demo")
        if ds is not None:
            with svc.store.tx() as con:
                con.execute("DELETE FROM datasource WHERE id = ?", (ds["id"],))
            out["datasource"] = "removed demo and its ontology"
        _print(out)
        return

    path = Path(args.path).expanduser() if args.path else settings.home / "demo_retail.sqlite"
    build_demo_database(path)
    result: dict = {
        "structured": svc.add_datasource(
            "demo", f"sqlite:///{path}", description="Synthetic retail sales database (orders, customers, products).", scan=True
        )
    }
    if not args.no_knowledge:
        result["unstructured"] = seed_demo_knowledge(svc)
        if getattr(args, "promotions", False):
            result["promotions"] = seed_promotion_knowledge(svc)
    if getattr(args, "compare", False):
        result["error_correction_comparison"] = run_demo_comparison(svc, "demo")
    _print(result)
    lines = [
        "",
        f"Structured demo:   datasource 'demo' ({path}). Ask your assistant to build its ontology (the 'build_ontology' prompt), then ask questions.",
    ]
    if getattr(args, "compare", False):
        lines.append(f"Join comparison:   {result['error_correction_comparison']['summary']}")
    if not args.no_knowledge:
        lines += [
            f"Unstructured demo: three fictional documents in the 'knowledge' store; originals in {svc.knowledge.originals_dir}.",
            "Combined demo:     ask why Midwest revenue fell in 2024; the numbers come from 'demo', the reasons from 'knowledge'.",
            "Remove everything the demo added with: auto-ontology-mcp demo --remove",
        ]
    print("\n".join(lines), file=sys.stderr)


def cmd_init(args: argparse.Namespace) -> None:
    """Simplified first-run setup: initialize demo or datasource, run comparison, and print client config."""
    from .demo import build_demo_database, run_demo_comparison
    from .demo_knowledge import seed_demo_knowledge
    from .grounded import seed_promotion_knowledge

    settings = _settings()
    svc = _service()
    summary: dict = {"home": str(settings.home), "preset": args.preset}
    if not args.no_demo:
        path = settings.home / "demo_retail.sqlite"
        build_demo_database(path)
        svc.add_datasource("demo", f"sqlite:///{path}", description="Synthetic retail sales database.", scan=True)
        seed_demo_knowledge(svc)
        seed_promotion_knowledge(svc)
        summary["demo_comparison"] = run_demo_comparison(svc, "demo")
    summary["readiness"] = svc.check_readiness()
    env: dict[str, str] = {}
    if args.preset and args.preset != "all":
        env["AUTO_ONTOLOGY_TOOL_PRESET"] = args.preset
    if args.policy and args.policy != "explore":
        env["AUTO_ONTOLOGY_EXECUTION_POLICY"] = args.policy
    summary["recommended_env"] = env
    _print(summary)


def cmd_backup(args: argparse.Namespace) -> None:
    from .backup import create_backup

    _print(create_backup(_service(), args.dest, label=args.label))


def cmd_restore(args: argparse.Namespace) -> None:
    from .backup import restore_backup, verify_backup

    if args.verify_only:
        _print(verify_backup(args.src))
        return
    _print(restore_backup(_service(), args.src, rebuild_vectors=not args.no_rebuild_vectors))


def cmd_credentials(args: argparse.Namespace) -> None:
    from .security import CredentialStore, migrate_plaintext_urls

    svc = _service()
    cred_store = CredentialStore(
        backend=args.backend or svc.settings.credential_backend,
        file_path=svc.store.path.parent / ".credentials.json",
    )
    if args.cred_action == "migrate":
        _print(migrate_plaintext_urls(svc, cred_store, dry_run=args.dry_run, verify_connection=args.verify))
        return
    _print(migrate_plaintext_urls(svc, cred_store, dry_run=True))


def cmd_answer(args: argparse.Namespace) -> None:
    from .grounded import build_grounded_answer

    _print(
        build_grounded_answer(
            _service(),
            args.question,
            datasource=args.datasource,
            sql=args.sql,
            policy=args.policy,
            basis=args.basis,
            period=args.period,
        )
    )


def _read_json_file(path: str) -> str:
    from .service import OntologyError

    p = Path(path).expanduser()
    if not p.is_file():
        raise OntologyError(f"File not found: {p}")
    return p.read_text(encoding="utf-8")


def cmd_trilogy(args: argparse.Namespace) -> None:
    from .trilogy import apply_meta_ontology_lean, ingest_ontology_anything, parse_payload

    svc = _service()
    text = _read_json_file(args.file)
    if args.trilogy_action == "ingest":
        _print(ingest_ontology_anything(svc, parse_payload(text, "ontology_anything")))
    else:
        _print(apply_meta_ontology_lean(svc, parse_payload(text, "lean"), datasource=args.datasource))


def cmd_impact(args: argparse.Namespace) -> None:
    from .impact import analyze_impact, require_change_target, revalidate_change

    target = {
        "datasource": args.datasource,
        "tables": args.table or None,
        "columns": args.column or None,
        "terms": args.term or None,
        "source_id": args.source_id,
    }
    svc = _service()
    if args.revalidate:
        _print(revalidate_change(svc, **target))
        return
    require_change_target(target["tables"], target["columns"], target["terms"], target["source_id"])
    _print(analyze_impact(svc, **target))


def cmd_audit_rules(args: argparse.Namespace) -> None:
    _print(_service().knowledge.audit_rules(args.entity))


def cmd_verify_authority(args: argparse.Namespace) -> None:
    _print(_service().knowledge.verify_source_authority(args.source_id, args.authority, args.by, args.note))


def cmd_add(args: argparse.Namespace) -> None:
    svc = _service()
    schemas = [s.strip() for s in args.schemas.split(",")] if args.schemas else None
    tables = _split(args.tables)
    _print(svc.add_datasource(args.name, args.url, args.description, schemas, scan=not args.no_scan, tables=tables,
                          pii_columns=_split(args.pii_columns)))


def cmd_scan(args: argparse.Namespace) -> None:
    _print(_service().scan_datasource(args.name, profile=not args.no_profile, tables=_split(args.tables),
                                     pii_columns=_split(args.pii_columns)))


def _split(raw: str | None) -> list[str] | None:
    return split_patterns(raw) or None


def cmd_list(_: argparse.Namespace) -> None:
    _print(_service().check_readiness())


def cmd_remove(args: argparse.Namespace) -> None:
    svc = _service()
    ds = svc.ds(args.name)
    with svc.store.tx() as con:
        con.execute("DELETE FROM datasource WHERE id = ?", (ds["id"],))
    svc.connections.forget(ds["id"])
    svc.connections.copies.remove(ds["id"])
    print(f"Removed datasource {ds['name']} and its ontology.")


def cmd_export(args: argparse.Namespace) -> None:
    out = _service().export_ontology(args.name, args.format, args.known_entities, records=args.records)
    if out.get("known_entities_truncated"):
        print(f"known_entities cut: {out['known_entities_truncated']}", file=sys.stderr)
    if out.get("records_truncated"):
        print(f"records cut: {out['records_truncated']}", file=sys.stderr)
    if args.output:
        Path(args.output).write_text(out["document"], encoding="utf-8")
        print(f"Wrote {args.output}", file=sys.stderr)
    else:
        print(out["document"])


def cmd_import(args: argparse.Namespace) -> None:
    _print(_service().import_ontology(Path(args.file).read_text(encoding="utf-8"), args.name))


def cmd_export_wiki(args: argparse.Namespace) -> None:
    _print(_service().export_wiki(args.datasource, args.output))


def cmd_index_vault(args: argparse.Namespace) -> None:
    out = _service().knowledge.index_vault(args.path, args.exclude, args.dry_run, args.limit)
    _print(out)


def cmd_config(args: argparse.Namespace) -> None:
    """Print client configuration snippets."""
    checkout = Path(__file__).resolve().parents[2]
    if args.source is None and (checkout / "pyproject.toml").exists():
        # Running from a clone: launch that clone, which works for private repositories too.
        uv = shutil.which("uv") or "uv"
        command, cmd_args = uv, ["run", "--directory", str(checkout), "auto-ontology-mcp"]
    else:
        uvx = shutil.which("uvx") or "uvx"
        source = args.source or "git+https://github.com/gogoymh/auto-ontology-mcp"
        command, cmd_args = uvx, ["--from", source, "auto-ontology-mcp"]
    home = os.environ.get("AUTO_ONTOLOGY_HOME")
    server: dict = {"command": command, "args": cmd_args}
    if home:
        server["env"] = {"AUTO_ONTOLOGY_HOME": home}
    print("# Claude Desktop (claude_desktop_config.json) / Cursor (~/.cursor/mcp.json):")
    _print({"mcpServers": {"auto-ontology": server}})
    print("\n# Claude Code:")
    print(f"claude mcp add auto-ontology -- {command} {' '.join(cmd_args)}")
    token = secrets.token_urlsafe(24)
    print("\n# ChatGPT / claude.ai (remote): run the HTTP server behind an HTTPS tunnel, e.g.")
    print(f"auto-ontology-mcp serve --transport http --port 8765 --token {token}")
    print("cloudflared tunnel --url http://127.0.0.1:8765   # or: ngrok http 8765")
    print(f"# then add the connector URL: https://<tunnel-host>/{token}/mcp")


def main(argv: list[str] | None = None) -> None:
    logging.basicConfig(level=os.environ.get("AUTO_ONTOLOGY_LOG_LEVEL", "WARNING"), stream=sys.stderr, format="%(levelname)s %(name)s: %(message)s")
    parser = argparse.ArgumentParser(prog="auto-ontology-mcp", description="Auto Ontology as an MCP server (no LLM key needed).")
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="command")

    p = sub.add_parser("serve", help="run the MCP server (default: stdio)")
    p.add_argument("--transport", choices=["stdio", "http"], default="stdio")
    p.add_argument("--host", default=None)
    p.add_argument("--port", type=int, default=None)
    p.add_argument("--token", default=None, help="shared secret for the HTTP transport")
    p.add_argument("--stateless", action="store_true", help="stateless HTTP (no MCP session ids)")
    p.add_argument("--datasource", action="append", metavar="NAME=URL", help="register (and scan) a datasource at startup")
    p.set_defaults(func=cmd_serve)

    p = sub.add_parser("demo", help="set up the demos: the retail database 'demo' and three documents in the knowledge store")
    p.add_argument("--path", default=None, help="where to write the demo database")
    p.add_argument("--no-knowledge", action="store_true", help="only the structured demo (the retail database)")
    p.add_argument("--promotions", action="store_true", help="also seed the 2024 promotion policy document and dispute")
    p.add_argument("--compare", action="store_true", help="run the wrong-join (240) vs corrected-join (3,200) comparison")
    p.add_argument("--remove", action="store_true", help="remove the demo database registration and the demo documents")
    p.set_defaults(func=cmd_demo)

    p = sub.add_parser("init", help="simplified first-run setup with demo, join comparison, and preset recommendation")
    p.add_argument("--preset", choices=["readonly", "answer", "analyst", "modeler", "knowledge", "admin", "all"], default="analyst")
    p.add_argument("--policy", choices=["explore", "verify", "report"], default="verify")
    p.add_argument("--no-demo", action="store_true", help="skip seeding the demo database")
    p.set_defaults(func=cmd_init)

    p = sub.add_parser("backup", help="create a consistent, checksummed backup of SQLite stores and vault originals")
    p.add_argument("dest", help="destination directory for the backup")
    p.add_argument("--label", default=None, help="optional label recorded in manifest.json")
    p.set_defaults(func=cmd_backup)

    p = sub.add_parser("restore", help="verify and restore SQLite stores and vault originals from a backup")
    p.add_argument("src", help="backup directory to restore from")
    p.add_argument("--verify-only", action="store_true", help="only verify manifest checksums and SQLite integrity")
    p.add_argument("--no-rebuild-vectors", action="store_true", help="skip rebuilding the vector index after restore")
    p.set_defaults(func=cmd_restore)

    p = sub.add_parser("credentials", help="inspect or migrate plaintext datasource credentials to OS/secure credential store")
    p.add_argument("cred_action", choices=["status", "migrate"], default="status", nargs="?")
    p.add_argument("--backend", choices=["auto", "macos_keychain", "linux_secret_service", "file", "memory"], default=None)
    p.add_argument("--dry-run", action="store_true", help="show candidates without modifying ontology.db")
    p.add_argument("--verify", action="store_true", help="verify credential round-trip before finishing migration")
    p.set_defaults(func=cmd_credentials)

    p = sub.add_parser("answer", help="run a bilingual grounded answer combining SQL metrics, citations, and governance")
    p.add_argument("question", help="Korean or English question")
    p.add_argument("--datasource", default="demo")
    p.add_argument("--sql", default=None)
    p.add_argument("--policy", choices=["explore", "verify", "report"], default="report")
    p.add_argument("--basis", choices=["delivery", "billing"], default=None)
    p.add_argument("--period", default=None)
    p.set_defaults(func=cmd_answer)

    p = sub.add_parser("trilogy", help="Ontology Trilogy: load Ontology Anything output or Meta Ontology Lean mappings")
    tri = p.add_subparsers(dest="trilogy_action", required=True)
    tp = tri.add_parser("ingest", help="load the JSON of 'ontology-anything -f auto_ontology_mcp' into the knowledge store")
    tp.add_argument("file")
    tp.set_defaults(func=cmd_trilogy)
    tp = tri.add_parser("apply-lean", help="apply Term relations and joins proved in Meta Ontology Lean")
    tp.add_argument("file")
    tp.add_argument("--datasource", default="knowledge")
    tp.set_defaults(func=cmd_trilogy)

    p = sub.add_parser("impact", help="find golden queries, reports and facts a change affects (and re-run only those)")
    p.add_argument("--table", action="append", help="changed table (repeatable)")
    p.add_argument("--column", action="append", help="changed column as table.column (repeatable)")
    p.add_argument("--term", action="append", help="changed Term or metric (repeatable)")
    p.add_argument("--source-id", type=int, default=None, help="source id of a revised document")
    p.add_argument("--datasource", default=None)
    p.add_argument("--revalidate", action="store_true", help="re-run only the impacted golden queries and reports")
    p.set_defaults(func=cmd_impact)

    p = sub.add_parser("audit-rules", help="list knowledge records that break their entity's rules")
    p.add_argument("--entity", default=None)
    p.set_defaults(func=cmd_audit_rules)

    p = sub.add_parser("verify-authority", help="record a reviewer's verified authority for a knowledge source")
    p.add_argument("source_id", type=int)
    p.add_argument("authority", help="official, primary, secondary, unverified, or a rank")
    p.add_argument("--by", required=True, help="reviewer name")
    p.add_argument("--note", default=None)
    p.set_defaults(func=cmd_verify_authority)

    p = sub.add_parser("add", help="register a datasource and scan it")
    p.add_argument("name")
    p.add_argument("url", help="SQLAlchemy URL, or the path of a CSV, TSV, JSON, JSONL or XLSX file or a folder of them")
    p.add_argument("--description", default=None)
    p.add_argument("--schemas", default=None, help="comma-separated schemas to include")
    p.add_argument("--tables", default=None, help=TABLES_HELP + " (saved with the datasource)")
    p.add_argument("--pii-columns", default=None, help=PII_HELP)
    p.add_argument("--no-scan", action="store_true")
    p.set_defaults(func=cmd_add)

    p = sub.add_parser("scan", help="re-scan a datasource (and read its files again)")
    p.add_argument("name")
    p.add_argument("--no-profile", action="store_true")
    p.add_argument("--tables", default=None, help=TABLES_HELP + " (this scan only)")
    p.add_argument("--pii-columns", default=None, help=PII_HELP)
    p.set_defaults(func=cmd_scan)

    p = sub.add_parser("list", help="show datasources and readiness")
    p.set_defaults(func=cmd_list)

    p = sub.add_parser("remove", help="delete a datasource and its ontology")
    p.add_argument("name")
    p.set_defaults(func=cmd_remove)

    p = sub.add_parser("export", help="export a datasource's ontology")
    p.add_argument("name")
    p.add_argument("--format", choices=["yaml", "json"], default="yaml")
    p.add_argument("-o", "--output", default=None)
    p.add_argument(
        "--known-entities", action="store_true",
        help="list stored records first as known_entities, for Ontology Anything's --schema and --known-entities",
    )
    p.add_argument(
        "--records", action="store_true",
        help="add every record row with its fact status and history, as ingest_ontology_anything takes them back",
    )
    p.set_defaults(func=cmd_export)

    p = sub.add_parser("import", help="import an exported ontology into a scanned datasource")
    p.add_argument("name")
    p.add_argument("file")
    p.set_defaults(func=cmd_import)

    p = sub.add_parser("export-wiki", help="write the ontology as an Obsidian vault (default: the knowledge store)")
    p.add_argument("--datasource", default=None)
    p.add_argument("-o", "--output", default=None, help="folder (default: ~/.auto-ontology-mcp/wiki/<datasource>)")
    p.set_defaults(func=cmd_export_wiki)

    p = sub.add_parser("index-vault", help="index the notes of the Obsidian vault (AUTO_ONTOLOGY_VAULT); a rerun reads only changed notes")
    p.add_argument("--path", default=None, help="folder inside the vault to index (default: the whole vault)")
    p.add_argument("--exclude", action="append", metavar="GLOB", help="vault-relative glob of notes or folders to leave out (repeatable)")
    p.add_argument("--dry-run", action="store_true", help="report what would change without writing")
    p.add_argument("--limit", type=int, default=None, help="most notes to write in one run (default: 500)")
    p.set_defaults(func=cmd_index_vault)

    p = sub.add_parser("config", help="print client configuration snippets")
    p.add_argument("--source", default=None, help="package source for uvx (default: this GitHub repo)")
    p.set_defaults(func=cmd_config)

    args = parser.parse_args(argv)
    if not getattr(args, "command", None):
        args = parser.parse_args(["serve", *(argv or [])])
    from .service import OntologyError

    try:
        args.func(args)
    except OntologyError as exc:
        sys.exit(f"error: {exc}")


if __name__ == "__main__":
    main()
