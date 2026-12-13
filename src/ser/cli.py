import sys
from pathlib import Path

if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass

from qdrant_client.http.exceptions import ResponseHandlingException, UnexpectedResponse
from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.table import Table

from ser.db import (
    PROJECT_ROOT,
    delete_document_points,
    find_matching_doc_ids,
    get_collection_name,
    get_local_path,
    get_storage_client,
    get_storage_mode,
    init_collection,
    is_cloud_configured,
    list_documents,
)
from ser.download import download_dump
from ser.dump import iter_dump_articles
from ser.eval import BENCHMARK_DATASET, render_console_report, run_benchmark, save_markdown_report
from ser.generate import GenerationError, get_local_model, is_confident, stream_answer
from ser.ingest import fetch_wiki_article, resolve_target
from ser.pipeline import federated_ask, filter_unchanged_docs, index_documents
from ser.transfer import transfer_database

console = Console()


def _scope_from_flags(*, local_only: bool = False, cloud_only: bool = False) -> str:
    if local_only and cloud_only:
        raise ValueError("Cannot specify both --local-only and --cloud-only.")
    if local_only:
        return "local"
    if cloud_only:
        return "cloud"
    return "all"


def show_banner() -> None:
    mode = get_storage_mode()
    model_name = get_local_model() or "None detected (Run 'ollama run llama3.2:3b')"
    if mode == "local":
        storage_info = f"[bold green]LOCAL[/bold green] ({escape(get_local_path())})"
    elif mode == "cloud":
        storage_info = "[bold green]CLOUD[/bold green] (Hosted Qdrant Cloud)"
    elif mode == "both":
        storage_info = (
            f"[bold green]BOTH[/bold green] (Local: {escape(get_local_path())} + Cloud Wiki)"
        )
    else:
        storage_info = f"[bold yellow]{escape(mode.upper())}[/bold yellow]"

    col_desc = (
        f"Local='{escape(get_collection_name('local'))}', Cloud='{escape(get_collection_name('cloud'))}'"
        if mode == "both"
        else escape(get_collection_name())
    )

    banner_text = (
        f"[bold cyan]SER — Simple English RAG (Universal Local Engine)[/bold cyan]\n"
        f"Storage Engine : {storage_info}\n"
        f"Local LLM      : [bold yellow]{escape(model_name)}[/bold yellow]\n"
        f"Collection     : [bold magenta]{col_desc}[/bold magenta]\n\n"
        f"[dim]Type a question to ask, or type [bold]/help[/bold] for commands.[/dim]"
    )
    console.print(Panel(banner_text, border_style="cyan", expand=False))


def _render_collection_stats(label: str, client, collection_name: str, mode_label: str) -> None:
    info = client.get_collection(collection_name)
    status_str = str(info.status).lower()
    border_color = "green" if status_str == "green" else "yellow" if status_str == "yellow" else "red"
    status_badge = (
        "[bold green]● Healthy (green)[/bold green]"
        if status_str == "green"
        else f"[{border_color}]● {escape(str(info.status))}[/{border_color}]"
    )

    table = Table(
        title=f"Qdrant Collection ({label}): {escape(collection_name)}",
        border_style=border_color,
    )
    table.add_column("Property", style="cyan")
    table.add_column("Value", style="white")
    table.add_row("Storage Mode", f"[bold cyan]{escape(mode_label)}[/bold cyan]")
    table.add_row("Points Count", f"[bold white]{(info.points_count or 0):,}[/bold white]")
    table.add_row("Status", status_badge)
    table.add_row("Vector Dimension", "384 (bge-small-en-v1.5)")
    table.add_row("Quantization", "INT8 Scalar (4x RAM reduction)")
    table.add_row("On Disk Vectors", str(info.config.params.vectors.on_disk))
    console.print(table)


def cmd_stats(scope: str = "all") -> bool:
    mode = get_storage_mode()
    succeeded = 0
    had_error = False

    if mode == "both" and scope == "all":
        backends = ["local", "cloud"] if is_cloud_configured() else ["local"]
    elif scope in ("local", "cloud"):
        backends = [scope]
    else:
        backends = [mode]

    for backend in backends:
        col = get_collection_name(backend)
        try:
            qclient = get_storage_client(backend, read_only=(backend == "cloud"))
            if backend == "local":
                init_collection(qclient, collection_name=col)
            _render_collection_stats(backend.upper(), qclient, col, backend.upper())
            succeeded += 1
        except UnexpectedResponse as exc:
            had_error = True
            code = getattr(exc, "status_code", None)
            console.print(
                f"[yellow]{backend.upper()} stats error: HTTP {code or 'error'} (check Qdrant cluster/key).[/yellow]"
            )
        except Exception as exc:
            had_error = True
            console.print(f"[yellow]Error fetching {backend.upper()} stats: {escape(type(exc).__name__)}: {escape(str(exc))}[/yellow]")

    if mode == "both" and scope == "all" and succeeded > 0:
        return True
    return not had_error


def _resolve_write_backend(target_cloud: bool = False) -> tuple[str, object, str]:
    mode = get_storage_mode()
    if target_cloud or mode == "cloud":
        backend = "cloud"
    else:
        backend = "local"
    qclient = get_storage_client(backend, read_only=False)
    col = get_collection_name(backend)
    init_collection(qclient, collection_name=col)
    return backend, qclient, col


def cmd_add(target: str, target_cloud: bool = False) -> bool:
    target_clean = target.strip()
    if not target_clean:
        console.print("[red]Usage: ser add <file | folder | url | 'Wikipedia Title'>[/red]")
        return False

    try:
        backend, write_client, col = _resolve_write_backend(target_cloud=target_cloud)
    except Exception as exc:
        console.print(f"[red]Could not open {('cloud' if target_cloud else 'local')} target store: {escape(str(exc))}[/red]")
        return False

    warnings_out: list[str] = []
    with console.status(f"[cyan]Analyzing target: {escape(target_clean)}...", spinner="dots"):
        try:
            resolution, payload = resolve_target(target_clean, warnings_out=warnings_out)
        except Exception as e:
            console.print(f"[red]Error analyzing target: {escape(str(e))}[/red]")
            return False

    for w in warnings_out:
        console.print(f"[yellow]Warning: {escape(w)}[/yellow]")

    if resolution == "wiki_404":
        console.print(
            f"[red]Error 404: No local file, directory, or Wikipedia article found for '{escape(target_clean)}'.[/red]"
        )
        return False
    elif resolution == "wiki_suggestions":
        suggestions_str = ", ".join(f"[bold cyan]'{escape(s)}'[/bold cyan]" for s in payload)
        console.print(
            f"[yellow]No exact Wikipedia article found for '{escape(target_clean)}'.[/yellow]\n"
            f"[dim]Did you mean:[/dim] {suggestions_str}\n"
            f"[dim]To index one, run:[/dim] [cyan]ser add \"{escape(payload[0])}\"[/cyan]"
        )
        return False
    elif resolution == "empty_directory":
        console.print(f"[yellow]Directory '{escape(target_clean)}' contains no supported files.[/yellow]")
        return False

    docs = payload
    if not docs:
        console.print(f"[yellow]No readable documents extracted from '{escape(target_clean)}'.[/yellow]")
        return False

    to_index, skipped_count = filter_unchanged_docs(docs, client=write_client, collection_name=col)
    if skipped_count > 0:
        console.print(
            f"[dim cyan]Skipped {skipped_count} unchanged document(s) (content_hash matched).[/dim cyan]"
        )

    if not to_index:
        console.print(
            f"[bold green]✓ All {len(docs)} document(s) already up-to-date in '{escape(col)}'. Nothing to index.[/bold green]"
        )
        return True

    desc = f"{len(to_index)} document(s)" if len(to_index) > 1 else f"'{escape(to_index[0].title)}'"
    with console.status(f"[cyan]Chunking, embedding and indexing {desc} into {backend} '{escape(col)}'...", spinner="dots"):
        total_chunks = index_documents(to_index, client=write_client, collection_name=col)

    if total_chunks == 0:
        console.print(
            f"[yellow]No indexable content found in {desc} (content empty or shorter than 20 characters).[/yellow]"
        )
        return False

    console.print(
        f"[bold green]✓ Successfully indexed {total_chunks:,} chunks from {desc} into {backend} '{escape(col)}'![/bold green]"
    )
    for d in to_index[:5]:
        wiki_tag = ""
        if d.source_type == "wiki":
            wiki_tag = (
                " [dim cyan](en.wikipedia)[/dim cyan]"
                if "en.wikipedia" in (d.url or "")
                else " [dim cyan](simple.wikipedia)[/dim cyan]"
            )
        console.print(
            f"  [dim]• [{escape(d.source_type.upper())}] {escape(d.title)}{wiki_tag} ({escape(d.url)})[/dim]"
        )
    if len(to_index) > 5:
        console.print(f"  [dim]... and {len(to_index) - 5} more files.[/dim]")
    return True


def cmd_list(scope: str = "all") -> bool:
    backend = "cloud" if (scope == "cloud" or (scope == "all" and get_storage_mode() == "cloud")) else "local"
    try:
        qclient = get_storage_client(backend, read_only=(backend == "cloud"))
        col = get_collection_name(backend)
        if backend == "local":
            init_collection(qclient, collection_name=col)
        docs = list_documents(qclient, collection_name=col)
    except Exception as exc:
        console.print(f"[red]Error listing {backend} documents: {escape(str(exc))}[/red]")
        return False

    if not docs:
        console.print(f"[yellow]No documents indexed in {backend} collection '{escape(col)}'.[/yellow]")
        return True

    table = Table(title=f"Indexed Documents ({backend.upper()}: {escape(col)})", border_style="cyan")
    table.add_column("Title", style="bold")
    table.add_column("Type", style="cyan")
    table.add_column("Chunks", justify="right")
    table.add_column("Source / URL", style="dim")
    for d in docs:
        table.add_row(
            escape(d["title"]),
            escape(d["source_type"]),
            str(d["chunks"]),
            escape(d["url"]),
        )
    console.print(table)
    return True


def cmd_remove(target: str, target_cloud: bool = False) -> bool:
    target_clean = target.strip()
    if not target_clean:
        console.print("[red]Usage: ser remove <filename | title | url | doc_id>[/red]")
        return False

    try:
        backend, qclient, col = _resolve_write_backend(target_cloud=target_cloud)
        matches = find_matching_doc_ids(qclient, target_clean, collection_name=col)
        if not matches:
            console.print(
                f"[yellow]No matching document found for '{escape(target_clean)}' in {backend} '{escape(col)}'.[/yellow]"
            )
            return False
        doc_ids = [m["doc_id"] for m in matches]
        deleted = delete_document_points(qclient, doc_ids, collection_name=col)
    except Exception as exc:
        console.print(f"[red]Error removing document: {escape(str(exc))}[/red]")
        return False

    console.print(
        f"[bold green]✓ Removed {deleted:,} chunk(s) across {len(matches)} document(s) from {backend} '{escape(col)}'.[/bold green]"
    )
    return True


def cmd_ingest_wiki(title: str, target_cloud: bool = False) -> bool:
    if not title.strip():
        console.print("[red]Usage: ser ingest-wiki <Article Title>[/red]")
        return False

    with console.status(f"[cyan]Fetching article '{escape(title)}' from Wikipedia API...", spinner="dots"):
        doc = fetch_wiki_article(title)
    if not doc:
        console.print(f"[red]Article '{escape(title)}' could not be found.[/red]")
        return False

    from ser.ingest.router import _attach_content_hash
    _attach_content_hash(doc)

    try:
        backend, qclient, col = _resolve_write_backend(target_cloud=target_cloud)
    except Exception as exc:
        console.print(f"[red]Could not connect to target Qdrant store: {escape(str(exc))}[/red]")
        return False

    with console.status(f"[cyan]Chunking and indexing '{escape(doc.title)}' into {backend} '{escape(col)}'...", spinner="dots"):
        count = index_documents([doc], client=qclient, collection_name=col)
    console.print(
        f"[green]Successfully indexed {count} chunks for '{escape(doc.title)}' ({escape(doc.url)}) into {backend} '{escape(col)}'[/green]"
    )
    return True


def _extract_search_flags(args: list[str], *, reject_unknown: bool = False) -> tuple[list[str], bool, bool, str]:
    """Detects --hybrid (-H), --rerank (-r), --local-only, and --cloud-only flags."""
    hybrid = False
    rerank = False
    local_only = False
    cloud_only = False
    clean: list[str] = []
    for a in args:
        low = a.lower()
        if low in ("--rerank", "-r", "--re-rank"):
            rerank = True
        elif a == "-H" or low in ("--hybrid", "--hyb"):
            hybrid = True
        elif low in ("--local-only", "--local"):
            local_only = True
        elif low in ("--cloud-only", "--cloud"):
            cloud_only = True
        elif reject_unknown and a.startswith("-"):
            raise ValueError(f"Unknown flag: {a}")
        else:
            clean.append(a)
    scope = _scope_from_flags(local_only=local_only, cloud_only=cloud_only)
    return clean, hybrid, rerank, scope


def _print_db_error(exc: Exception) -> None:
    if isinstance(exc, UnexpectedResponse):
        code = getattr(exc, "status_code", None)
        if code in (401, 403):
            console.print(
                Panel(
                    f"[bold red]Database access denied (HTTP {code}).[/bold red]\n"
                    "• If your Qdrant Cloud cluster is waking up or updating, wait a minute and retry.\n"
                    "• Otherwise, verify [bold]QDRANT_API_KEY[/bold] / [bold]QDRANT_PUBLIC_API_KEY[/bold] and [bold]QDRANT_URL[/bold] in [cyan].env[/cyan].",
                    title="SER Connection Error",
                    border_style="red",
                )
            )
            return
        console.print(
            Panel(
                f"[bold red]Qdrant returned HTTP {code or 'error'}.[/bold red]\n"
                "Check your Qdrant cluster status and [cyan].env[/cyan] configuration.",
                title="SER Database Error",
                border_style="red",
            )
        )
        return
    if isinstance(exc, ResponseHandlingException):
        console.print(
            Panel(
                "[bold red]Could not reach the Qdrant database.[/bold red]\n"
                "• If using Qdrant Cloud, make sure the cluster is active (not paused/updating) and check your internet connection.\n"
                "• If using local storage, verify [bold]QDRANT_LOCAL_PATH[/bold] in [cyan].env[/cyan].",
                title="SER Connection Error",
                border_style="red",
            )
        )
        return
    console.print(
        Panel(
            f"[bold red]Database error:[/bold red] {escape(type(exc).__name__)}: {escape(str(exc))}\n"
            "Check your [cyan].env[/cyan] settings and Qdrant status.",
            title="SER Error",
            border_style="red",
        )
    )


def cmd_search(
    query: str,
    k: int = 3,
    hybrid: bool = False,
    rerank: bool = False,
    scope: str = "all",
) -> bool:
    if not query.strip():
        console.print("[red]Search query cannot be empty.[/red]")
        return False

    if hybrid and rerank:
        status_msg = "[cyan]Running hybrid retrieval & cross-encoder re-ranking..."
        tag = " [dim](Hybrid + Re-ranked)[/dim]"
    elif hybrid:
        status_msg = "[cyan]Running hybrid search (Dense + BM25 via RRF)..."
        tag = " [dim](Hybrid: Dense + BM25)[/dim]"
    elif rerank:
        status_msg = "[cyan]Retrieving and re-ranking matches..."
        tag = " [dim](Re-ranked)[/dim]"
    else:
        status_msg = "[cyan]Retrieving semantic matches..."
        tag = ""

    try:
        with console.status(status_msg, spinner="dots"):
            results, warnings = federated_ask(query, k=k, hybrid=hybrid, rerank=rerank, scope=scope)
    except Exception as exc:
        _print_db_error(exc)
        return False

    for w in warnings:
        console.print(f"[yellow]Note: {escape(w)}[/yellow]")

    if not results:
        console.print("[yellow]No matching passages found.[/yellow]")
        return True

    console.print(f"\n[bold]Top {len(results)} Chunks for:[/bold] [italic]\"{escape(query)}\"[/italic]{tag}\n")
    for idx, r in enumerate(results, 1):
        payload = r.payload or {}
        title = payload.get("title", "Unknown")
        breadcrumb = payload.get("breadcrumb", "")
        url = payload.get("url", "")
        text = payload.get("text", "")
        origin = payload.get("_source", "")
        origin_badge = "[Local] " if origin == "local" else "[Cloud Wiki] " if origin == "cloud" else ""
        display_title = breadcrumb if breadcrumb else title
        score_label = "Re-rank Score" if rerank else "Hybrid Score" if hybrid else "Score"
        score = float(r.score or 0.0)
        score_color = "green" if score >= 0.70 else "yellow" if score >= 0.50 else "red"
        header = f"[{idx}] {escape(origin_badge)}{escape(display_title)} — {score_label}: [{score_color}]{score:.4f}[/{score_color}]"
        console.print(Panel(f"[dim]{escape(url)}[/dim]\n\n{escape(text)}", title=header, border_style="dim"))
    return True


def cmd_ask(
    query: str,
    k: int = 3,
    hybrid: bool = False,
    rerank: bool = False,
    scope: str = "all",
) -> bool:
    if not query.strip():
        console.print("[red]Question cannot be empty.[/red]")
        return False

    if hybrid and rerank:
        status_msg = "[cyan]Retrieving knowledge (Hybrid + Re-rank)..."
    elif hybrid:
        status_msg = "[cyan]Retrieving knowledge (Hybrid: Dense + BM25)..."
    elif rerank:
        status_msg = "[cyan]Retrieving and re-ranking knowledge..."
    else:
        status_msg = "[cyan]Retrieving knowledge..."

    try:
        with console.status(status_msg, spinner="dots"):
            chunks, warnings = federated_ask(query, k=k, hybrid=hybrid, rerank=rerank, scope=scope)
    except Exception as exc:
        _print_db_error(exc)
        return False

    for w in warnings:
        console.print(f"[yellow]Note: {escape(w)}[/yellow]")

    if not chunks:
        console.print("[yellow]No relevant sources found in database.[/yellow]")
        return True

    if not is_confident(chunks):
        console.print(f"\n[bold cyan]Question:[/bold cyan] {escape(query)}\n")
        console.print("I could not find sufficient information in the provided sources to answer this question.\n")
        return True

    console.print(f"\n[bold cyan]Question:[/bold cyan] {escape(query)}\n")
    console.print("[bold green]Answer:[/bold green]")
    try:
        with console.status("[italic cyan]Thinking...[/italic cyan]", spinner="dots"):
            answer_stream = stream_answer(query, chunks)
            try:
                first_token = next(answer_stream)
            except StopIteration:
                first_token = ""
        if first_token:
            sys.stdout.write(first_token)
            sys.stdout.flush()
        for token in answer_stream:
            sys.stdout.write(token)
            sys.stdout.flush()
        print("\n")
    except GenerationError as exc:
        console.print(f"[red]{escape(str(exc))}[/red]")
        return False

    cite_table = Table(title="Sources Cited", border_style="dim", show_header=True)
    cite_table.add_column("Ref", style="bold cyan", width=6)
    cite_table.add_column("Source", style="cyan", width=12)
    cite_table.add_column("Article", style="bold")
    score_col_name = "Re-rank Score" if rerank else "Hybrid Score" if hybrid else "Similarity Score"
    cite_table.add_column(score_col_name, justify="right")
    cite_table.add_column("URL", style="dim underline")

    for idx, c in enumerate(chunks, 1):
        payload = c.payload or {}
        title = payload.get("title", "Unknown")
        url = payload.get("url", "")
        origin = payload.get("_source", "-")
        score_val = f"{c.score:.4f}" if c.score is not None else "N/A"
        cite_table.add_row(f"[{idx}]", escape(origin.upper()), escape(title), score_val, escape(url))

    console.print(cite_table)
    print()
    return True


def cmd_download_dump() -> bool:
    try:
        path = download_dump(dest_dir=str(PROJECT_ROOT / "data"))
        console.print(f"[bold green]Dump ready at: {escape(str(path))}[/bold green]")
        return True
    except Exception as e:
        console.print(f"[red]Download failed: {escape(str(e))}[/red]")
        return False


def cmd_ingest_dump(limit_str: str = "all", reset: bool = False, batch_size: int = 128, target_cloud: bool = False) -> bool:
    dump_path = PROJECT_ROOT / "data" / "simplewiki-latest-pages-articles.xml.bz2"
    if not dump_path.exists():
        console.print(f"[yellow]Dump file not found at {escape(str(dump_path))}. Run [bold]/download-dump[/bold] first.[/yellow]")
        return False

    limit = None
    if limit_str and limit_str.lower() not in ("all", "none", "full"):
        try:
            limit = int(limit_str)
        except ValueError:
            limit = None

    try:
        backend, write_client, col = _resolve_write_backend(target_cloud=target_cloud)
    except Exception as exc:
        console.print(f"[red]Could not connect to target Qdrant store: {escape(str(exc))}[/red]")
        return False

    checkpoint_file = PROJECT_ROOT / "data" / "ingest_checkpoint.json"
    target_desc = f"{limit:,} articles" if limit else "ENTIRE Simple English Wikipedia corpus (~238k articles)"
    console.print(f"[cyan]Streaming and indexing {target_desc} into {backend} '{escape(col)}'...[/cyan]")
    if reset:
        console.print("[yellow]Reset flag enabled: Starting from article #1 (clearing checkpoint)[/yellow]")

    articles_stream = iter_dump_articles(
        dump_path,
        max_articles=limit,
        checkpoint_path=checkpoint_file,
        reset=reset,
    )

    indexed = index_documents(
        articles_stream,
        client=write_client,
        batch_size=batch_size,
        collection_name=col,
        replace_existing=False,
    )
    console.print(f"[bold green]Bulk ingestion complete: {indexed:,} chunks indexed into '{escape(col)}'.[/bold green]")
    return True


def cmd_eval(k: int = 5, hybrid: bool = False, rerank: bool = False, save_report: bool = True, scope: str = "all") -> bool:
    if hybrid and rerank:
        tag = " [dim](Hybrid + Re-ranker)[/dim]"
    elif hybrid:
        tag = " [dim](Hybrid: Dense + BM25)[/dim]"
    elif rerank:
        tag = " [dim](with Re-ranker)[/dim]"
    else:
        tag = ""

    backend = "local" if scope == "local" else "cloud" if scope == "cloud" else ("cloud" if get_storage_mode() == "both" else get_storage_mode())
    col = get_collection_name(backend)
    try:
        eval_client = get_storage_client(backend, read_only=(backend == "cloud"))
        if backend == "local":
            init_collection(eval_client, collection_name=col)
        console.print(f"[bold cyan]Running SER Retrieval Benchmark across {len(BENCHMARK_DATASET)} canonical queries (k={k}){tag}...[/bold cyan]\n")
        scorecard, results = run_benchmark(eval_client, k=k, hybrid=hybrid, rerank=rerank, collection_name=col)
    except Exception as exc:
        _print_db_error(exc)
        return False
    render_console_report(scorecard, results, console)
    if save_report:
        report_path = PROJECT_ROOT / "reports" / "eval_results.md"
        save_markdown_report(scorecard, results, report_path)
        console.print(f"\n[bold green]✓ Benchmark scorecard saved to: {escape(str(report_path))}[/bold green]")
    return True


def show_help() -> None:
    help_table = Table(title="Available Commands", border_style="cyan", show_lines=True)
    help_table.add_column("Command", style="bold yellow")
    help_table.add_column("Description")
    help_table.add_row(r"<question> [--hybrid|-H] [--rerank|-r] [--local-only|--cloud-only]", "Ask any question (runs full RAG with local Ollama)")
    help_table.add_row(r"add <target> [--cloud]", "Ingest file, folder, PDF, URL, or Wikipedia title (local by default)")
    help_table.add_row(r"list [--cloud]", "List documents indexed in your local (or cloud) collection")
    help_table.add_row(r"remove <target> [--cloud]", "Delete a document and its chunks from local (or cloud) collection")
    help_table.add_row(r"search <query> [--hybrid|-H] [--rerank|-r] [--local-only|--cloud-only]", "Semantic/hybrid search across local and/or cloud wiki")
    help_table.add_row(r"ask <question> [--hybrid|-H] [--rerank|-r] [--local-only|--cloud-only]", "Full cited RAG answer")
    help_table.add_row(r"eval [k] [--hybrid|-H] [--rerank|-r]", "Run automated retrieval benchmark")
    help_table.add_row(r"ingest-wiki <title> [--cloud]", "Crawl and index a Wikipedia article live")
    help_table.add_row(r"download-dump", "Download Simple Wikipedia compressed dump (339 MB)")
    help_table.add_row(r"ingest-dump [N] [--reset]", "Stream-ingest N articles from dump")
    help_table.add_row(r"transfer [c2l | l2c] [-y] [--keep-source]", "Transfer database between Cloud & Local SSD")
    help_table.add_row(r"stats [--local-only|--cloud-only]", "Show Qdrant collection size and storage metrics")
    help_table.add_row(r"--help, -h", "Show this help table")
    console.print(help_table)


def _init_primary_or_exit(*, local_only: bool = False, cloud_only: bool = False) -> None:
    mode = get_storage_mode()
    if mode not in ("local", "cloud", "both"):
        console.print(f"[red]Invalid QDRANT_STORAGE={escape(mode)}. Use 'local', 'cloud', or 'both'.[/red]")
        sys.exit(1)

    try:
        if mode in ("local", "both") and not cloud_only:
            local_col = get_collection_name("local")
            init_collection(get_storage_client("local"), collection_name=local_col)
    except Exception as exc:
        _print_db_error(exc)
        sys.exit(1)


def main() -> None:
    if any(a.lower() in ("--help", "-h") for a in sys.argv[1:]) or (
        len(sys.argv) == 2 and sys.argv[1].lower() == "help"
    ):
        show_help()
        return

    # Non-interactive CLI mode
    if len(sys.argv) > 1:
        first_arg = sys.argv[1].lower()
        rest = sys.argv[2:]

        if first_arg in ("stats", "--stats"):
            try:
                clean, _, _, scope = _extract_search_flags(rest, reject_unknown=True)
            except ValueError as exc:
                console.print(f"[red]{escape(str(exc))}[/red]")
                sys.exit(1)
            if clean:
                console.print(f"[red]Unexpected arguments for stats: {escape(' '.join(clean))}[/red]")
                sys.exit(1)
            ok = cmd_stats(scope=scope)
            if not ok:
                sys.exit(1)
            return

        if first_arg in ("list", "--list", "ls"):
            try:
                clean, _, _, scope = _extract_search_flags(rest, reject_unknown=True)
            except ValueError as exc:
                console.print(f"[red]{escape(str(exc))}[/red]")
                sys.exit(1)
            if clean:
                console.print(f"[red]Unexpected arguments for list: {escape(' '.join(clean))}[/red]")
                sys.exit(1)
            ok = cmd_list(scope=scope)
            if not ok:
                sys.exit(1)
            return

        if first_arg in ("remove", "delete", "rm"):
            target_cloud = "--cloud" in rest or "--cloud-only" in rest
            clean = [a for a in rest if a not in ("--cloud", "--cloud-only", "--local", "--local-only")]
            if not clean or any(a.startswith("-") for a in clean):
                console.print("[red]Usage: ser remove <filename | title | url | doc_id> [--cloud][/red]")
                sys.exit(1)
            ok = cmd_remove(" ".join(clean), target_cloud=target_cloud)
            if not ok:
                sys.exit(1)
            return

        if first_arg in ("transfer", "--transfer"):
            auto_confirm = "--yes" in rest or "-y" in rest
            keep_source = "--keep-source" in rest
            batch_size = 500
            clean_args = []
            i = 0
            while i < len(rest):
                a = rest[i]
                if a in ("--yes", "-y", "--keep-source"):
                    i += 1
                elif a in ("--batch-size", "-b") and i + 1 < len(rest):
                    try:
                        batch_size = int(rest[i + 1])
                    except ValueError:
                        console.print("[red]Invalid --batch-size value.[/red]")
                        sys.exit(1)
                    i += 2
                elif a.startswith("-"):
                    console.print(f"[red]Unknown flag for transfer: {escape(a)}[/red]")
                    sys.exit(1)
                else:
                    clean_args.append(a)
                    i += 1
            direction = clean_args[0] if clean_args else None
            ok = transfer_database(
                direction=direction,
                batch_size=batch_size,
                auto_confirm=auto_confirm,
                keep_source=keep_source,
            )
            if not ok:
                sys.exit(1)
            return

        if first_arg in ("eval", "benchmark", "--eval"):
            try:
                clean_args, hybrid, rerank, scope = _extract_search_flags(rest, reject_unknown=True)
            except ValueError as exc:
                console.print(f"[red]{escape(str(exc))}[/red]")
                sys.exit(1)
            k = 5
            for a in clean_args:
                if a.isdigit():
                    k = int(a)
                else:
                    console.print(f"[red]Invalid eval argument: {escape(a)}[/red]")
                    sys.exit(1)
            ok = cmd_eval(k=k, hybrid=hybrid, rerank=rerank, scope=scope)
            if not ok:
                sys.exit(1)
            return

        if first_arg in ("download-dump", "--download-dump"):
            if rest:
                console.print("[red]download-dump takes no arguments.[/red]")
                sys.exit(1)
            ok = cmd_download_dump()
            if not ok:
                sys.exit(1)
            return

        if first_arg in ("add", "--add"):
            target_cloud = "--cloud" in rest or "--cloud-only" in rest
            clean = [a for a in rest if a not in ("--cloud", "--cloud-only", "--local", "--local-only")]
            if not clean or any(a.startswith("-") for a in clean):
                console.print("[red]Usage: ser add <file | folder | url | 'Wikipedia Title'> [--cloud][/red]")
                sys.exit(1)
            ok = cmd_add(" ".join(clean), target_cloud=target_cloud)
            if not ok:
                sys.exit(1)
            return

        if first_arg == "ingest-wiki":
            target_cloud = "--cloud" in rest or "--cloud-only" in rest
            clean = [a for a in rest if a not in ("--cloud", "--cloud-only", "--local", "--local-only")]
            if not clean or any(a.startswith("-") for a in clean):
                console.print("[red]Usage: ser ingest-wiki <Article Title> [--cloud][/red]")
                sys.exit(1)
            ok = cmd_ingest_wiki(" ".join(clean), target_cloud=target_cloud)
            if not ok:
                sys.exit(1)
            return

        if first_arg == "ingest-dump":
            reset = "--reset" in rest
            target_cloud = "--cloud" in rest or "--cloud-only" in rest
            clean = [a for a in rest if a not in ("--reset", "--cloud", "--cloud-only", "--local", "--local-only")]
            if any(a.startswith("-") for a in clean):
                console.print("[red]Usage: ser ingest-dump [N|all] [--reset] [--cloud][/red]")
                sys.exit(1)
            limit = clean[0] if clean else "all"
            ok = cmd_ingest_dump(limit, reset=reset, target_cloud=target_cloud)
            if not ok:
                sys.exit(1)
            return

        if first_arg == "search":
            if "-h" in rest or "--help" in rest:
                show_help()
                return
            try:
                clean_args, hybrid, rerank, scope = _extract_search_flags(rest, reject_unknown=True)
            except ValueError as exc:
                console.print(f"[red]{escape(str(exc))}[/red]")
                sys.exit(1)
            query_str = " ".join(clean_args).strip()
            if not query_str:
                console.print("[red]Usage: ser search <query> [--hybrid|-H] [--rerank|-r] [--local-only|--cloud-only][/red]")
                sys.exit(1)
            _init_primary_or_exit(local_only=(scope == "local"), cloud_only=(scope == "cloud"))
            ok = cmd_search(query_str, hybrid=hybrid, rerank=rerank, scope=scope)
            if not ok:
                sys.exit(1)
            return

        if first_arg == "ask":
            if "-h" in rest or "--help" in rest:
                show_help()
                return
            try:
                clean_args, hybrid, rerank, scope = _extract_search_flags(rest, reject_unknown=True)
            except ValueError as exc:
                console.print(f"[red]{escape(str(exc))}[/red]")
                sys.exit(1)
            query_str = " ".join(clean_args).strip()
            if not query_str:
                console.print("[red]Usage: ser ask <question> [--hybrid|-H] [--rerank|-r] [--local-only|--cloud-only][/red]")
                sys.exit(1)
            _init_primary_or_exit(local_only=(scope == "local"), cloud_only=(scope == "cloud"))
            ok = cmd_ask(query_str, hybrid=hybrid, rerank=rerank, scope=scope)
            if not ok:
                sys.exit(1)
            return

        # Direct query: ser "What is physics?" [--hybrid] [--rerank] [--local-only]
        if "-h" in sys.argv[1:] or "--help" in sys.argv[1:]:
            show_help()
            return
        try:
            clean_args, hybrid, rerank, scope = _extract_search_flags(sys.argv[1:], reject_unknown=True)
        except ValueError as exc:
            console.print(f"[red]{escape(str(exc))}[/red]\n[dim]Run 'ser --help' for valid commands and flags.[/dim]")
            sys.exit(1)
        query_str = " ".join(clean_args).strip()
        if not query_str:
            console.print("[red]Query cannot be empty. Run 'ser --help' for usage.[/red]")
            sys.exit(1)
        _init_primary_or_exit(local_only=(scope == "local"), cloud_only=(scope == "cloud"))
        ok = cmd_ask(query_str, hybrid=hybrid, rerank=rerank, scope=scope)
        if not ok:
            sys.exit(1)
        return

    # Interactive REPL mode
    _init_primary_or_exit()
    show_banner()

    while True:
        try:
            user_input = console.input("[bold blue]ser>[/bold blue] ").strip()
            if not user_input:
                continue

            low = user_input.lower()
            if low in ("/exit", "/quit", "exit", "quit"):
                console.print("[cyan]Goodbye![/cyan]")
                break
            elif low == "/help":
                show_help()
            elif low == "/stats":
                cmd_stats()
            elif low == "/list":
                cmd_list()
            elif low.startswith("/remove"):
                parts = user_input.split(maxsplit=1)
                if len(parts) > 1:
                    cmd_remove(parts[1])
                else:
                    console.print("[red]Usage: /remove <filename | title | url | doc_id>[/red]")
            elif low.startswith("/transfer"):
                parts = user_input.split()
                args = parts[1:]
                auto_confirm = "--yes" in args or "-y" in args
                keep_source = "--keep-source" in args
                clean_args = [a for a in args if a not in ("--yes", "-y", "--keep-source")]
                direction = clean_args[0] if clean_args else None
                transfer_database(
                    direction=direction,
                    auto_confirm=auto_confirm,
                    keep_source=keep_source,
                )
            elif low.startswith("/eval") or low.startswith("/benchmark"):
                parts = user_input.split()
                clean_parts, hybrid, rerank, scope = _extract_search_flags(parts[1:], reject_unknown=True)
                k = int(clean_parts[0]) if clean_parts and clean_parts[0].isdigit() else 5
                cmd_eval(k=k, hybrid=hybrid, rerank=rerank, scope=scope)
            elif low == "/download-dump":
                cmd_download_dump()
            elif low.startswith("/add") or low.startswith("add "):
                parts = user_input.split(maxsplit=1)
                if len(parts) > 1:
                    cmd_add(parts[1])
                else:
                    console.print("[red]Usage: /add <file | folder | url | 'Wikipedia Title'>[/red]")
            elif low.startswith("/ingest-dump"):
                parts = user_input.split()
                reset = "--reset" in parts
                clean_parts = [p for p in parts[1:] if p != "--reset"]
                limit = clean_parts[0] if clean_parts else "all"
                cmd_ingest_dump(limit, reset=reset)
            elif low.startswith("/ingest-wiki"):
                parts = user_input.split(maxsplit=1)
                if len(parts) > 1:
                    cmd_ingest_wiki(parts[1])
                else:
                    console.print("[red]Usage: /ingest-wiki <Article Title>[/red]")
            elif low.startswith("/search"):
                parts = user_input.split(maxsplit=1)
                if len(parts) > 1:
                    clean_parts, hybrid, rerank, scope = _extract_search_flags(parts[1].split(), reject_unknown=True)
                    cmd_search(" ".join(clean_parts), hybrid=hybrid, rerank=rerank, scope=scope)
                else:
                    console.print("[red]Usage: /search <query> [--hybrid|-H] [--rerank|-r][/red]")
            elif low.startswith("/ask"):
                parts = user_input.split(maxsplit=1)
                if len(parts) > 1:
                    clean_parts, hybrid, rerank, scope = _extract_search_flags(parts[1].split(), reject_unknown=True)
                    cmd_ask(" ".join(clean_parts), hybrid=hybrid, rerank=rerank, scope=scope)
                else:
                    console.print("[red]Usage: /ask <question> [--hybrid|-H] [--rerank|-r][/red]")
            else:
                clean_parts, hybrid, rerank, scope = _extract_search_flags(user_input.split(), reject_unknown=True)
                cmd_ask(" ".join(clean_parts), hybrid=hybrid, rerank=rerank, scope=scope)

        except (KeyboardInterrupt, EOFError):
            console.print("\n[cyan]Goodbye![/cyan]")
            break
        except Exception as e:
            console.print(f"[red]Error: {escape(str(e))}[/red]")


if __name__ == "__main__":
    main()
