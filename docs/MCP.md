# Let your coding agent search the archive

Open Chat Reviewer includes an optional, local, read-only MCP server. It lets an
agent find conversations, search exact archived text, open a bounded evidence
trace, and inspect recent work summaries. It cannot run SQL or change archive data.

Install the optional dependency once on the computer that can reach PostgreSQL:

```bash
uv sync --extra mcp
```

Use this repository script as the stdio MCP command:

```text
/absolute/path/to/23-open-chat-reviewer/scripts/chatreview-mcp.sh
```

The script loads `.chatreview/archive.env`; credentials stay in that ignored,
machine-local file. All eight tools run in read-only transactions and advertise
read-only MCP annotations:

- `archive_status` — source, session, event, and provider counts
- `list_projects` — discover canonical project names, session counts, providers, and latest activity for scoped filters
- `find_prior_work` — compact, deduplicated, grouped evidence discovery (preferred over full-text search; supports `mode="lexical"`, `"hybrid"`, or `"semantic"` with automatic lexical fallback)
- `read_prior_work` — bounded original anchor evidence and surrounding event neighborhood with explicit continuation offsets and any human annotations
- `search_archive` — exact lexical search with session and provenance metadata
- `find_conversations` — list/filter sessions by provider, project, date range (`date_from` / `date_to`), title, or working path
- `get_conversation_trace` — bounded chronological evidence trace for one session
- `get_recent_work` — recent model-authored resume cards, optionally filtered by `project`

`get_recent_work` may contain model-authored guidance. Treat it as a navigation
aid and confirm consequential claims against `read_prior_work` or `get_conversation_trace`.
See [Compact agent recall](COMPACT_RECALL.md) for discovery and context budgets.
