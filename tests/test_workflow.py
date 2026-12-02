from pathlib import Path


def test_daily_schedule_starts_early_to_target_7am_delivery() -> None:
    workflow = Path(".github/workflows/daily-digest.yml").read_text(encoding="utf-8")

    for cron in ("5 0 * * *", "25 0 * * *", "45 0 * * *"):
        assert f'cron: "{cron}"' in workflow
    assert workflow.count('timezone: "America/New_York"') == 3
    assert "cancel-in-progress: false" in workflow


def test_external_scheduler_dispatch_counts_as_the_daily_delivery() -> None:
    workflow = Path(".github/workflows/daily-digest.yml").read_text(encoding="utf-8")

    assert "      scheduled:\n" in workflow
    assert "(github.event_name == 'workflow_dispatch' && inputs.scheduled)" in workflow
    assert workflow.count("inputs.dry_run && !inputs.scheduled") == 4
