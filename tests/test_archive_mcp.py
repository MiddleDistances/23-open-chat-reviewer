from __future__ import annotations

from chatreview.archive_mcp import ArchiveReader
from chatreview.ingest import Ingestor
from chatreview.providers import ClaudeAdapter, CodexAdapter


def test_archive_reader_is_bounded_and_read_only(corpus) -> None:
    settings, _, _ = corpus
    Ingestor(
        settings,
        [CodexAdapter(settings.codex_root), ClaudeAdapter(settings.claude_root)],
    ).run()
    reader = ArchiveReader(settings.database_url)

    status = reader.status()
    sessions = reader.sessions(limit=500)

    assert status["sessions"] >= 1
    assert 1 <= len(sessions) <= 50
    assert settings.database_url not in repr(status)
    assert settings.database_url not in repr(sessions)
    assert reader.trace(sessions[0]["id"])["session"]["id"] == sessions[0]["id"]


def test_http_searches_overlap(monkeypatch) -> None:
    import asyncio
    import threading

    import pytest

    fastmcp = pytest.importorskip("mcp.server.fastmcp")
    from chatreview.archive_mcp import main

    barrier = threading.Barrier(2, timeout=2)

    def search(self, query: str) -> list[dict]:
        barrier.wait()
        return [{"query": query}]

    async def exercise(server):
        await asyncio.gather(*(server.call_tool("search_archive", {"query": query}) for query in ("a", "b")))

    monkeypatch.setenv("CHATREVIEW_DATABASE_URL", "unused")
    monkeypatch.setattr(ArchiveReader, "search", search)
    monkeypatch.setattr(fastmcp.FastMCP, "run", lambda self, transport: asyncio.run(exercise(self)))
    main(["--transport", "streamable-http"])


def test_http_preserves_stdio_contract(monkeypatch) -> None:
    import asyncio

    import pytest

    fastmcp = pytest.importorskip("mcp.server.fastmcp")
    from chatreview.archive_mcp import main

    schemas = {}

    def capture(server, transport):
        tools = asyncio.run(server.list_tools())
        assert all(tool.annotations.readOnlyHint for tool in tools)
        schemas[transport] = {tool.name: (tool.inputSchema, tool.outputSchema) for tool in tools}
        if transport == "streamable-http":
            assert server.settings.host == "127.0.0.1"
            assert server.settings.port == 18766
            assert server.settings.stateless_http
            assert server.settings.transport_security.enable_dns_rebinding_protection

    monkeypatch.setenv("CHATREVIEW_DATABASE_URL", "unused")
    monkeypatch.setattr(fastmcp.FastMCP, "run", capture)
    main([])
    main(["--transport", "streamable-http", "--port", "18766"])
    assert "search_archive" in schemas["stdio"]
    assert schemas["stdio"] == schemas["streamable-http"]
