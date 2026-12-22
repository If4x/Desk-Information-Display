"""Unit tests for SQLite persistence, recurring chores, and hybrid webhook ingestion."""

from __future__ import annotations

from datetime import date
from pathlib import Path

from src.services.tasks_service import TasksService
from src.storage import Storage


def test_local_chores_recurrence_and_toggle(tmp_path: Path) -> None:
    storage = Storage(tmp_path / "test.db")
    svc = TasksService(storage)

    # Monday = 0, Saturday = 5
    monday = date(2026, 12, 21)
    saturday = date(2026, 12, 26)

    c_wkday = storage.add_local_chore("Weekday standup prep", recurrence="weekdays")
    c_wkend = storage.add_local_chore("Weekend grocery run", recurrence="weekends")
    c_mon = storage.add_local_chore("Monday bins out", recurrence="weekly", days_of_week=[0])

    mon_titles = {t.title for t in svc.get_todays_tasks(monday)}
    sat_titles = {t.title for t in svc.get_todays_tasks(saturday)}

    assert "Weekday standup prep" in mon_titles
    assert "Monday bins out" in mon_titles
    assert "Weekend grocery run" not in mon_titles

    assert "Weekend grocery run" in sat_titles
    assert "Weekday standup prep" not in sat_titles
    assert "Monday bins out" not in sat_titles

    # Toggle completion
    toggled = storage.toggle_local_chore(c_wkday.id)
    assert toggled is not None and toggled.completed is True

    # Delete chore
    assert storage.delete_local_chore(c_mon.id) is True
    assert storage.delete_local_chore(c_wkend.id) is True


def test_webhook_sync_replaces_previous_webhook_tasks(tmp_path: Path) -> None:
    storage = Storage(tmp_path / "test.db")
    svc = TasksService(storage)

    count1 = svc.ingest_webhook_tasks(
        [
            {"title": "iCloud Reminder 1", "due_time": "09:00"},
            {"title": "iCloud Reminder 2", "notes": "Important"},
        ]
    )
    assert count1 == 2
    assert len(storage.list_synced_tasks()) == 2

    # Second webhook replaces previous webhook batch cleanly
    count2 = svc.ingest_webhook_tasks([{"title": "Only Remaining Reminder"}])
    assert count2 == 1
    synced = storage.list_synced_tasks()
    assert len(synced) == 1
    assert synced[0].title == "Only Remaining Reminder"
