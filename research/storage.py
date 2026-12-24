"""SQLite persistence for jobs, settings, and prompt overrides."""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path

from .config import Settings
from .prompts import validate_overrides

JOB_SUMMARY_KEYS = (
    "id",
    "symbol",
    "name",
    "market",
    "start",
    "end",
    "status",
    "mock",
    "question",
)


class Store:
    def __init__(self, db: sqlite3.Connection):
        self.db = db

    @classmethod
    def open(cls, folder: Path | None = None) -> Store:
        root = folder or Path(
            os.getenv("RESEARCH_HOME", Path.home() / ".finrobot-research")
        )
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = root / "research.db"
        db = sqlite3.connect(path)
        path.chmod(0o600)
        db.executescript(
            """CREATE TABLE IF NOT EXISTS jobs(id TEXT PRIMARY KEY, body TEXT);
            CREATE TABLE IF NOT EXISTS settings(id INTEGER PRIMARY KEY, config TEXT, secret TEXT);
            CREATE TABLE IF NOT EXISTS prompts(key TEXT PRIMARY KEY, value TEXT);"""
        )
        return cls(db)

    def close(self) -> None:
        self.db.close()

    # --- Jobs ---

    def active_jobs(self) -> list[dict]:
        rows = self.db.execute(
            "SELECT body FROM jobs WHERE json_extract(body,'$.status') IN ('Pending','Running')"
        ).fetchall()
        return [json.loads(row) for (row,) in rows]

    def save_job(self, job: dict) -> str:
        body = json.dumps(job, ensure_ascii=False, allow_nan=False)
        with self.db as db:
            db.execute("INSERT OR REPLACE INTO jobs VALUES (?,?)", (job["id"], body))
        return body

    def get_job(self, job_id: str) -> dict | None:
        row = self.db.execute("SELECT body FROM jobs WHERE id=?", (job_id,)).fetchone()
        return json.loads(row[0]) if row else None

    def list_jobs(self) -> list[dict]:
        fields = ",".join(f"json_extract(body,'$.{k}')" for k in JOB_SUMMARY_KEYS)
        rows = self.db.execute(
            f"SELECT {fields} FROM jobs ORDER BY coalesce(json_extract(body,'$.end'),json_extract(body,'$.start')) DESC, rowid DESC"
        )
        return [dict(zip(JOB_SUMMARY_KEYS, row)) for row in rows]

    def delete_job(self, job_id: str) -> None:
        with self.db as db:
            db.execute("DELETE FROM jobs WHERE id=?", (job_id,))

    # --- Settings ---

    def load_settings(self) -> tuple[dict, str]:
        row = self.db.execute("SELECT config,secret FROM settings").fetchone()
        if row:
            return (
                Settings.model_validate_json(row[0], extra="ignore").model_dump(
                    mode="json"
                ),
                row[1],
            )
        cfg = Settings(
            base=os.getenv("LLM_BASE") or None,
            model=os.getenv("LLM_MODEL", "").strip(),
        ).model_dump(mode="json")
        key = os.getenv("LLM_KEY", "").strip() if cfg["base"] and cfg["model"] else ""
        return cfg, key

    def save_settings(self, cfg: dict, secret: str) -> None:
        with self.db as db:
            db.execute(
                "INSERT OR REPLACE INTO settings VALUES (1,?,?)",
                (json.dumps(cfg), secret),
            )

    # --- Prompt overrides ---

    def load_prompt_overrides(self) -> dict[str, str]:
        rows = self.db.execute("SELECT key, value FROM prompts").fetchall()
        return {k: v for k, v in rows}

    def save_prompt_overrides(self, overrides: dict[str, str]) -> dict[str, str]:
        cleaned = validate_overrides(overrides)
        with self.db as db:
            for key in overrides:
                if key in cleaned:
                    db.execute(
                        "INSERT OR REPLACE INTO prompts VALUES (?,?)",
                        (key, cleaned[key]),
                    )
                else:
                    db.execute("DELETE FROM prompts WHERE key=?", (key,))
        return self.load_prompt_overrides()

    def reset_prompts(self, key: str | None = None) -> dict[str, str]:
        with self.db as db:
            if key is None:
                db.execute("DELETE FROM prompts")
            else:
                db.execute("DELETE FROM prompts WHERE key=?", (key,))
        return self.load_prompt_overrides()
