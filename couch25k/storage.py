import json
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from time import time
from uuid import uuid4

from couch25k.workouts import Activity, Section, Workout

RETENTION = 7 * 24 * 60 * 60


class RenderInProgress(Exception):
    pass


@dataclass(frozen=True)
class Run:
    id: str
    workout: Workout
    running_id: str
    walking_id: str
    created_at: float
    completed_at: float | None
    status: str
    message: str
    encoding_progress: int | None = None

    @classmethod
    def from_row(cls, row: sqlite3.Row):
        sections = tuple(Section(Activity(activity), seconds) for activity, seconds in json.loads(row["sections"]))
        workout = Workout(row["title"], sections, row["workout_key"])
        return cls(row["id"], workout, row["running_id"], row["walking_id"], row["created_at"],
                   row["completed_at"], row["status"], row["message"], row["encoding_progress"])


class Store:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS preferences (
                    name TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS runs (
                    id TEXT PRIMARY KEY,
                    workout_key TEXT,
                    title TEXT NOT NULL,
                    sections TEXT NOT NULL,
                    running_id TEXT NOT NULL,
                    walking_id TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    ready_at REAL,
                    completed_at REAL,
                    status TEXT NOT NULL CHECK (status IN ('preparing', 'ready', 'failed')),
                    message TEXT NOT NULL,
                    encoding_progress INTEGER
                );
                CREATE UNIQUE INDEX IF NOT EXISTS one_preparing
                ON runs (status) WHERE status = 'preparing';
            """)
            columns = {column["name"] for column in db.execute("PRAGMA table_info(runs)")}
            if "encoding_progress" not in columns:
                db.execute("ALTER TABLE runs ADD COLUMN encoding_progress INTEGER")

    @contextmanager
    def connect(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.row_factory = sqlite3.Row
            yield db

    def playlists(self) -> tuple[str | None, str | None]:
        with self.connect() as db:
            values = dict(db.execute("SELECT name, value FROM preferences").fetchall())
        return values.get("running"), values.get("walking")

    def save_playlists(self, running_id: str, walking_id: str):
        with self.connect() as db:
            db.executemany("INSERT OR REPLACE INTO preferences VALUES (?, ?)",
                           [("running", running_id), ("walking", walking_id)])

    def create(self, workout: Workout, running_id: str, walking_id: str) -> str:
        run_id = uuid4().hex
        sections = json.dumps([(section.activity.value, section.seconds) for section in workout.sections])
        with self.connect() as db:
            cursor = db.execute("""
                INSERT INTO runs (id, workout_key, title, sections, running_id, walking_id, created_at, status, message)
                VALUES (?, ?, ?, ?, ?, ?, ?, 'preparing', 'Getting music and cues ready')
                ON CONFLICT (status) WHERE status = 'preparing' DO NOTHING
            """, (run_id, workout.key, workout.title, sections, running_id, walking_id, time()))
            if cursor.rowcount == 0:
                raise RenderInProgress
        return run_id

    def update(self, run_id: str, status: str, message: str = "", *, encoding_progress: int | None = None):
        ready_at = time() if status == "ready" else None
        with self.connect() as db:
            db.execute("""
                UPDATE runs SET status = ?, message = ?, ready_at = ?, encoding_progress = ?
                WHERE id = ? AND status = 'preparing'
            """, (status, message, ready_at, encoding_progress, run_id))

    def interrupt(self) -> list[str]:
        with self.connect() as db:
            rows = db.execute("""
                UPDATE runs SET status = 'failed', message = 'Preparation was interrupted by a server restart.',
                    encoding_progress = NULL
                WHERE status = 'preparing' RETURNING id
            """).fetchall()
        return [row["id"] for row in rows]

    def expire(self) -> list[str]:
        # Keep ready_at until the file is actually removed, so a failed cleanup can be retried.
        with self.connect() as db:
            rows = db.execute("SELECT id FROM runs WHERE ready_at < ?", (time() - RETENTION,)).fetchall()
        return [row["id"] for row in rows]

    def expire_done(self, run_id: str):
        with self.connect() as db:
            db.execute("UPDATE runs SET ready_at = NULL WHERE id = ?", (run_id,))

    def get(self, run_id: str | None) -> Run | None:
        with self.connect() as db:
            row = db.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        return Run.from_row(row) if row else None

    def history(self) -> list[Run]:
        with self.connect() as db:
            rows = db.execute("SELECT * FROM runs ORDER BY created_at DESC").fetchall()
        return [Run.from_row(row) for row in rows]

    def complete(self, run: Run):
        with self.connect() as db:
            db.execute("UPDATE runs SET completed_at = ? WHERE id = ? AND status = 'ready' AND completed_at IS NULL",
                       (time(), run.id))
