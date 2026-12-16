import logging
import os
import sqlite3
from sqlite3 import Error
from contextlib import contextmanager
from typing import Optional, List, Dict, Any

from hardcoded_database.consts import URL_RETENTION_MONTHS

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------
# Every table is created with IF NOT EXISTS so init_db() is idempotent and
# safe to call on every process start (including under gunicorn where
# app.py's __main__ block does not run).
#
# This app has no login/accounts, crowd-sourced trick submission, or
# crowd-rating games system — see CLAUDE.md / the ``feature/crowd-contribution``
# git branch for that (larger) schema, preserved for future reactivation.
# The running app only needs: the URL shortener, live finals and meta.
# Master tricks are hardcoded in hardcoded_database/tricks/*.csv (not in
# SQLite); the legacy `tricks` table is dropped from existing databases.
SCHEMA_STATEMENTS: List[str] = [
    "DROP TABLE IF EXISTS tricks",
    """
    CREATE TABLE IF NOT EXISTS url_mappings (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        short_code TEXT NOT NULL UNIQUE,
        long_url TEXT NOT NULL,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        last_accessed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )
    """,
    # --- live finals (see blueprints/finals.py) --------------------------
    # Times are UTC epoch milliseconds. final_events is append-only: it is
    # the timing log exported as CSV, so take-backs stay visible.
    """
    CREATE TABLE IF NOT EXISTS finals (
        id TEXT PRIMARY KEY,
        route_key TEXT NOT NULL,
        route_payload TEXT NOT NULL,
        admin_token_hash TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'active',
        version INTEGER NOT NULL DEFAULT 1,
        is_test INTEGER NOT NULL DEFAULT 0,
        created_at INTEGER NOT NULL,
        started_at INTEGER,
        ended_at INTEGER
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_finals_route_status ON finals(route_key, status)",
    """
    CREATE TABLE IF NOT EXISTS final_competitors (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        final_id TEXT NOT NULL REFERENCES finals(id) ON DELETE CASCADE,
        position INTEGER NOT NULL,
        name TEXT NOT NULL,
        stage INTEGER NOT NULL DEFAULT 0,
        started_at INTEGER
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_final_competitors_final ON final_competitors(final_id)",
    """
    CREATE TABLE IF NOT EXISTS final_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        final_id TEXT NOT NULL REFERENCES finals(id) ON DELETE CASCADE,
        competitor_id INTEGER NOT NULL REFERENCES final_competitors(id) ON DELETE CASCADE,
        from_stage INTEGER,
        to_stage INTEGER NOT NULL,
        at INTEGER NOT NULL,
        client_at INTEGER
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_final_events_final ON final_events(final_id)",
    # --- trick feedback from generated routes (see blueprints/api.py) -----
    # Raw user votes for later manual review of trick difficulties. Nothing
    # reads this automatically; tricks stay hardcoded in the CSVs. One vote
    # per (voter, route, trick position); re-voting replaces it.
    """
    CREATE TABLE IF NOT EXISTS trick_feedback (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        voter_id TEXT NOT NULL,
        route_key TEXT NOT NULL,
        trick_index INTEGER NOT NULL,
        prop TEXT NOT NULL,
        props_count INTEGER NOT NULL,
        trick_name TEXT,
        siteswap_x TEXT,
        difficulty INTEGER,
        vote TEXT NOT NULL CHECK (vote IN ('dislike', 'too_hard', 'too_easy')),
        created_at INTEGER NOT NULL,
        UNIQUE(voter_id, route_key, trick_index)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_trick_feedback_trick "
    "ON trick_feedback(prop, props_count, trick_name)",
    # --- feature requests / bug reports (see blueprints/feature_requests.py)
    # status 'new' = waiting for review (never public), 'hidden' = rejected
    # or spam. contact (email or phone), page, user_agent and submitter_id
    # are private: they are never sent to the public page.
    """
    CREATE TABLE IF NOT EXISTS feature_requests (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        category TEXT NOT NULL CHECK (category IN
            ('website_feature', 'website_bug', 'live_event_idea')),
        title TEXT NOT NULL,
        body TEXT NOT NULL DEFAULT '',
        page TEXT,
        contact TEXT,
        user_agent TEXT,
        submitter_id TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'new' CHECK (status IN
            ('new', 'open', 'planned', 'in_progress', 'done', 'hidden')),
        created_at INTEGER NOT NULL,
        updated_at INTEGER NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_feature_requests_status ON feature_requests(status)",
    """
    CREATE TABLE IF NOT EXISTS feature_votes (
        request_id INTEGER NOT NULL REFERENCES feature_requests(id) ON DELETE CASCADE,
        voter_id TEXT NOT NULL,
        value INTEGER NOT NULL DEFAULT 1 CHECK (value IN (1, -1)),  -- 1 = upvote, -1 = dislike
        created_at INTEGER NOT NULL,
        PRIMARY KEY (request_id, voter_id)
    )
    """,
    # --- generic key/value bookkeeping (backup/prune timestamps) ---
    """
    CREATE TABLE IF NOT EXISTS meta (
        key TEXT PRIMARY KEY,
        value TEXT
    )
    """,
]


class DBManager:
    def __init__(self):
        default_dir = os.path.join(os.getcwd(), 'database_data')
        self.db_dir = os.getenv('SQLITE_DB_DIR', default_dir)
        self.db_name = os.getenv('SQLITE_DB_NAME', 'jugglefit.db')
        self.db_path = os.path.join(self.db_dir, self.db_name)

        if not os.path.exists(self.db_dir):
            try:
                os.makedirs(self.db_dir, exist_ok=True)
            except OSError as e:
                log.error("Error creating database directory: %s", e)

        # Ensure schema exists as soon as the module is imported so that
        # downstream imports (trick registry) can read from the DB even
        # under gunicorn where app.py's __main__ block never runs.
        self.init_db()

    # ------------------------------------------------------------------
    # connection helpers
    # ------------------------------------------------------------------
    def get_connection(self):
        try:
            conn = sqlite3.connect(self.db_path)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON")
            # Retry for up to 5s on writer contention instead of raising
            # 'database is locked'.
            conn.execute("PRAGMA busy_timeout = 5000")
            return conn
        except Error as e:
            log.error("Error connecting to database at %s: %s", self.db_path, e)
            return None

    @property
    def connection(self):
        # Backward-compat shim; callers must close the returned connection.
        return self.get_connection()

    @contextmanager
    def cursor(self, commit: bool = False):
        """Context manager yielding a cursor on a fresh connection."""
        conn = self.get_connection()
        if conn is None:
            raise RuntimeError(f"Could not open SQLite database at {self.db_path}")
        try:
            cur = conn.cursor()
            yield cur
            if commit:
                conn.commit()
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # schema
    # ------------------------------------------------------------------
    def init_db(self):
        conn = self.get_connection()
        if not conn:
            log.error("Failed to connect to database for initialization.")
            return
        try:
            # WAL: readers don't block writers and vice-versa. Persistent
            # (stored in the DB file), so setting once at init is enough.
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")
            cur = conn.cursor()
            for stmt in SCHEMA_STATEMENTS:
                cur.execute(stmt)
            # feature_requests.contact_email became contact (email or phone)
            cols = {row[1] for row in cur.execute("PRAGMA table_info(feature_requests)")}
            if "contact_email" in cols and "contact" not in cols:
                cur.execute("ALTER TABLE feature_requests RENAME COLUMN contact_email TO contact")
            # feature_votes got value (1 = upvote, -1 = dislike); old rows are upvotes
            cols = {row[1] for row in cur.execute("PRAGMA table_info(feature_votes)")}
            if "value" not in cols:
                cur.execute("ALTER TABLE feature_votes ADD COLUMN value INTEGER NOT NULL "
                            "DEFAULT 1 CHECK (value IN (1, -1))")
            conn.commit()
        except Error as e:
            log.error("Error initializing database: %s", e)
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # meta
    # ------------------------------------------------------------------
    def get_meta(self, key: str) -> Optional[str]:
        with self.cursor() as cur:
            cur.execute("SELECT value FROM meta WHERE key = ?", (key,))
            row = cur.fetchone()
            return row["value"] if row else None

    def set_meta(self, key: str, value: str) -> None:
        with self.cursor(commit=True) as cur:
            cur.execute(
                "INSERT INTO meta(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    # ------------------------------------------------------------------
    # trick feedback (raw votes, reviewed manually - never applied automatically)
    # ------------------------------------------------------------------
    def set_trick_feedback(self, *, voter_id: str, route_key: str, trick_index: int,
                           prop: str, props_count: int, trick_name: Optional[str],
                           siteswap_x: Optional[str], difficulty: Optional[int],
                           vote: Optional[str], now_ms: int) -> None:
        """Insert/replace one voter's vote on one trick of one route.
        ``vote=None`` removes it (the user clicked the active button again)."""
        with self.cursor(commit=True) as cur:
            if vote is None:
                cur.execute(
                    "DELETE FROM trick_feedback "
                    "WHERE voter_id = ? AND route_key = ? AND trick_index = ?",
                    (voter_id, route_key, trick_index),
                )
                return
            cur.execute(
                "INSERT INTO trick_feedback (voter_id, route_key, trick_index, prop, "
                "props_count, trick_name, siteswap_x, difficulty, vote, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(voter_id, route_key, trick_index) DO UPDATE SET "
                "vote = excluded.vote, created_at = excluded.created_at",
                (voter_id, route_key, trick_index, prop, props_count, trick_name,
                 siteswap_x, difficulty, vote, now_ms),
            )

    def get_trick_feedback_votes(self, voter_id: str, route_key: str) -> Dict[int, str]:
        """{trick_index: vote} for one voter on one route (to restore button state)."""
        with self.cursor() as cur:
            cur.execute(
                "SELECT trick_index, vote FROM trick_feedback "
                "WHERE voter_id = ? AND route_key = ?",
                (voter_id, route_key),
            )
            return {r["trick_index"]: r["vote"] for r in cur.fetchall()}

    def get_trick_feedback_summary(self, prop: Optional[str] = None) -> List[Dict[str, Any]]:
        """Vote counts per trick, most-voted first. For manual review only."""
        query = (
            "SELECT prop, props_count, trick_name, siteswap_x, "
            "MAX(difficulty) AS difficulty, "
            "SUM(vote = 'too_easy') AS too_easy, "
            "SUM(vote = 'too_hard') AS too_hard, "
            "SUM(vote = 'dislike') AS dislike, "
            "COUNT(*) AS total, MAX(created_at) AS last_vote_at "
            "FROM trick_feedback "
        )
        params: tuple = ()
        if prop:
            query += "WHERE prop = ? "
            params = (prop,)
        query += ("GROUP BY prop, props_count, trick_name, siteswap_x "
                  "ORDER BY total DESC, prop, props_count, trick_name")
        with self.cursor() as cur:
            cur.execute(query, params)
            return [dict(r) for r in cur.fetchall()]

    def delete_trick_feedback(self, *, prop: str, props_count: int,
                              trick_name: Optional[str], siteswap_x: Optional[str]) -> int:
        """Delete all votes for one trick (one row of the summary), e.g. after
        the trick was changed. Returns the number of votes deleted."""
        with self.cursor(commit=True) as cur:
            cur.execute(
                "DELETE FROM trick_feedback WHERE prop = ? AND props_count = ? "
                "AND trick_name IS ? AND siteswap_x IS ?",
                (prop, props_count, trick_name, siteswap_x),
            )
            return cur.rowcount

    # ------------------------------------------------------------------
    # feature requests / bug reports
    # ------------------------------------------------------------------
    PUBLIC_FEATURE_STATUSES = ("open", "planned", "in_progress", "done")

    def create_feature_request(self, *, category: str, title: str, body: str,
                               page: Optional[str], contact: Optional[str],
                               user_agent: Optional[str], submitter_id: str,
                               now_ms: int) -> int:
        with self.cursor(commit=True) as cur:
            cur.execute(
                "INSERT INTO feature_requests (category, title, body, page, contact, "
                "user_agent, submitter_id, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (category, title, body, page, contact, user_agent,
                 submitter_id, now_ms, now_ms),
            )
            return cur.lastrowid

    def count_feature_requests_since(self, submitter_id: str, since_ms: int) -> int:
        with self.cursor() as cur:
            cur.execute(
                "SELECT COUNT(*) FROM feature_requests WHERE submitter_id = ? AND created_at >= ?",
                (submitter_id, since_ms),
            )
            return cur.fetchone()[0]

    def get_public_feature_requests(self) -> List[Dict[str, Any]]:
        """Approved requests with vote counts. Public columns only - never
        add contact / page / user_agent / submitter_id here."""
        placeholders = ",".join("?" * len(self.PUBLIC_FEATURE_STATUSES))
        with self.cursor() as cur:
            cur.execute(
                "SELECT r.id, r.category, r.title, r.body, r.status, r.created_at, "
                f"{self._VOTE_COUNTS} "
                f"FROM feature_requests r WHERE r.status IN ({placeholders}) "
                "ORDER BY votes - dislikes DESC, votes DESC, r.created_at DESC",
                self.PUBLIC_FEATURE_STATUSES,
            )
            return [dict(r) for r in cur.fetchall()]

    # votes = upvotes, dislikes = downvotes (kept as "votes" for compatibility)
    _VOTE_COUNTS = (
        "(SELECT COUNT(*) FROM feature_votes v WHERE v.request_id = r.id AND v.value = 1) AS votes, "
        "(SELECT COUNT(*) FROM feature_votes v WHERE v.request_id = r.id AND v.value = -1) AS dislikes"
    )

    def get_all_feature_requests(self, category: Optional[str] = None,
                                 status: Optional[str] = None) -> List[Dict[str, Any]]:
        """Everything, incl. private columns. Admin view / report script only."""
        query = (f"SELECT r.*, {self._VOTE_COUNTS} FROM feature_requests r WHERE 1 = 1 ")
        params: list = []
        if category:
            query += "AND r.category = ? "
            params.append(category)
        if status:
            query += "AND r.status = ? "
            params.append(status)
        query += "ORDER BY (r.status = 'new') DESC, r.created_at DESC"
        with self.cursor() as cur:
            cur.execute(query, params)
            return [dict(r) for r in cur.fetchall()]

    def get_feature_request(self, request_id: int) -> Optional[Dict[str, Any]]:
        with self.cursor() as cur:
            cur.execute("SELECT * FROM feature_requests WHERE id = ?", (request_id,))
            row = cur.fetchone()
            return dict(row) if row else None

    def update_feature_request(self, request_id: int, *, status: str, title: str,
                               body: str, now_ms: int) -> bool:
        with self.cursor(commit=True) as cur:
            cur.execute(
                "UPDATE feature_requests SET status = ?, title = ?, body = ?, updated_at = ? "
                "WHERE id = ?",
                (status, title, body, now_ms, request_id),
            )
            return cur.rowcount > 0

    def delete_feature_request(self, request_id: int) -> bool:
        with self.cursor(commit=True) as cur:
            cur.execute("DELETE FROM feature_requests WHERE id = ?", (request_id,))
            return cur.rowcount > 0

    def set_feature_vote(self, request_id: int, voter_id: str, value: int,
                         now_ms: int) -> Dict[str, int]:
        """Set one browser's vote: 1 = upvote, -1 = dislike, 0 = remove.
        Returns the new {"votes": upvotes, "dislikes": dislikes}."""
        with self.cursor(commit=True) as cur:
            if value in (1, -1):
                cur.execute(
                    "INSERT INTO feature_votes (request_id, voter_id, value, created_at) "
                    "VALUES (?, ?, ?, ?) ON CONFLICT(request_id, voter_id) "
                    "DO UPDATE SET value = excluded.value",
                    (request_id, voter_id, value, now_ms))
            else:
                cur.execute("DELETE FROM feature_votes WHERE request_id = ? AND voter_id = ?",
                            (request_id, voter_id))
            cur.execute(
                "SELECT COALESCE(SUM(value = 1), 0), COALESCE(SUM(value = -1), 0) "
                "FROM feature_votes WHERE request_id = ?", (request_id,))
            up, down = cur.fetchone()
            return {"votes": up, "dislikes": down}

    def get_feature_votes_by_voter(self, voter_id: str) -> Dict[int, int]:
        """{request_id: 1 or -1} for this browser."""
        with self.cursor() as cur:
            cur.execute("SELECT request_id, value FROM feature_votes WHERE voter_id = ?",
                        (voter_id,))
            return {r[0]: r[1] for r in cur.fetchall()}

    # ------------------------------------------------------------------
    # url shortener
    # ------------------------------------------------------------------
    def get_short_code_by_long_url(self, long_url):
        with self.cursor() as cur:
            cur.execute(
                "SELECT short_code FROM url_mappings WHERE long_url = ? LIMIT 1",
                (long_url,),
            )
            row = cur.fetchone()
            return row["short_code"] if row else None

    def create_short_url(self, short_code, long_url):
        try:
            with self.cursor(commit=True) as cur:
                cur.execute(
                    "INSERT INTO url_mappings (short_code, long_url) VALUES (?, ?)",
                    (short_code, long_url),
                )
            return True
        except (Error, sqlite3.IntegrityError) as e:
            log.error("Error creating short URL: %s", e)
            return False

    def get_long_url(self, short_code):
        with self.cursor() as cur:
            cur.execute(
                "SELECT long_url FROM url_mappings WHERE short_code = ?",
                (short_code,),
            )
            row = cur.fetchone()
        if row:
            self.update_last_accessed(short_code)
            return row["long_url"]
        return None

    def update_last_accessed(self, short_code):
        try:
            with self.cursor(commit=True) as cur:
                cur.execute(
                    "UPDATE url_mappings SET last_accessed_at = CURRENT_TIMESTAMP "
                    "WHERE short_code = ?",
                    (short_code,),
                )
        except Error as e:
            log.error("Error updating last accessed time: %s", e)

    def delete_inactive_urls(self, months=URL_RETENTION_MONTHS):
        deleted = 0
        try:
            with self.cursor(commit=True) as cur:
                cur.execute(
                    "DELETE FROM url_mappings "
                    f"WHERE last_accessed_at < datetime('now', '-{int(months)} months')"
                )
                deleted = cur.rowcount
            log.info("Deleted %d inactive URLs.", deleted)
        except Error as e:
            log.error("Error deleting inactive URLs: %s", e)
        return deleted


    # ------------------------------------------------------------------
    # live finals
    # ------------------------------------------------------------------
    def create_final(self, *, final_id: str, route_key: str, route_payload: str,
                     admin_token_hash: str, names: List[str], now_ms: int,
                     is_test: bool = False) -> None:
        """Create a final. Any active final for the same route is ended
        (not deleted - its log is kept)."""
        with self.cursor(commit=True) as cur:
            cur.execute("BEGIN IMMEDIATE")
            cur.execute(
                "UPDATE finals SET status = 'ended', ended_at = ?, version = version + 1 "
                "WHERE route_key = ? AND status = 'active'",
                (now_ms, route_key),
            )
            cur.execute(
                "INSERT INTO finals (id, route_key, route_payload, admin_token_hash, "
                "is_test, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (final_id, route_key, route_payload, admin_token_hash, int(is_test), now_ms),
            )
            cur.executemany(
                "INSERT INTO final_competitors (final_id, position, name) VALUES (?, ?, ?)",
                [(final_id, i, name) for i, name in enumerate(names)],
            )

    def get_final(self, final_id: str) -> Optional[Dict[str, Any]]:
        with self.cursor() as cur:
            cur.execute("SELECT * FROM finals WHERE id = ?", (final_id,))
            row = cur.fetchone()
            return dict(row) if row else None

    def get_active_final_by_route_key(self, route_key: str) -> Optional[Dict[str, Any]]:
        with self.cursor() as cur:
            cur.execute(
                "SELECT id, status, version, started_at FROM finals "
                "WHERE route_key = ? AND status = 'active' ORDER BY created_at DESC LIMIT 1",
                (route_key,),
            )
            row = cur.fetchone()
            return dict(row) if row else None

    def get_final_competitors(self, final_id: str) -> List[Dict[str, Any]]:
        with self.cursor() as cur:
            cur.execute(
                "SELECT id, position, name, stage, started_at FROM final_competitors "
                "WHERE final_id = ? ORDER BY position",
                (final_id,),
            )
            return [dict(r) for r in cur.fetchall()]

    def get_final_events(self, final_id: str) -> List[Dict[str, Any]]:
        with self.cursor() as cur:
            cur.execute(
                "SELECT id, competitor_id, from_stage, to_stage, at, client_at "
                "FROM final_events WHERE final_id = ? ORDER BY id",
                (final_id,),
            )
            return [dict(r) for r in cur.fetchall()]

    def start_final(self, final_id: str, now_ms: int, client_at: Optional[int] = None,
                    competitor_id: Optional[int] = None) -> int:
        """Start one competitor, or every competitor not started yet.
        Logs the entry into their current stage. Returns the new version."""
        with self.cursor(commit=True) as cur:
            cur.execute("BEGIN IMMEDIATE")
            query = ("SELECT id, stage FROM final_competitors "
                     "WHERE final_id = ? AND started_at IS NULL")
            params: tuple = (final_id,)
            if competitor_id is not None:
                query += " AND id = ?"
                params = (final_id, competitor_id)
            cur.execute(query, params)
            to_start = cur.fetchall()
            started = client_at or now_ms
            for row in to_start:
                cur.execute("UPDATE final_competitors SET started_at = ? WHERE id = ?",
                            (started, row["id"]))
                cur.execute(
                    "INSERT INTO final_events (final_id, competitor_id, from_stage, to_stage, "
                    "at, client_at) VALUES (?, ?, NULL, ?, ?, ?)",
                    (final_id, row["id"], row["stage"], now_ms, client_at),
                )
            cur.execute(
                "UPDATE finals SET version = version + 1, "
                "started_at = COALESCE(started_at, ?) WHERE id = ?",
                (started, final_id),
            )
            cur.execute("SELECT version FROM finals WHERE id = ?", (final_id,))
            return cur.fetchone()["version"]

    def move_competitor(self, final_id: str, competitor_id: int, to_stage: int,
                        now_ms: int, client_at: Optional[int] = None) -> Optional[int]:
        """Move a competitor and log it in one transaction. Returns the new
        version, or None if the competitor is not in this final."""
        with self.cursor(commit=True) as cur:
            cur.execute("BEGIN IMMEDIATE")
            cur.execute(
                "SELECT stage FROM final_competitors WHERE id = ? AND final_id = ?",
                (competitor_id, final_id),
            )
            row = cur.fetchone()
            if row is None:
                return None
            if row["stage"] != to_stage:
                cur.execute("UPDATE final_competitors SET stage = ? WHERE id = ?",
                            (to_stage, competitor_id))
                cur.execute(
                    "INSERT INTO final_events (final_id, competitor_id, from_stage, to_stage, "
                    "at, client_at) VALUES (?, ?, ?, ?, ?, ?)",
                    (final_id, competitor_id, row["stage"], to_stage, now_ms, client_at),
                )
                cur.execute("UPDATE finals SET version = version + 1 WHERE id = ?", (final_id,))
            cur.execute("SELECT version FROM finals WHERE id = ?", (final_id,))
            return cur.fetchone()["version"]

    def rename_competitor(self, final_id: str, competitor_id: int, name: str) -> bool:
        with self.cursor(commit=True) as cur:
            cur.execute(
                "UPDATE final_competitors SET name = ? WHERE id = ? AND final_id = ?",
                (name, competitor_id, final_id),
            )
            if cur.rowcount == 0:
                return False
            cur.execute("UPDATE finals SET version = version + 1 WHERE id = ?", (final_id,))
            return True

    def end_final(self, final_id: str, now_ms: int) -> None:
        with self.cursor(commit=True) as cur:
            cur.execute(
                "UPDATE finals SET status = 'ended', ended_at = ?, version = version + 1 "
                "WHERE id = ? AND status = 'active'",
                (now_ms, final_id),
            )

    def delete_test_final(self, final_id: str) -> bool:
        """Delete a final created by the simulation. Real finals are never deleted."""
        with self.cursor(commit=True) as cur:
            cur.execute("DELETE FROM finals WHERE id = ? AND is_test = 1", (final_id,))
            return cur.rowcount > 0


# Global instance
db_manager = DBManager()
