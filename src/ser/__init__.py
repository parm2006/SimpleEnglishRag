def main() -> None:
    import os
    import sys
    from pathlib import Path

    from dotenv import load_dotenv

    from ser.cloud import ensure_cloud_ready

    load_dotenv(Path(__file__).resolve().parents[2] / ".env")
    load_dotenv()

    raw_args = sys.argv[1:]
    args = [a.lower() for a in raw_args]
    storage_mode = os.getenv("QDRANT_STORAGE", "local").strip().lower()
    first = args[0] if args else ""

    local_default_cmds = {"add", "--add", "remove", "delete", "rm", "list", "--list", "ls", "ingest-wiki"}
    skip_wake = (
        any(a in ("--help", "-h", "help") for a in args)
        or any(a in ("--local-only", "--local") for a in args)
        or (
            first in local_default_cmds
            and storage_mode != "cloud"
            and not any(a in ("--cloud", "--cloud-only") for a in args)
        )
    )
    if not skip_wake:
        try:
            ensure_cloud_ready()
        except RuntimeError as exc:
            print(f"ser: {exc}", file=sys.stderr)
            raise SystemExit(1) from None

    from ser.cli import main as cli_main

    cli_main()


__all__ = ["main"]

if __name__ == "__main__":
    main()
