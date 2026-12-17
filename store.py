"""Users, logins, uploaded projects and daily usage, saved in SQLite."""
import hashlib
import hmac
import json
import secrets
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

LOGIN_LIFETIME = 7 * 24 * 3600

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL,
    salt BLOB NOT NULL, password BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS logins (
    token TEXT PRIMARY KEY, user_id INTEGER NOT NULL, expires REAL NOT NULL);
CREATE TABLE IF NOT EXISTS projects (
    key TEXT PRIMARY KEY, user_id INTEGER NOT NULL, folder TEXT NOT NULL,
    root TEXT NOT NULL, entry TEXT NOT NULL, run INTEGER NOT NULL,
    fixes INTEGER NOT NULL DEFAULT 0, backups TEXT NOT NULL DEFAULT '[]',
    used REAL NOT NULL);
CREATE TABLE IF NOT EXISTS usage (
    user_id INTEGER NOT NULL, day TEXT NOT NULL, fixes INTEGER NOT NULL,
    PRIMARY KEY (user_id, day));
"""


def hash_password(password: str, salt: bytes) -> bytes:
    """A deliberately slow hash, so that stolen data is hard to crack."""
    return hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class Store:
    def __init__(self, folder: Path):
        self.folder = Path(folder).resolve()
        (self.folder / "projects").mkdir(parents=True, exist_ok=True)
        with self.db() as db:
            db.executescript(SCHEMA)

    @contextmanager
    def db(self):
        connection = sqlite3.connect(self.folder / "agent.db", timeout=10)
        connection.row_factory = sqlite3.Row
        try:
            with connection:  # commit, or roll back on error
                yield connection
        finally:
            connection.close()

    # Accounts
    def create_user(self, name: str, password: str):
        """Return the new user's id, or None if the name is taken."""
        salt = secrets.token_bytes(16)
        try:
            with self.db() as db:
                return db.execute(
                    "INSERT INTO users (name, salt, password) VALUES (?, ?, ?)",
                    (name, salt, hash_password(password, salt))).lastrowid
        except sqlite3.IntegrityError:
            return None

    def check_password(self, name: str, password: str):
        with self.db() as db:
            user = db.execute("SELECT * FROM users WHERE name = ?", (name,)).fetchone()
        # Hash even for unknown names, so timing does not reveal which names exist.
        attempt = hash_password(password, user["salt"] if user else b"0" * 16)
        if user and hmac.compare_digest(attempt, user["password"]):
            return user["id"]
        return None

    def create_login(self, user_id: int) -> str:
        token = secrets.token_urlsafe(32)
        with self.db() as db:
            db.execute("DELETE FROM logins WHERE expires < ?", (time.time(),))
            db.execute("INSERT INTO logins VALUES (?, ?, ?)",
                       (hash_token(token), user_id, time.time() + LOGIN_LIFETIME))
        return token

    def user_for(self, token: str):
        with self.db() as db:
            return db.execute(
                "SELECT users.id, users.name FROM logins JOIN users ON users.id = user_id "
                "WHERE token = ? AND expires > ?", (hash_token(token), time.time())).fetchone()

    def logout(self, token: str):
        with self.db() as db:
            db.execute("DELETE FROM logins WHERE token = ?", (hash_token(token),))

    def set_password(self, user_id: int, password: str):
        salt = secrets.token_bytes(16)
        with self.db() as db:
            db.execute("UPDATE users SET salt = ?, password = ? WHERE id = ?",
                       (salt, hash_password(password, salt), user_id))
            db.execute("DELETE FROM logins WHERE user_id = ?", (user_id,))

    def delete_user(self, user_id: int):
        with self.db() as db:
            for table in ("logins", "projects", "usage"):
                db.execute(f"DELETE FROM {table} WHERE user_id = ?", (user_id,))
            db.execute("DELETE FROM users WHERE id = ?", (user_id,))

    # Projects
    def add_project(self, key, user_id, folder, root, entry, run):
        with self.db() as db:
            db.execute("INSERT INTO projects (key, user_id, folder, root, entry, run, used) "
                       "VALUES (?, ?, ?, ?, ?, ?, ?)",
                       (key, user_id, folder, root, entry, int(run), time.time()))

    def project(self, key, user_id):
        with self.db() as db:
            db.execute("UPDATE projects SET used = ? WHERE key = ? AND user_id = ?",
                       (time.time(), key, user_id))
            return db.execute("SELECT * FROM projects WHERE key = ? AND user_id = ?",
                              (key, user_id)).fetchone()

    def save_progress(self, key, fixes, backups):
        with self.db() as db:
            db.execute("UPDATE projects SET fixes = ?, backups = ? WHERE key = ?",
                       (fixes, json.dumps(sorted(backups)), key))

    def all_projects(self):
        with self.db() as db:
            return db.execute("SELECT * FROM projects ORDER BY used").fetchall()

    def remove_project(self, key):
        with self.db() as db:
            db.execute("DELETE FROM projects WHERE key = ?", (key,))

    # Usage limit
    def take_fix(self, user_id: int, limit: int) -> bool:
        """Count one AI suggestion for today. False if the user has none left."""
        day = time.strftime("%Y-%m-%d", time.gmtime())
        with self.db() as db:
            db.execute("INSERT OR IGNORE INTO usage VALUES (?, ?, 0)", (user_id, day))
            return db.execute(
                "UPDATE usage SET fixes = fixes + 1 "
                "WHERE user_id = ? AND day = ? AND fixes < ?",
                (user_id, day, limit)).rowcount == 1