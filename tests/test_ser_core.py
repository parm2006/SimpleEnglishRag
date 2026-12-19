import os
import sys
from pathlib import Path
from unittest.mock import patch

import pytest
from qdrant_client import models

import ser
from ser.db import (
    delete_document_points,
    find_matching_doc_ids,
    get_cloud_api_key,
    get_storage_client,
    init_collection,
    list_documents,
    reset_clients,
)
from ser.generate import GenerationError, is_confident, stream_answer
from ser.ingest import Document
from ser.ingest.handlers.text import extract_text_file
from ser.ingest.handlers.web import validate_public_url
from ser.ingest.router import resolve_target
from ser.pipeline import ask, federated_ask, index_documents


@pytest.fixture(autouse=True)
def _clean_qdrant_clients():
    reset_clients()
    yield
    reset_clients()


def test_help_succeeds_with_broken_cloud_env(monkeypatch, capsys):
    monkeypatch.setenv("QDRANT_STORAGE", "cloud")
    monkeypatch.setenv("QDRANT_URL", "")
    monkeypatch.setenv("QDRANT_CLOUD_MANAGEMENT_KEY", "secret-mgmt-key")
    monkeypatch.setenv("QDRANT_CLOUD_ACCOUNT_ID", "not-a-uuid")
    monkeypatch.setattr(sys, "argv", ["ser", "--help"])
    ser.main()
    out = capsys.readouterr().out
    assert "Available Commands" in out
    assert "secret-mgmt-key" not in out


def test_cloud_api_key_prefers_public_for_read_only(monkeypatch):
    monkeypatch.setenv("QDRANT_API_KEY", "private-rw-key")
    monkeypatch.setenv("QDRANT_PUBLIC_API_KEY", "public-ro-key")
    assert get_cloud_api_key(read_only=True) == "public-ro-key"
    assert get_cloud_api_key(read_only=False) == "private-rw-key"


def test_hybrid_search_calibrated_scores_and_confidence(tmp_path, monkeypatch):
    monkeypatch.setenv("QDRANT_STORAGE", "local")
    monkeypatch.setenv("QDRANT_LOCAL_PATH", str(tmp_path / "qdb"))
    monkeypatch.setenv("QDRANT_COLLECTION", "test_col")

    client = get_storage_client("local")
    init_collection(client, collection_name="test_col")

    doc = Document(
        page_id="doc-phoenix",
        title="Project Phoenix",
        url="file:///phoenix.md",
        text="# Project Phoenix\n\nProject Phoenix is a solar-powered autonomous glider built for upper atmosphere weather telemetry.",
        source_type="markdown",
        content_hash="abc123",
    )
    count = index_documents([doc], client=client, collection_name="test_col", quiet=True)
    assert count == 1

    hits = ask(
        client,
        "What is Project Phoenix?",
        k=3,
        hybrid=True,
        collection_name="test_col",
    )
    assert len(hits) == 1
    assert hits[0].score >= 0.65
    assert is_confident(hits)


def test_is_confident_handles_zero_none_and_hybrid_dense_score(monkeypatch):
    from types import SimpleNamespace
    monkeypatch.delenv("CONFIDENCE_THRESHOLD", raising=False)
    zero_pt = models.ScoredPoint(id="1", version=0, score=0.0, payload={})
    none_pt = SimpleNamespace(score=None, payload={})
    anisotropic_ood = models.ScoredPoint(id="2", version=0, score=0.55, payload={})
    bm25_inflated_ood = models.ScoredPoint(
        id="3", version=0, score=0.72, payload={"_dense_score": 0.58}
    )
    rrf_lower_rank_hit = models.ScoredPoint(
        id="4", version=0, score=0.76, payload={"_dense_score": 0.74}
    )
    good_pt = models.ScoredPoint(id="5", version=0, score=0.70, payload={})
    assert not is_confident([])
    assert not is_confident([zero_pt])
    assert not is_confident([none_pt])
    assert not is_confident([anisotropic_ood])
    assert not is_confident([bm25_inflated_ood])
    assert is_confident([bm25_inflated_ood, rrf_lower_rank_hit])
    assert is_confident([good_pt])
    monkeypatch.setenv("CONFIDENCE_THRESHOLD", "0.50")
    assert is_confident([anisotropic_ood])


def test_clean_wikitext_preserves_headings_for_breadcrumbs():
    from ser.chunk import create_chunks, parse_heading
    from ser.dump import clean_wikitext

    raw = (
        "Apollo 11 landed humans on the Moon in 1969.\n"
        "Inline check x == y == z stays intact.\n"
        "== Mission background ==\n"
        "In 1961 Kennedy announced the goal.\n"
        "=== '''Spacecraft''' ===\n"
        "The spacecraft had three parts.\n"
        "==History===\n"
        "Later missions continued the program.\n"
        "== ==\n"
        "== References ==\n"
        "{{reflist}}\n"
    )
    cleaned = clean_wikitext(raw)
    assert "x == y == z" in cleaned
    chunks = create_chunks(Document("1", "Apollo 11", "https://simple.wikipedia.org/wiki/Apollo_11", cleaned))
    breadcrumbs = [c.breadcrumb for c in chunks]
    assert breadcrumbs == [
        "Apollo 11",
        "Apollo 11 > Mission background",
        "Apollo 11 > Mission background > Spacecraft",
        "Apollo 11 > History",
    ]
    assert all("==" not in c.text or "x == y == z" in c.text for c in chunks)
    assert parse_heading("== ==") is None
    assert parse_heading("#   ") is None


def test_orphan_chunk_cleanup_and_remove(tmp_path, monkeypatch):
    monkeypatch.setenv("QDRANT_STORAGE", "local")
    monkeypatch.setenv("QDRANT_LOCAL_PATH", str(tmp_path / "qdb"))
    monkeypatch.setenv("QDRANT_COLLECTION", "test_col")

    client = get_storage_client("local")
    init_collection(client, collection_name="test_col")

    long_text = "# Notes\n\n" + ("Alpha paragraph with details about astronomy.\n\n" * 40) + "\n\nZEBRA_ORPHAN_TOKEN_999"
    doc_v1 = Document(
        page_id="doc-notes",
        title="Notes",
        url="file:///notes.md",
        text=long_text,
        source_type="markdown",
        content_hash="v1",
    )
    cnt1 = index_documents([doc_v1], client=client, collection_name="test_col", quiet=True)
    assert cnt1 >= 2

    doc_v2 = Document(
        page_id="doc-notes",
        title="Notes",
        url="file:///notes.md",
        text="# Notes\n\nShort updated summary about astronomy.",
        source_type="markdown",
        content_hash="v2",
    )
    cnt2 = index_documents([doc_v2], client=client, collection_name="test_col", quiet=True)
    assert cnt2 == 1
    assert client.count(collection_name="test_col", exact=True).count == 1

    listed = list_documents(client, collection_name="test_col")
    assert len(listed) == 1
    assert listed[0]["chunks"] == 1

    matches = find_matching_doc_ids(client, "notes.md", collection_name="test_col")
    assert len(matches) == 1
    deleted = delete_document_points(client, [matches[0]["doc_id"]], collection_name="test_col")
    assert deleted == 1
    assert client.count(collection_name="test_col", exact=True).count == 0


def test_federated_ask_both_local_and_cloud_fallback(tmp_path, monkeypatch):
    monkeypatch.setenv("QDRANT_STORAGE", "both")
    monkeypatch.setenv("QDRANT_LOCAL_PATH", str(tmp_path / "qdb"))
    monkeypatch.setenv("QDRANT_LOCAL_COLLECTION", "personal_docs")
    monkeypatch.setenv("QDRANT_COLLECTION", "simple_wiki")
    monkeypatch.setenv("QDRANT_URL", "https://unreachable.invalid:6333")
    monkeypatch.setenv("QDRANT_PUBLIC_API_KEY", "ro-public")

    local_client = get_storage_client("local")
    init_collection(local_client, collection_name="personal_docs")
    doc = Document(
        page_id="local-1",
        title="My Lab Notes",
        url="file:///lab.md",
        text="# My Lab Notes\n\nQuantum tunneling experiments ran at 4 Kelvin in chamber B.",
        source_type="markdown",
        content_hash="lab1",
    )
    index_documents([doc], client=local_client, collection_name="personal_docs", quiet=True)

    results, warnings = federated_ask("Quantum tunneling chamber B", k=3, scope="all")
    assert len(results) == 1
    assert results[0].payload["_source"] == "local"
    assert len(warnings) == 1
    assert "Cloud source unavailable" in warnings[0]


def test_empty_and_tiny_text_files_do_not_index(tmp_path):
    empty = tmp_path / "empty.txt"
    empty.write_text("", encoding="utf-8")
    tiny = tmp_path / "tiny.txt"
    tiny.write_text("hi", encoding="utf-8")
    assert extract_text_file(empty).text == ""
    assert extract_text_file(tiny).text == ""


def test_directory_ingest_skips_corrupt_file(tmp_path):
    (tmp_path / "good.txt").write_text("Valid content with plenty of factual information here.", encoding="utf-8")
    (tmp_path / "corrupt.pdf").write_bytes(b"not a valid pdf header")
    warnings_out: list[str] = []
    res, docs = resolve_target(str(tmp_path), warnings_out=warnings_out)
    assert res == "directory"
    assert len(docs) == 1
    assert docs[0].title == "good.txt"
    assert len(warnings_out) == 1
    assert "corrupt.pdf" in warnings_out[0]


def test_web_ssrf_blocks_loopback_and_private():
    for bad in ("http://127.0.0.1:8080/admin", "http://169.254.169.254/latest/meta-data/", "http://localhost/test", "file:///etc/passwd"):
        with pytest.raises(ValueError):
            validate_public_url(bad)


def test_cli_markup_escape_and_error_exit_codes(tmp_path, monkeypatch):
    monkeypatch.setenv("QDRANT_STORAGE", "local")
    monkeypatch.setenv("QDRANT_LOCAL_PATH", str(tmp_path / "qdb"))
    monkeypatch.setenv("QDRANT_COLLECTION", "test_col")

    bad_file = tmp_path / "evil [bold red] file.txt"
    bad_file.write_text("Text containing [/bold] and [red]unclosed tags for markup safety testing.", encoding="utf-8")

    monkeypatch.setattr(sys, "argv", ["ser", "add", str(bad_file)])
    ser.main()  # Should not raise MarkupError

    monkeypatch.setattr(sys, "argv", ["ser", "search", "[/bold] markup safety"])
    ser.main()  # Should not raise MarkupError

    monkeypatch.setattr(sys, "argv", ["ser", "--unknown-flag"])
    with pytest.raises(SystemExit) as exc:
        ser.main()
    assert exc.value.code == 1

    monkeypatch.setattr(sys, "argv", ["ser", "search"])
    with pytest.raises(SystemExit) as exc2:
        ser.main()
    assert exc2.value.code == 1


def test_mcp_index_article_silent_stdout_and_blocks_cloud_by_default(tmp_path, monkeypatch, capsys):
    from ser import mcp_server

    monkeypatch.setenv("QDRANT_STORAGE", "both")
    monkeypatch.setenv("QDRANT_LOCAL_PATH", str(tmp_path / "qdb"))
    monkeypatch.setenv("QDRANT_LOCAL_COLLECTION", "personal_docs")
    monkeypatch.delenv("SER_MCP_ALLOW_CLOUD_WRITE", raising=False)

    blocked = mcp_server.index_article("Gravity", target="cloud")
    assert "disabled" in blocked.lower()

    fake_doc = Document(
        page_id="wiki-1",
        title="Gravity",
        url="https://simple.wikipedia.org/wiki/Gravity",
        text="# Gravity\n\nGravity is a natural phenomenon by which all things with mass are brought toward one another.",
        source_type="wiki",
        content_hash="grav1",
    )
    with patch("ser.mcp_server.fetch_wiki_article", return_value=fake_doc):
        out = mcp_server.index_article("Gravity", target="local")
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "Successfully indexed" in out


def test_ollama_down_raises_clean_generation_error(monkeypatch):
    monkeypatch.setenv("OLLAMA_HOST", "http://127.0.0.1:59999")
    monkeypatch.setenv("OLLAMA_MODEL", "llama3.2:3b")
    pt = models.ScoredPoint(
        id="1",
        version=0,
        score=0.9,
        payload={"title": "Test", "url": "https://example.com", "text": "Facts here."},
    )
    with pytest.raises(GenerationError, match="Could not connect to Ollama"):
        list(stream_answer("What?", [pt]))


def test_uppercase_h_hybrid_flag_and_subcommand_help(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("QDRANT_STORAGE", "cloud")
    monkeypatch.setenv("QDRANT_CLOUD_MANAGEMENT_KEY", "secret-mgmt-key")
    monkeypatch.setenv("QDRANT_CLOUD_ACCOUNT_ID", "bad-uuid")
    monkeypatch.setattr(sys, "argv", ["ser", "search", "gravity", "-h"])
    ser.main()
    assert "Available Commands" in capsys.readouterr().out

    from ser.cli import _extract_search_flags
    clean, hybrid, scope = _extract_search_flags(["solar", "panels", "-H"], reject_unknown=True)
    assert clean == ["solar", "panels"]
    assert hybrid is True
    assert scope == "all"

    clean_def, hybrid_def, scope_def = _extract_search_flags(["solar", "panels"], reject_unknown=True)
    assert clean_def == ["solar", "panels"]
    assert hybrid_def is True
    assert scope_def == "all"

    clean_d, hybrid_d, scope_d = _extract_search_flags(["solar", "--dense"], reject_unknown=True)
    assert clean_d == ["solar"]
    assert hybrid_d is False
    assert scope_d == "all"

    with pytest.raises(ValueError, match="Unknown flag: --rerank"):
        _extract_search_flags(["solar", "--rerank"], reject_unknown=True)


def test_placeholder_private_key_falls_back_to_public_key(monkeypatch):
    monkeypatch.setenv("QDRANT_API_KEY", "your-api-key-here")
    monkeypatch.setenv("QDRANT_PUBLIC_API_KEY", "public-ro-key")
    assert get_cloud_api_key(read_only=False) == "public-ro-key"
    assert get_cloud_api_key(read_only=True) == "public-ro-key"


def test_redirect_ssrf_is_blocked_before_connecting_to_loopback(monkeypatch):
    import httpx
    from ser.ingest.handlers.web import extract_web_url

    calls = []

    def fake_stream(method, url, **kwargs):
        calls.append(url)
        assert kwargs.get("follow_redirects") is False

        class _Resp:
            is_redirect = True
            headers = {"location": "http://127.0.0.1:9999/latest/meta-data/"}
            encoding = "utf-8"

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        return _Resp()

    monkeypatch.setattr("ser.ingest.handlers.web.validate_public_url", lambda u: (_ for _ in ()).throw(ValueError("blocked")) if "127.0.0.1" in u else None)
    monkeypatch.setattr(httpx, "stream", fake_stream)
    with pytest.raises(ValueError, match="blocked"):
        extract_web_url("https://public.example.com/start")
    assert calls == ["https://public.example.com/start"]


def test_list_respects_cloud_mode_and_mcp_invalid_scope(monkeypatch):
    from ser import mcp_server

    monkeypatch.setenv("QDRANT_STORAGE", "cloud")
    monkeypatch.setenv("QDRANT_URL", "https://unreachable.invalid:6333")
    monkeypatch.setattr(sys, "argv", ["ser", "list"])
    with pytest.raises(SystemExit) as exc:
        ser.main()
    assert exc.value.code == 1

    msg = mcp_server.search_wikipedia("gravity", scope="bogus")
    assert "Invalid scope" in msg


def test_extract_image_file_ollama_passes_host_without_type_error(tmp_path, monkeypatch):
    from ser.ingest.handlers.vision import extract_image_file

    img = tmp_path / "diagram.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\nfake")
    monkeypatch.setenv("OLLAMA_HOST", "http://127.0.0.1:11435")
    monkeypatch.setenv("VISION_BACKEND", "auto")

    seen = {}

    class _FakeResp:
        status_code = 200

        def json(self):
            return {"response": "Flowchart showing solar power input."}

    def fake_post(url, json=None, timeout=None):
        seen["url"] = url
        seen["model"] = json.get("model")
        return _FakeResp()

    with (
        patch("ser.ingest.handlers.vision.check_ollama_vision", return_value=(True, "moondream:latest")),
        patch("ser.ingest.handlers.vision.httpx.post", side_effect=fake_post),
    ):
        doc = extract_image_file(img)

    assert seen["url"] == "http://127.0.0.1:11435/api/generate"
    assert seen["model"] == "moondream:latest"
    assert "Flowchart showing solar power input." in doc.text

