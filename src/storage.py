"""SQLite persistence layer for settings, chores, synced tasks, print history, and error logs."""

from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Optional

from src.models import CommandParameter, CommandTemplate, ErrorRecord, PrintJobRecord, TaskItem


class Storage:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS app_settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS local_chores (
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    notes TEXT DEFAULT '',
                    recurrence TEXT DEFAULT 'daily',
                    days_of_week TEXT DEFAULT '[]',
                    due_date TEXT,
                    due_time TEXT,
                    completed INTEGER DEFAULT 0,
                    completed_date TEXT,
                    priority INTEGER DEFAULT 0,
                    list_name TEXT DEFAULT 'Chores',
                    source TEXT DEFAULT 'local',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS synced_tasks (
                    id TEXT PRIMARY KEY,
                    source TEXT NOT NULL,
                    title TEXT NOT NULL,
                    notes TEXT DEFAULT '',
                    due_date TEXT,
                    due_time TEXT,
                    completed INTEGER DEFAULT 0,
                    priority INTEGER DEFAULT 0,
                    list_name TEXT DEFAULT 'Reminders',
                    synced_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS print_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TEXT NOT NULL,
                    source TEXT NOT NULL,
                    title TEXT NOT NULL,
                    preview_file TEXT NOT NULL,
                    success INTEGER DEFAULT 1,
                    error_message TEXT DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS error_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TEXT NOT NULL,
                    component TEXT NOT NULL,
                    level TEXT NOT NULL,
                    message TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS command_templates (
                    id TEXT PRIMARY KEY,
                    command TEXT UNIQUE NOT NULL,
                    name TEXT NOT NULL,
                    description TEXT DEFAULT '',
                    usage TEXT DEFAULT '',
                    enabled INTEGER DEFAULT 1,
                    header_title TEXT DEFAULT '',
                    header_subtitle TEXT DEFAULT '',
                    show_date INTEGER DEFAULT 1,
                    divider_style TEXT DEFAULT 'dashed',
                    font_scale REAL DEFAULT 1.0,
                    footer_text TEXT DEFAULT '',
                    parameters_json TEXT DEFAULT '[]',
                    body TEXT DEFAULT '',
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS telegram_print_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id INTEGER NOT NULL,
                    timestamp TEXT NOT NULL,
                    command TEXT DEFAULT ''
                );

                CREATE INDEX IF NOT EXISTS idx_tg_print_chat_ts
                    ON telegram_print_events (chat_id, timestamp);
                """
            )

            self._seed_default_templates(conn)

            # Seed sample chores once on brand-new database so UI/preview works out of the box
            initialized = conn.execute(
                "SELECT 1 FROM app_settings WHERE key = 'seeded_defaults'"
            ).fetchone()
            if not initialized:
                now_iso = datetime.now().isoformat(timespec="seconds")
                sample_chores = [
                    (str(uuid.uuid4()), "Water desk plants", "Check soil moisture", "weekly", "[0, 3]", None, "09:00", 0, None, 1, "Home", "local", now_iso),
                    (str(uuid.uuid4()), "Clear desk & inbox", "10-minute morning reset", "weekdays", "[]", None, "08:30", 0, None, 2, "Daily", "local", now_iso),
                    (str(uuid.uuid4()), "Take out recycling", "", "weekly", "[2, 5]", None, "18:00", 0, None, 0, "Home", "local", now_iso),
                ]
                conn.executemany(
                    """
                    INSERT INTO local_chores
                    (id, title, notes, recurrence, days_of_week, due_date, due_time,
                     completed, completed_date, priority, list_name, source, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    sample_chores,
                )
                conn.execute(
                    "INSERT INTO app_settings (key, value, updated_at) VALUES (?, ?, ?)",
                    ("seeded_defaults", "1", now_iso),
                )

    # ------------------------------------------------------------------
    # Settings
    # ------------------------------------------------------------------
    def get_setting(self, key: str) -> Optional[str]:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT value FROM app_settings WHERE key = ?", (key,)).fetchone()
            return str(row["value"]) if row else None

    def set_setting(self, key: str, value: str) -> None:
        now_iso = datetime.now().isoformat(timespec="seconds")
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO app_settings (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                """,
                (key, value, now_iso),
            )

    # ------------------------------------------------------------------
    # Local Chores
    # ------------------------------------------------------------------
    def _row_to_local_task(self, row: sqlite3.Row, today: date) -> TaskItem:
        recurrence = row["recurrence"] or "daily"
        today_str = today.isoformat()
        if recurrence == "once":
            is_completed = bool(row["completed"])
        else:
            is_completed = bool(row["completed"]) and (row["completed_date"] == today_str)

        try:
            days = json.loads(row["days_of_week"] or "[]")
        except json.JSONDecodeError:
            days = []

        return TaskItem(
            id=row["id"],
            title=row["title"],
            notes=row["notes"] or "",
            source=row["source"] if row["source"] in ("local", "telegram") else "local",
            due_date=row["due_date"],
            due_time=row["due_time"],
            completed=is_completed,
            recurrence=recurrence,
            days_of_week=days,
            priority=int(row["priority"] or 0),
            list_name=row["list_name"] or "Chores",
        )

    def list_local_chores(self, today: Optional[date] = None) -> list[TaskItem]:
        ref_date = today or date.today()
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM local_chores ORDER BY priority DESC, created_at ASC"
            ).fetchall()
            return [self._row_to_local_task(r, ref_date) for r in rows]

    def add_local_chore(
        self,
        title: str,
        notes: str = "",
        recurrence: str = "daily",
        days_of_week: Optional[list[int]] = None,
        due_date: Optional[str] = None,
        due_time: Optional[str] = None,
        priority: int = 0,
        list_name: str = "Chores",
        source: str = "local",
    ) -> TaskItem:
        chore_id = str(uuid.uuid4())
        now_iso = datetime.now().isoformat(timespec="seconds")
        days_json = json.dumps(days_of_week or [])
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO local_chores
                (id, title, notes, recurrence, days_of_week, due_date, due_time,
                 completed, completed_date, priority, list_name, source, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, 0, NULL, ?, ?, ?, ?)
                """,
                (
                    chore_id,
                    title.strip(),
                    notes.strip(),
                    recurrence,
                    days_json,
                    due_date,
                    due_time,
                    priority,
                    list_name.strip() or "Chores",
                    source,
                    now_iso,
                ),
            )
            row = conn.execute("SELECT * FROM local_chores WHERE id = ?", (chore_id,)).fetchone()
            return self._row_to_local_task(row, date.today())

    def toggle_local_chore(self, chore_id: str, completed: Optional[bool] = None) -> Optional[TaskItem]:
        today_str = date.today().isoformat()
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM local_chores WHERE id = ?", (chore_id,)).fetchone()
            if not row:
                return None
            current = self._row_to_local_task(row, date.today()).completed
            new_state = (not current) if completed is None else bool(completed)
            comp_date = today_str if new_state else None
            conn.execute(
                "UPDATE local_chores SET completed = ?, completed_date = ? WHERE id = ?",
                (1 if new_state else 0, comp_date, chore_id),
            )
            updated = conn.execute("SELECT * FROM local_chores WHERE id = ?", (chore_id,)).fetchone()
            return self._row_to_local_task(updated, date.today())

    def delete_local_chore(self, chore_id: str) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM local_chores WHERE id = ?", (chore_id,))
            return cur.rowcount > 0

    # ------------------------------------------------------------------
    # Synced External Tasks (iOS Shortcut webhook / pyicloud)
    # ------------------------------------------------------------------
    def replace_synced_tasks(self, source: str, tasks: list[TaskItem]) -> int:
        now_iso = datetime.now().isoformat(timespec="seconds")
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM synced_tasks WHERE source = ?", (source,))
            for task in tasks:
                task_id = task.id or f"{source}-{uuid.uuid4()}"
                conn.execute(
                    """
                    INSERT OR REPLACE INTO synced_tasks
                    (id, source, title, notes, due_date, due_time, completed, priority, list_name, synced_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        task_id,
                        source,
                        task.title.strip(),
                        task.notes.strip(),
                        task.due_date,
                        task.due_time,
                        1 if task.completed else 0,
                        task.priority,
                        task.list_name or "iCloud",
                        now_iso,
                    ),
                )
        return len(tasks)

    def list_synced_tasks(self) -> list[TaskItem]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM synced_tasks ORDER BY completed ASC, priority DESC, due_time ASC, title ASC"
            ).fetchall()
            result: list[TaskItem] = []
            for row in rows:
                result.append(
                    TaskItem(
                        id=row["id"],
                        title=row["title"],
                        notes=row["notes"] or "",
                        source=row["source"] if row["source"] in ("webhook", "pyicloud", "caldav") else "webhook",
                        due_date=row["due_date"],
                        due_time=row["due_time"],
                        completed=bool(row["completed"]),
                        recurrence="once",
                        priority=int(row["priority"] or 0),
                        list_name=row["list_name"] or "iCloud",
                    )
                )
            return result

    def toggle_synced_task(self, task_id: str) -> Optional[TaskItem]:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM synced_tasks WHERE id = ?", (task_id,)).fetchone()
            if not row:
                return None
            new_val = 0 if row["completed"] else 1
            conn.execute("UPDATE synced_tasks SET completed = ? WHERE id = ?", (new_val, task_id))
            updated = conn.execute("SELECT * FROM synced_tasks WHERE id = ?", (task_id,)).fetchone()
            return TaskItem(
                id=updated["id"],
                title=updated["title"],
                notes=updated["notes"] or "",
                source=updated["source"] if updated["source"] in ("webhook", "pyicloud", "caldav") else "webhook",
                due_date=updated["due_date"],
                due_time=updated["due_time"],
                completed=bool(updated["completed"]),
                recurrence="once",
                priority=int(updated["priority"] or 0),
                list_name=updated["list_name"] or "iCloud",
            )

    # ------------------------------------------------------------------
    # Print History
    # ------------------------------------------------------------------
    def record_print_job(
        self,
        source: str,
        title: str,
        preview_file: str,
        success: bool = True,
        error_message: str = "",
    ) -> PrintJobRecord:
        now = datetime.now()
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO print_history (timestamp, source, title, preview_file, success, error_message)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (now.isoformat(timespec="seconds"), source, title, preview_file, 1 if success else 0, error_message),
            )
            return PrintJobRecord(
                id=cur.lastrowid,
                timestamp=now,
                source=source,
                title=title,
                preview_file=preview_file,
                success=success,
                error_message=error_message,
            )

    def list_print_history(self, limit: int = 30) -> list[PrintJobRecord]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM print_history ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
            return [
                PrintJobRecord(
                    id=row["id"],
                    timestamp=datetime.fromisoformat(row["timestamp"]),
                    source=row["source"],
                    title=row["title"],
                    preview_file=row["preview_file"],
                    success=bool(row["success"]),
                    error_message=row["error_message"] or "",
                )
                for row in rows
            ]

    # ------------------------------------------------------------------
    # Error / Diagnostic Logs
    # ------------------------------------------------------------------
    def log_error(self, component: str, message: str, level: str = "ERROR") -> ErrorRecord:
        now = datetime.now()
        lvl = "WARNING" if level.upper() == "WARNING" else "ERROR"
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "INSERT INTO error_logs (timestamp, component, level, message) VALUES (?, ?, ?, ?)",
                (now.isoformat(timespec="seconds"), component, lvl, message[:500]),
            )
            # Keep DB tidy (retain last 200 error entries)
            conn.execute(
                "DELETE FROM error_logs WHERE id NOT IN (SELECT id FROM error_logs ORDER BY id DESC LIMIT 200)"
            )
            return ErrorRecord(
                id=cur.lastrowid,
                timestamp=now,
                component=component,
                level=lvl,  # type: ignore[arg-type]
                message=message[:500],
            )

    def list_errors(self, limit: int = 20) -> list[ErrorRecord]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM error_logs ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
            return [
                ErrorRecord(
                    id=row["id"],
                    timestamp=datetime.fromisoformat(row["timestamp"]),
                    component=row["component"],
                    level=row["level"],  # type: ignore[arg-type]
                    message=row["message"],
                )
                for row in rows
            ]

    def clear_errors(self) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM error_logs")

    # ------------------------------------------------------------------
    # Telegram Command Receipt Templates
    # ------------------------------------------------------------------
    def _seed_default_templates(self, conn: sqlite3.Connection) -> None:
        now_iso = datetime.now().isoformat(timespec="seconds")

        def _insert_tpl(tpl: CommandTemplate) -> None:
            conn.execute(
                """
                INSERT OR IGNORE INTO command_templates
                (id, command, name, description, usage, enabled, header_title, header_subtitle,
                 show_date, divider_style, font_scale, footer_text, parameters_json, body, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    tpl.id,
                    tpl.command,
                    tpl.name,
                    tpl.description,
                    tpl.usage,
                    1 if tpl.enabled else 0,
                    tpl.header_title,
                    tpl.header_subtitle,
                    1 if tpl.show_date else 0,
                    tpl.divider_style,
                    tpl.font_scale,
                    tpl.footer_text,
                    json.dumps([p.model_dump() for p in tpl.parameters]),
                    tpl.body,
                    now_iso,
                ),
            )

        maze_tpl = CommandTemplate(
            id="tpl-maze",
            command="maze",
            name="Random Maze Puzzle",
            description="Generate a solvable random maze (square, round, free, diamond, or hex) with difficulty level.",
            usage="/maze [square|round|free|diamond|hex] [easy|medium|hard|expert]",
            header_title="MAZE PUZZLE",
            header_subtitle="{shape} · {difficulty}",
            show_date=False,
            divider_style="dashed",
            footer_text="Start at S — reach E!",
            parameters=[
                CommandParameter(name="shape", short="s", default="square", description="square, round, free, diamond, or hex"),
                CommandParameter(name="difficulty", short="d", default="medium", description="easy, medium, hard, or expert"),
            ],
            body="{{maze shape={shape} difficulty={difficulty}}}",
        )

        seeded = conn.execute(
            "SELECT 1 FROM app_settings WHERE key = 'seeded_command_templates'"
        ).fetchone()
        if not seeded:
            defaults = [
                CommandTemplate(
                    id="tpl-weather",
                    command="weather",
                    name="Weather Report",
                    description="Print current weather and forecast (today, week, N days, or custom city).",
                    usage="/weather [today|week|<days>] [location <city>] [--days <1-14>] [--location <city>]",
                    header_title="WEATHER REPORT",
                    header_subtitle="{location_label}",
                    show_date=True,
                    divider_style="dashed",
                    footer_text="Open-Meteo Live Forecast",
                    parameters=[
                        CommandParameter(name="days", short="d", default="1", description="Forecast days (1-14, or 'week')"),
                        CommandParameter(name="location", short="l", default="", description="Optional city name"),
                    ],
                    body="{{weather days={days} location={location}}}",
                ),
                CommandTemplate(
                    id="tpl-reminders",
                    command="reminders",
                    name="Reminders & Chores",
                    description="Print reminders and chores for today, tomorrow, or all pending.",
                    usage="/reminders [today|tomorrow|all] [--day <today|tomorrow|all>]",
                    header_title="REMINDERS",
                    header_subtitle="Scope: {day}",
                    show_date=True,
                    divider_style="dashed",
                    footer_text="",
                    parameters=[
                        CommandParameter(name="day", short="d", default="today", description="today, tomorrow, or all"),
                    ],
                    body="{{reminders day={day}}}",
                ),
                CommandTemplate(
                    id="tpl-calendar",
                    command="calendar",
                    name="Calendar Schedule",
                    description="Print upcoming calendar events for today, tomorrow, week, or N days.",
                    usage="/calendar [today|tomorrow|week|<days>] [--days <1-14>]",
                    header_title="CALENDAR",
                    header_subtitle="",
                    show_date=True,
                    divider_style="dashed",
                    footer_text="",
                    parameters=[
                        CommandParameter(name="days", short="d", default="1", description="Number of days (1-14 or 'week')"),
                        CommandParameter(name="day", short="", default="today", description="Start day: today or tomorrow"),
                    ],
                    body="{{calendar days={days} day={day}}}",
                ),
                CommandTemplate(
                    id="tpl-message",
                    command="message",
                    name="Message Note",
                    description="Print a custom message receipt with optional title.",
                    usage="/message [--title <heading>] <your message>",
                    header_title="{title}",
                    header_subtitle="From {sender}",
                    show_date=True,
                    divider_style="dashed",
                    footer_text="",
                    parameters=[
                        CommandParameter(name="message", short="m", default="", description="Message text to print"),
                        CommandParameter(name="title", short="t", default="MESSAGE", description="Receipt header title"),
                    ],
                    body="{message}",
                ),
                CommandTemplate(
                    id="tpl-ascii",
                    command="ascii",
                    name="ASCII Art Receipt",
                    description="Print crisp monospace ASCII art with an optional caption.",
                    usage="/ascii [caption text]",
                    header_title="",
                    header_subtitle="",
                    show_date=False,
                    divider_style="none",
                    footer_text="",
                    parameters=[
                        CommandParameter(name="caption", short="c", default="Have a great day!", description="Caption under art"),
                    ],
                    body="```\n   ( (\n    ) )\n  ........\n  |      |]\n  \\      /\n   `----'\n```\n^ {caption}",
                ),
                maze_tpl,
            ]
            for tpl in defaults:
                _insert_tpl(tpl)
            conn.execute(
                "INSERT INTO app_settings (key, value, updated_at) VALUES (?, ?, ?)",
                ("seeded_command_templates", "1", now_iso),
            )
            conn.execute(
                "INSERT OR REPLACE INTO app_settings (key, value, updated_at) VALUES (?, ?, ?)",
                ("seeded_maze_template", "1", now_iso),
            )
            return

        # Seed /maze once on existing databases without overwriting user customizations
        maze_seeded = conn.execute(
            "SELECT 1 FROM app_settings WHERE key = 'seeded_maze_template'"
        ).fetchone()
        if not maze_seeded:
            _insert_tpl(maze_tpl)
            conn.execute(
                "INSERT INTO app_settings (key, value, updated_at) VALUES (?, ?, ?)",
                ("seeded_maze_template", "1", now_iso),
            )

    def _row_to_template(self, row: sqlite3.Row) -> CommandTemplate:
        try:
            raw_params = json.loads(row["parameters_json"] or "[]")
            params = [CommandParameter.model_validate(p) for p in raw_params]
        except Exception:
            params = []
        return CommandTemplate(
            id=row["id"],
            command=row["command"],
            name=row["name"],
            description=row["description"] or "",
            usage=row["usage"] or "",
            enabled=bool(row["enabled"]),
            header_title=row["header_title"] or "",
            header_subtitle=row["header_subtitle"] or "",
            show_date=bool(row["show_date"]),
            divider_style=row["divider_style"] or "dashed",
            font_scale=float(row["font_scale"] or 1.0),
            footer_text=row["footer_text"] or "",
            parameters=params,
            body=row["body"] or "",
        )

    def list_command_templates(self) -> list[CommandTemplate]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM command_templates ORDER BY command ASC"
            ).fetchall()
            return [self._row_to_template(r) for r in rows]

    def get_command_template(self, command: str) -> Optional[CommandTemplate]:
        cmd = command.strip().lstrip("/").lower()
        if not cmd:
            return None
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM command_templates WHERE lower(command) = ?",
                (cmd,),
            ).fetchone()
            return self._row_to_template(row) if row else None

    def get_command_template_by_id(self, template_id: str) -> Optional[CommandTemplate]:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM command_templates WHERE id = ?",
                (template_id,),
            ).fetchone()
            return self._row_to_template(row) if row else None

    def save_command_template(self, tpl: CommandTemplate) -> CommandTemplate:
        clean_cmd = tpl.command.strip().lstrip("/").lower()
        tpl_id = tpl.id.strip() if tpl.id and tpl.id.strip() else f"tpl-{uuid.uuid4().hex[:8]}"
        now_iso = datetime.now().isoformat(timespec="seconds")
        params_json = json.dumps([p.model_dump() for p in tpl.parameters])
        with self._lock, self._connect() as conn:
            # Ensure another template doesn't already own this command
            conflict = conn.execute(
                "SELECT id FROM command_templates WHERE lower(command) = ? AND id != ?",
                (clean_cmd, tpl_id),
            ).fetchone()
            if conflict:
                raise ValueError(f"Command '/{clean_cmd}' already exists.")
            conn.execute(
                """
                INSERT INTO command_templates
                (id, command, name, description, usage, enabled, header_title, header_subtitle,
                 show_date, divider_style, font_scale, footer_text, parameters_json, body, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    command = excluded.command,
                    name = excluded.name,
                    description = excluded.description,
                    usage = excluded.usage,
                    enabled = excluded.enabled,
                    header_title = excluded.header_title,
                    header_subtitle = excluded.header_subtitle,
                    show_date = excluded.show_date,
                    divider_style = excluded.divider_style,
                    font_scale = excluded.font_scale,
                    footer_text = excluded.footer_text,
                    parameters_json = excluded.parameters_json,
                    body = excluded.body,
                    updated_at = excluded.updated_at
                """,
                (
                    tpl_id,
                    clean_cmd,
                    tpl.name.strip() or clean_cmd.capitalize(),
                    tpl.description.strip(),
                    tpl.usage.strip(),
                    1 if tpl.enabled else 0,
                    tpl.header_title,
                    tpl.header_subtitle,
                    1 if tpl.show_date else 0,
                    tpl.divider_style,
                    float(tpl.font_scale),
                    tpl.footer_text,
                    params_json,
                    tpl.body,
                    now_iso,
                ),
            )
            row = conn.execute("SELECT * FROM command_templates WHERE id = ?", (tpl_id,)).fetchone()
            return self._row_to_template(row)

    def delete_command_template(self, template_id: str) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM command_templates WHERE id = ?", (template_id,))
            return cur.rowcount > 0

    # ------------------------------------------------------------------
    # Telegram Per-Chat Print Usage Tracking
    # ------------------------------------------------------------------
    def record_telegram_print(
        self,
        chat_id: int,
        command: str = "",
        now: Optional[datetime] = None,
    ) -> None:
        ref = now or datetime.now()
        cutoff = (ref - timedelta(days=31)).isoformat(timespec="seconds")
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO telegram_print_events (chat_id, timestamp, command) VALUES (?, ?, ?)",
                (int(chat_id), ref.isoformat(timespec="seconds"), (command or "")[:64]),
            )
            conn.execute("DELETE FROM telegram_print_events WHERE timestamp < ?", (cutoff,))

    def count_telegram_prints_since(self, chat_id: int, since: datetime) -> int:
        since_iso = since.isoformat(timespec="seconds")
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM telegram_print_events WHERE chat_id = ? AND timestamp >= ?",
                (int(chat_id), since_iso),
            ).fetchone()
            return int(row["cnt"]) if row else 0

    def get_oldest_telegram_print_since(self, chat_id: int, since: datetime) -> Optional[datetime]:
        since_iso = since.isoformat(timespec="seconds")
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT timestamp FROM telegram_print_events WHERE chat_id = ? AND timestamp >= ? ORDER BY timestamp ASC LIMIT 1",
                (int(chat_id), since_iso),
            ).fetchone()
            if not row:
                return None
            try:
                return datetime.fromisoformat(row["timestamp"])
            except ValueError:
                return None

    def clear_telegram_print_usage(self, chat_id: Optional[int] = None) -> int:
        with self._lock, self._connect() as conn:
            if chat_id is None:
                cur = conn.execute("DELETE FROM telegram_print_events")
            else:
                cur = conn.execute("DELETE FROM telegram_print_events WHERE chat_id = ?", (int(chat_id),))
            return cur.rowcount
