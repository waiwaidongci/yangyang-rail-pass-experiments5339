"""Connection lifecycle and atomic schema updates for concurrent callers."""
from contextlib import contextmanager
from pathlib import Path
import sqlite3


class Storage:
    def __init__(self, path, configure):
        self.path = Path(path)
        self.configure = configure
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connection() as db:
            mode = db.execute("PRAGMA journal_mode=WAL").fetchone()[0]
            if mode != "wal":
                raise RuntimeError(f"SQLite refused WAL for {self.path.name}")
            with self.transaction(db):
                db.execute("""
                    CREATE TABLE IF NOT EXISTS service_receipt(
                        request_id TEXT PRIMARY KEY,
                        action TEXT NOT NULL,
                        digest TEXT NOT NULL,
                        response TEXT NOT NULL,
                        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                    )
                """)
                db.execute("""
                    CREATE TABLE IF NOT EXISTS service_audit(
                        sequence INTEGER PRIMARY KEY,
                        action TEXT NOT NULL,
                        digest TEXT NOT NULL,
                        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                    )
                """)
                self.configure(db)

    @contextmanager
    def connection(self):
        db = sqlite3.connect(self.path, timeout=5, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys=ON")
            yield db
        finally:
            db.close()

    @staticmethod
    @contextmanager
    def transaction(db):
        # A single reservation avoids a deferred-reader upgrade race in WAL.
        db.execute("BEGIN IMMEDIATE")
        try:
            yield
            db.commit()
        except BaseException:
            db.rollback()
            raise

    def ready(self):
        with self.connection() as db:
            return (db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
                    and db.execute("SELECT 1").fetchone()[0] == 1)
