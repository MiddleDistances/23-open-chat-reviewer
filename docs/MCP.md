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

## Optional private HTTP transport

Keep stdio for local agents. For a trusted single-user machine with an existing
authenticated tunnel, launch the MCP service with this command.

```bash
scripts/chatreview-mcp.sh --transport streamable-http --port 18766
```

Point the tunnel at `http://127.0.0.1:18766/mcp`. HTTP listens on loopback
only. The local listener has no independent authentication. Local processes
can read archive data. Keep the tunnel's authentication enabled, avoid shared
hosts and never publish the socket directly. Keep credentials outside Git.

Stateless requests share four worker slots per process. Further calls wait
for a slot. The existing database pool has eight connections. The workers
keep blocking database operations off the HTTP event loop. This does not
change remote gateway quotas or bound the duration of a single SQL query.

### Guard startup with systemd

The example assumes existing user units named `open-chat-reviewer-mcp.service`
and `open-chat-reviewer-tunnel.service`, the port above and a loopback tunnel
health endpoint at `http://127.0.0.1:18767/readyz` returning HTTP 200 and
`ready`. Configure those units and the authenticated tunnel separately.
The increasing restart delay uses systemd 254 or newer.

```bash
install -Dm600 src/chatreview/mcp_readiness.py \
  ~/.local/libexec/open-chat-reviewer/readiness.py
install -Dm600 deploy/systemd/mcp/30-readiness.conf \
  ~/.config/systemd/user/open-chat-reviewer-tunnel.service.d/30-readiness.conf
systemctl --user daemon-reload
systemctl --user restart open-chat-reviewer-tunnel.service
journalctl --user -u open-chat-reviewer-tunnel.service -n 20
```

Systemd ordering alone can start discovery before the MCP listener accepts
connections. The first check verifies initialization and the tools capability.
The second rejects a running tunnel that failed startup. Each check tries up
to 20 times before systemd retries with backoff. These checks run at startup.
Verify delivery with an authenticated search through the tunnel. A local
readiness response cannot establish gateway availability.

### Optional ongoing polling check

For clients that expose the Prometheus metric
`commands_poll_last_successful_timestamp_seconds` on the same loopback port,
install the user timer after configuring startup checks.

```bash
install -Dm600 src/chatreview/tunnel_watch.py \
  ~/.local/libexec/open-chat-reviewer/tunnel_watch.py
install -m600 deploy/systemd/mcp/open-chat-reviewer-tunnel-watch.{service,timer} \
  ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now open-chat-reviewer-tunnel-watch.timer
```

Every two minutes it checks services active for at least ten minutes. Two
checks fifteen seconds apart must both report failed readiness, unreachable
health endpoints or a poll age over four minutes before a restart. A manual
stop stays stopped. Missing metric names report an error for investigation.
