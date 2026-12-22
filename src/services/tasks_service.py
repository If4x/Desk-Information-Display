"""Hybrid Tasks & Chores service (local recurring SQLite chores + iOS Shortcut webhook + optional pyicloud)."""

from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Optional

from src.models import ICloudConfig, TaskItem
from src.services.icloud_calendar import fetch_caldav_reminders
from src.storage import Storage

logger = logging.getLogger(__name__)


def _local_chore_applies_today(task: TaskItem, today: date) -> bool:
    rec = task.recurrence
    weekday = today.weekday()  # 0=Mon..6=Sun
    if rec == "daily":
        return True
    if rec == "weekdays":
        return weekday < 5
    if rec == "weekends":
        return weekday >= 5
    if rec == "weekly":
        if not task.days_of_week:
            return True
        return weekday in task.days_of_week
    # "once"
    if not task.due_date:
        return True
    try:
        due = date.fromisoformat(task.due_date)
        return due <= today
    except ValueError:
        return True


def _synced_task_applies_today(task: TaskItem, today: date) -> bool:
    if not task.due_date:
        return True
    try:
        due = date.fromisoformat(task.due_date[:10])
        return due <= today
    except ValueError:
        return True


class TasksService:
    def __init__(self, storage: Storage) -> None:
        self.storage = storage
        self._pyicloud_api: Any = None
        self._pyicloud_needs_2fa: bool = False

    def get_todays_tasks(self, today: Optional[date] = None) -> list[TaskItem]:
        ref = today or date.today()
        local = [t for t in self.storage.list_local_chores(ref) if _local_chore_applies_today(t, ref)]
        synced = [t for t in self.storage.list_synced_tasks() if _synced_task_applies_today(t, ref)]
        combined = local + synced
        combined.sort(key=lambda t: (t.completed, -t.priority, t.due_time or "99:99", t.title.lower()))
        return combined

    def get_tasks_for_scope(self, scope: str = "today", now_date: Optional[date] = None) -> list[TaskItem]:
        """Return tasks for 'today', 'tomorrow', or 'all'."""
        ref = now_date or date.today()
        s = (scope or "today").strip().lower()
        if s in ("tomorrow", "tmrw", "tmw", "+1"):
            target = ref + timedelta(days=1)
            local = [t for t in self.storage.list_local_chores(target) if _local_chore_applies_today(t, target)]
            synced = [
                t
                for t in self.storage.list_synced_tasks()
                if not t.due_date or t.due_date[:10] == target.isoformat()
            ]
            combined = local + synced
        elif s in ("all", "everything", "week"):
            combined = self.storage.list_local_chores(ref) + self.storage.list_synced_tasks()
        else:
            return self.get_todays_tasks(ref)
        combined.sort(key=lambda t: (t.completed, -t.priority, t.due_time or "99:99", t.title.lower()))
        return combined

    def ingest_webhook_tasks(self, raw_items: list[dict[str, Any]]) -> int:
        """Accept task payloads from an Apple Shortcuts automation pushing iCloud Reminders."""
        parsed: list[TaskItem] = []
        for item in raw_items:
            title = str(item.get("title") or item.get("name") or "").strip()
            if not title:
                continue
            due_date = item.get("due_date") or item.get("dueDate")
            if isinstance(due_date, str) and len(due_date) >= 10:
                due_date = due_date[:10]
            else:
                due_date = None
            due_time = item.get("due_time") or item.get("dueTime")
            if isinstance(due_time, str) and len(due_time) >= 5:
                due_time = due_time[:5]
            else:
                due_time = None

            parsed.append(
                TaskItem(
                    id=str(item.get("id") or f"wh-{uuid.uuid4().hex[:10]}"),
                    title=title,
                    notes=str(item.get("notes") or ""),
                    source="webhook",
                    due_date=due_date,
                    due_time=due_time,
                    completed=bool(item.get("completed", False)),
                    priority=int(item.get("priority", 0) or 0),
                    list_name=str(item.get("list_name") or item.get("list") or "iCloud"),
                )
            )
        return self.storage.replace_synced_tasks("webhook", parsed)

    @property
    def pyicloud_needs_2fa(self) -> bool:
        return self._pyicloud_needs_2fa

    def _sync_pyicloud_blocking(self, config: ICloudConfig) -> tuple[int, str]:
        try:
            from pyicloud import PyiCloudService  # type: ignore[import-not-found]
        except ImportError:
            return 0, "pyicloud is not installed (optional). Install with 'pip install pyicloud'."

        if not config.username or not config.pyicloud_password:
            return 0, "iCloud username and Apple ID password are required for pyicloud."

        cookie_dir = self.storage.db_path.parent / "pyicloud_session"
        cookie_dir.mkdir(parents=True, exist_ok=True)
        api = self._pyicloud_api or PyiCloudService(
            config.username,
            config.pyicloud_password,
            cookie_directory=str(cookie_dir),
        )
        self._pyicloud_api = api
        if api.requires_2fa:
            self._pyicloud_needs_2fa = True
            return 0, "2FA code required — enter the 6-digit Apple verification code in Settings."

        self._pyicloud_needs_2fa = False
        tasks: list[TaskItem] = []
        reminders_svc = getattr(api, "reminders", None)
        if reminders_svc is None:
            return 0, "pyicloud reminders service unavailable on this account."

        reminders_svc.refresh()
        for list_name, items in getattr(reminders_svc, "lists", {}).items():
            for rem in items:
                title = str(rem.get("title") or "").strip()
                if not title:
                    continue
                due_arr = rem.get("dueDate")
                due_date = None
                due_time = None
                if isinstance(due_arr, list) and len(due_arr) >= 4:
                    due_date = f"{due_arr[1]:04d}-{due_arr[2]:02d}-{due_arr[3]:02d}"
                    if len(due_arr) >= 6 and due_arr[4] is not None:
                        due_time = f"{due_arr[4]:02d}:{due_arr[5]:02d}"
                tasks.append(
                    TaskItem(
                        id=str(rem.get("guid") or f"pi-{uuid.uuid4().hex[:10]}"),
                        title=title,
                        notes=str(rem.get("desc") or ""),
                        source="pyicloud",
                        due_date=due_date,
                        due_time=due_time,
                        completed=bool(rem.get("completedDate")),
                        priority=int(rem.get("priority") or 0),
                        list_name=str(list_name),
                    )
                )

        count = self.storage.replace_synced_tasks("pyicloud", tasks)
        return count, f"Synced {count} reminders via pyicloud."

    async def sync_caldav_reminders(self, config: ICloudConfig) -> int:
        if not config.caldav_enabled or not config.caldav_reminders_enabled:
            return 0
        tasks = await fetch_caldav_reminders(config)
        return self.storage.replace_synced_tasks("caldav", tasks)

    async def sync_pyicloud(self, config: ICloudConfig) -> tuple[int, str]:
        if not config.pyicloud_enabled:
            return 0, "pyicloud sync is disabled."
        return await asyncio.to_thread(self._sync_pyicloud_blocking, config)

    def submit_pyicloud_2fa(self, code: str) -> tuple[bool, str]:
        if self._pyicloud_api is None:
            return False, "No active pyicloud session awaiting 2FA."
        ok = self._pyicloud_api.validate_2fa_code(code.strip())
        if ok:
            self._pyicloud_needs_2fa = False
            try:
                if not self._pyicloud_api.is_trusted_session:
                    self._pyicloud_api.trust_session()
            except Exception:
                pass
            return True, "2FA verified and session trusted."
        return False, "Invalid 2FA code."
