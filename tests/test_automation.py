from __future__ import annotations

from datetime import UTC, datetime

from chatreview.automation import automation_status
from chatreview.db import database
from chatreview.episodes import EpisodeBuilder
from chatreview.ingest import Ingestor
from chatreview.providers import ClaudeAdapter, CodexAdapter
from chatreview.timesheets import build_timesheet


def test_automation_status_separates_freshness_from_review_readiness(corpus) -> None:
    settings, _, _ = corpus
    Ingestor(
        settings,
        [CodexAdapter(settings.codex_root), ClaudeAdapter(settings.claude_root)],
    ).run()

    with database(settings.database_url, read_only=True) as connection:
        before = automation_status(connection)

    assert before["refresh"]["needs_episodes"] is True
    assert before["refresh"]["needs_timesheet"] is True
    assert before["activities"]["total"] == 0
    assert not any("activity catalog" in warning for warning in before["warnings"])

    EpisodeBuilder(settings).run()
    with database(settings.database_url) as connection:
        build_timesheet(connection, cutoff=datetime(2026, 7, 19, tzinfo=UTC))
    with database(settings.database_url, read_only=True) as connection:
        after = automation_status(connection)

    assert after["episodes"]["fresh"] is True
    assert after["timesheet"]["fresh"] is True
    assert after["refresh"]["needs_episodes"] is False
    assert after["refresh"]["needs_timesheet"] is False
    assert after["status"] == "healthy"


def test_semantic_status_orders_by_completed_at_before_started_at(corpus) -> None:
    settings, _, _ = corpus
    with database(settings.database_url) as connection:
        connection.execute(
            """
            INSERT INTO semantic_runs(
                run_key, profile, model_name, model_revision, dimensions,
                window_chars, overlap_events, corpus_fingerprint, derivation_version,
                status, is_active, config_json, expected_count, chunk_count,
                started_at, completed_at, error
            ) VALUES
            (
                'conv-active', 'conversation', 'm', 'r', 512, 1000, 1, 'fp1', 6,
                'complete', true, '{}'::jsonb, 10, 10,
                '2026-08-03T00:00:00Z', '2026-12-20T00:00:00Z', NULL
            ),
            (
                'conv-pruned', 'conversation', 'm', 'r', 512, 1000, 1, 'fp0', 6,
                'failed', false, '{}'::jsonb, 5, 5,
                '2026-08-23T00:00:00Z', NULL, 'abandoned build pruned'
            )
            """
        )
        connection.commit()

    with database(settings.database_url, read_only=True) as connection:
        report = automation_status(connection)

    conv = report["semantic"]["conversation"]
    assert conv["latest_attempt_status"] == "complete"
    assert conv["latest_attempt"]["run_key"] == "conv-active"
    assert not any("attempt failed" in warning for warning in report["warnings"])
