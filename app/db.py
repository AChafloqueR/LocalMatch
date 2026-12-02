"""Acceso a datos con dos motores:

- Si existe la variable DATABASE_URL  -> PostgreSQL (producción: Supabase, Neon, Render, etc.)
- Si no existe                        -> SQLite local (archivo DB_PATH), ideal para desarrollar.

El resto del código escribe SQL con marcadores `?` y usa `db.insert(...)` para obtener el id nuevo.
"""
import os
import re
import sqlite3
import threading
from contextlib import contextmanager

TABLES = ["audit_log", "sus_responses", "candidates", "vacancies", "users", "companies"]
ROLES = "('reclutador','jefe','admin','postulante')"

# (tabla, columna, definición). Sirve tanto para bases nuevas como para migrar las anteriores.
COLUMNS = [
    ("users", "company_id", "INTEGER"),
    ("vacancies", "status", "TEXT NOT NULL DEFAULT 'abierta'"), ("vacancies", "company_id", "INTEGER"),
    ("vacancies", "published", "INTEGER NOT NULL DEFAULT 0"), ("vacancies", "requirements_json", "TEXT"),
    ("vacancies", "questions_json", "TEXT"), ("vacancies", "closing_date", "TEXT"), ("vacancies", "top_n", "INTEGER NOT NULL DEFAULT 5"),
    ("vacancies", "weights_json", "TEXT"), ("vacancies", "exp_curve", "TEXT NOT NULL DEFAULT 'lineal'"), ("vacancies", "penalties_json", "TEXT"), ("vacancies", "bonuses_json", "TEXT"), ("vacancies", "scoring_version", "INTEGER NOT NULL DEFAULT 2"),
    ("vacancies", "custom_instructions", "TEXT"),
    ("candidates", "applicant_name", "TEXT"), ("candidates", "applicant_email", "TEXT"), ("candidates", "applicant_phone", "TEXT"),
    ("candidates", "tracking_code", "TEXT"), ("candidates", "consent_at", "TIMESTAMP"), ("candidates", "source", "TEXT NOT NULL DEFAULT 'reclutamiento'"),
    ("candidates", "user_id", "INTEGER"), ("candidates", "applicant_district", "TEXT"), ("candidates", "exp_role", "TEXT"),
    ("candidates", "exp_company", "TEXT"), ("candidates", "exp_time", "TEXT"), ("candidates", "exp_description", "TEXT"),
    ("candidates", "original_file", "{BLOB}"), ("candidates", "original_mime", "TEXT"), ("candidates", "cv_hash", "TEXT"),
    ("candidates", "answers_json", "TEXT"), ("candidates", "adult_confirmed", "INTEGER NOT NULL DEFAULT 0"), ("candidates", "reject_reason", "TEXT"),
    ("candidates", "interview_at", "TEXT"), ("candidates", "interview_place", "TEXT"), ("candidates", "interview_status", "TEXT"),
    ("candidates", "rubric_json", "TEXT"), ("candidates", "rubric_note", "TEXT"), ("candidates", "final_decision", "TEXT"),
]


def use_pg() -> bool:
    return bool(os.getenv("DATABASE_URL"))


def _cols(table: str, pg: bool) -> str:
    blob = "BYTEA" if pg else "BLOB"
    return ", ".join(f"{c} {d.replace('{BLOB}', blob)}" for t, c, d in COLUMNS if t == table)


def schema(pg: bool) -> list[str]:
    pk = "SERIAL PRIMARY KEY" if pg else "INTEGER PRIMARY KEY AUTOINCREMENT"
    real = "DOUBLE PRECISION" if pg else "REAL"
    return [
        f"CREATE TABLE IF NOT EXISTS companies(id {pk}, name TEXT UNIQUE NOT NULL, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)",
        f"""CREATE TABLE IF NOT EXISTS users(
          id {pk}, email TEXT UNIQUE NOT NULL, name TEXT NOT NULL,
          role TEXT NOT NULL CHECK(role IN {ROLES}), pw_hash TEXT NOT NULL, {_cols('users', pg)})""",
        f"""CREATE TABLE IF NOT EXISTS vacancies(
          id {pk}, title TEXT NOT NULL, area TEXT NOT NULL, description TEXT NOT NULL,
          must TEXT NOT NULL DEFAULT '', nice TEXT NOT NULL DEFAULT '', min_years {real} NOT NULL DEFAULT 0,
          owner_id INTEGER NOT NULL, boss_id INTEGER, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, {_cols('vacancies', pg)})""",
        f"""CREATE TABLE IF NOT EXISTS candidates(
          id {pk}, vacancy_id INTEGER NOT NULL, filename TEXT NOT NULL, redacted_text TEXT NOT NULL,
          profile_json TEXT, score {real}, breakdown_json TEXT, explanation TEXT,
          shortlisted INTEGER NOT NULL DEFAULT 0, decision TEXT, decision_note TEXT, human_note TEXT,
          created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, {_cols('candidates', pg)})""",
        f"""CREATE TABLE IF NOT EXISTS sus_responses(
          id {pk}, user_id INTEGER UNIQUE NOT NULL, role TEXT, answers_json TEXT,
          score {real} NOT NULL, category TEXT, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
          profile TEXT, answers TEXT)""",
        f"""CREATE TABLE IF NOT EXISTS audit_log(
          id {pk}, user_id INTEGER, action TEXT NOT NULL, entity TEXT, entity_id INTEGER, detail TEXT,
          created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)""",
    ]


def _pg_sql(sql: str) -> str:
    sql = sql.replace("?", "%s")
    if re.match(r"\s*INSERT OR IGNORE", sql, re.I):
        sql = re.sub(r"INSERT OR IGNORE", "INSERT", sql, flags=re.I).rstrip() + " ON CONFLICT DO NOTHING"
    return sql


class DB:
    """Envoltorio mínimo con la misma interfaz para SQLite y PostgreSQL."""

    def __init__(self, conn, pg: bool):
        self.conn, self.pg = conn, pg

    def execute(self, sql, params=()):
        if self.pg:
            return self.conn.execute(_pg_sql(sql), params)
        return self.conn.execute(sql, params)

    def insert(self, sql, params=()) -> int:
        """INSERT que devuelve el id generado."""
        if self.pg:
            return self.conn.execute(_pg_sql(sql) + " RETURNING id", params).fetchone()["id"]
        return self.conn.execute(sql, params).lastrowid


_pool = None
_pool_lock = threading.Lock()


def _get_pool():
    global _pool
    with _pool_lock:
        if _pool is None:
            from psycopg.rows import dict_row
            from psycopg_pool import ConnectionPool

            url = os.environ["DATABASE_URL"]
            if "sslmode" not in url and "localhost" not in url and "127.0.0.1" not in url:
                url += ("&" if "?" in url else "?") + "sslmode=require"
            _pool = ConnectionPool(
                url, min_size=1, max_size=int(os.getenv("DB_POOL_MAX", "5")), open=True,
                kwargs={"row_factory": dict_row, "prepare_threshold": None},  # compatible con pgbouncer
            )
        return _pool


@contextmanager
def get_db():
    if use_pg():
        with _get_pool().connection() as conn:  # confirma al salir, revierte si hay error
            yield DB(conn, True)
    else:
        conn = sqlite3.connect(os.getenv("DB_PATH", "localmatch.db"))
        conn.row_factory = sqlite3.Row
        try:
            yield DB(conn, False)
            conn.commit()
        finally:
            conn.close()


def _has_col(db, table, col) -> bool:
    if db.pg:
        return bool(db.execute("SELECT 1 FROM information_schema.columns WHERE table_name=? AND column_name=?", (table, col)).fetchone())
    return any(r["name"] == col for r in db.execute(f"PRAGMA table_info({table})").fetchall())


def _allow_postulante_role(db):
    """Las bases anteriores restringían el perfil a tres valores: se amplía para incluir al postulante."""
    if db.pg:
        db.execute("ALTER TABLE users DROP CONSTRAINT IF EXISTS users_role_check")
        db.execute(f"ALTER TABLE users ADD CONSTRAINT users_role_check CHECK (role IN {ROLES})")
        return
    row = db.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='users'").fetchone()
    if row and "'postulante'" not in row["sql"]:
        cols = [r["name"] for r in db.execute("PRAGMA table_info(users)").fetchall()]
        db.execute("ALTER TABLE users RENAME TO users_old")
        db.execute(schema(False)[1])
        db.execute(f"INSERT INTO users({','.join(cols)}) SELECT {','.join(cols)} FROM users_old")
        db.execute("DROP TABLE users_old")


def init_db():
    with get_db() as db:
        for stmt in schema(db.pg):
            db.execute(stmt)
        blob = "BYTEA" if db.pg else "BLOB"
        for table, col, ddl in COLUMNS:
            if not _has_col(db, table, col):
                db.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl.replace('{BLOB}', blob)}")
        _allow_postulante_role(db)
        db.execute("CREATE UNIQUE INDEX IF NOT EXISTS ux_candidates_tracking ON candidates(tracking_code)")
        # datos existentes sin empresa -> "Empresa de práctica"
        if db.execute("SELECT 1 FROM users WHERE role IN ('reclutador','jefe') AND company_id IS NULL").fetchone():
            cid = get_or_create_company(db, "Empresa de práctica")
            db.execute("UPDATE users SET company_id=? WHERE role IN ('reclutador','jefe') AND company_id IS NULL", (cid,))
        db.execute("UPDATE vacancies SET company_id=(SELECT u.company_id FROM users u WHERE u.id=vacancies.owner_id) WHERE company_id IS NULL")


def get_or_create_company(db, name: str) -> int:
    row = db.execute("SELECT id FROM companies WHERE name=?", (name,)).fetchone()
    if row:
        return row["id"]
    return db.insert("INSERT INTO companies(name) VALUES(?)", (name,))


def audit(db, user_id, action, entity=None, entity_id=None, detail=""):
    """Registro de auditoría (RF-26): quién hizo qué y cuándo."""
    db.execute("INSERT INTO audit_log(user_id,action,entity,entity_id,detail) VALUES(?,?,?,?,?)",
               (user_id, action, entity, entity_id, str(detail)[:300]))


def reset_db():
    """Solo para pruebas: vacía todas las tablas."""
    with get_db() as db:
        if db.pg:
            db.execute("TRUNCATE " + ", ".join(TABLES) + " RESTART IDENTITY CASCADE")
        else:
            for t in TABLES:
                db.execute(f"DELETE FROM {t}")
