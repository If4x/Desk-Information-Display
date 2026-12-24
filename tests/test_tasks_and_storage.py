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


def test_telegram_per_chat_print_limits_hour_day_week(tmp_path: Path) -> None:
    from datetime import datetime, timedelta
    from src.models import ChatPrintLimit, TelegramConfig
    from src.services.telegram_bot import check_chat_print_limit, get_chat_limit_usage

    storage = Storage(tmp_path / "test.db")
    cfg = TelegramConfig(
        allowed_chat_ids=[1001, 2002, 3003],
        chat_print_limits=[
            ChatPrintLimit(chat_id=1001, label="Guest Hourly", max_prints=2, period="hour"),
            ChatPrintLimit(chat_id=2002, label="Friend Daily", max_prints=2, period="day"),
            ChatPrintLimit(chat_id=3003, label="Group Weekly", max_prints=3, period="week"),
            ChatPrintLimit(chat_id=4004, label="Disabled Rule", max_prints=1, period="day", enabled=False),
        ],
    )

    # Wednesday 2026-12-23 14:30
    now = datetime(2026, 12, 23, 14, 30, 0)

    # Unlisted chat (9999) and disabled rule (4004) are unlimited
    storage.record_telegram_print(9999, "text", now=now)
    storage.record_telegram_print(4004, "text", now=now)
    assert check_chat_print_limit(storage, cfg, 9999, now=now) == (True, None)
    assert check_chat_print_limit(storage, cfg, 4004, now=now) == (True, None)

    # Hourly rolling window (chat 1001, limit 2/hour)
    storage.record_telegram_print(1001, "text", now=now - timedelta(minutes=70))  # expired
    storage.record_telegram_print(1001, "text", now=now - timedelta(minutes=30))
    assert check_chat_print_limit(storage, cfg, 1001, now=now)[0] is True
    storage.record_telegram_print(1001, "/maze", now=now - timedelta(minutes=5))
    ok, msg = check_chat_print_limit(storage, cfg, 1001, now=now)
    assert ok is False and msg is not None and "2/2 per hour" in msg and "30 min" in msg
    # After 31 more minutes, oldest in-window print falls off -> allowed again
    assert check_chat_print_limit(storage, cfg, 1001, now=now + timedelta(minutes=31))[0] is True

    # Calendar day window (chat 2002, limit 2/day)
    storage.record_telegram_print(2002, "text", now=now - timedelta(days=1))  # yesterday
    storage.record_telegram_print(2002, "text", now=now - timedelta(hours=3))
    storage.record_telegram_print(2002, "photo", now=now - timedelta(minutes=1))
    ok_d, msg_d = check_chat_print_limit(storage, cfg, 2002, now=now)
    assert ok_d is False and msg_d is not None and "2/2 per day" in msg_d
    # Next day 00:05 resets cleanly
    assert check_chat_print_limit(storage, cfg, 2002, now=datetime(2026, 12, 24, 0, 5))[0] is True

    # Calendar week window (chat 3003, limit 3/week, Monday=Dec 21)
    storage.record_telegram_print(3003, "text", now=datetime(2026, 12, 20, 23, 0))  # last Sunday
    storage.record_telegram_print(3003, "text", now=datetime(2026, 12, 21, 8, 0))   # Mon
    storage.record_telegram_print(3003, "text", now=datetime(2026, 12, 22, 9, 0))   # Tue
    storage.record_telegram_print(3003, "text", now=datetime(2026, 12, 23, 10, 0))  # Wed
    ok_w, msg_w = check_chat_print_limit(storage, cfg, 3003, now=now)
    assert ok_w is False and msg_w is not None and "3/3 per week" in msg_w
    # Next Monday resets cleanly
    assert check_chat_print_limit(storage, cfg, 3003, now=datetime(2026, 12, 28, 0, 1))[0] is True

    # Usage summary + manual reset
    usage = get_chat_limit_usage(storage, cfg, now=now)
    u2002 = next(u for u in usage if u["chat_id"] == 2002)
    assert u2002["used"] == 2 and u2002["remaining"] == 0 and u2002["exceeded"] is True
    assert storage.clear_telegram_print_usage(chat_id=2002) >= 2
    assert check_chat_print_limit(storage, cfg, 2002, now=now)[0] is True
