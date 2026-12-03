from pathlib import Path


def test_delivery_is_started_only_by_the_external_scheduler() -> None:
    workflow = Path(".github/workflows/daily-digest.yml").read_text(encoding="utf-8")

    assert "schedule:" not in workflow
    assert "cron:" not in workflow
    assert "cancel-in-progress: false" in workflow
    assert "ref: main" in workflow


def test_external_scheduler_dispatch_counts_as_the_daily_delivery() -> None:
    workflow = Path(".github/workflows/daily-digest.yml").read_text(encoding="utf-8")

    assert "      scheduled:\n" in workflow
    assert "(github.event_name == 'workflow_dispatch' && inputs.scheduled)" in workflow
    assert workflow.count("inputs.dry_run && !inputs.scheduled") == 4
