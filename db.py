import sqlite3
import time
import re
import pymysql
from datetime import datetime
from werkzeug.security import generate_password_hash
from config import DB_PATH, Config
from pymysql.cursors import DictCursor

_cloud_sql_connector = None


def _mysql_iam_username(principal):
    """Return the MySQL username Cloud SQL derives from an IAM principal."""
    principal = (principal or "").strip().lower()
    if principal.endswith(".gserviceaccount.com") and "@" in principal:
        return principal.split("@", 1)[0]
    if "@" in principal:
        return principal.split("@", 1)[0]
    return principal


def _get_cloud_sql_connection():
    """Create a PyMySQL connection with automatic Cloud SQL IAM auth."""
    global _cloud_sql_connector
    if not Config.CLOUD_SQL_CONNECTION_NAME:
        raise RuntimeError(
            "CLOUD_SQL_CONNECTION_NAME is required in cloud-sql-connector mode"
        )
    if not Config.CLOUD_SQL_ENABLE_IAM_AUTH:
        raise RuntimeError(
            "CLOUD_SQL_ENABLE_IAM_AUTH must be true in cloud-sql-connector mode"
        )

    from google.cloud.sql.connector import Connector, IPTypes

    if _cloud_sql_connector is None:
        ip_type = getattr(IPTypes, Config.CLOUD_SQL_IP_TYPE, None)
        if ip_type is None:
            raise RuntimeError("CLOUD_SQL_IP_TYPE must be PUBLIC, PRIVATE, or PSC")
        _cloud_sql_connector = Connector(ip_type=ip_type)

    # Cloud SQL registers the full IAM service-account email, but MySQL stores
    # and accepts its local part as the database username.
    db_user = _mysql_iam_username(Config.CLOUD_SQL_IAM_PRINCIPAL)
    return _cloud_sql_connector.connect(
        Config.CLOUD_SQL_CONNECTION_NAME,
        "pymysql",
        user=db_user,
        db=Config.MYSQL_DB,
        enable_iam_auth=True,
    )

def convert_sqlite_datetime_to_mysql(query):
    pos = 0
    while True:
        match = re.search(r"\bdatetime\s*\(", query[pos:], re.IGNORECASE)
        if not match:
            break
        
        start_idx = pos + match.start()
        paren_count = 1
        i = start_idx + len(match.group(0))
        expr_start = i
        while i < len(query) and paren_count > 0:
            if query[i] == '(':
                paren_count += 1
            elif query[i] == ')':
                paren_count -= 1
            i += 1
            
        if paren_count == 0:
            expr = query[expr_start : i - 1]
            query = query[:start_idx] + "CAST(" + expr + " AS DATETIME)" + query[i:]
            pos = start_idx + len("CAST(") + len(expr) + len(" AS DATETIME)")
        else:
            pos = start_idx + len(match.group(0))
    return query

class MySQLRow(dict):
    def __init__(self, *args, **kwargs):
        import datetime
        raw_dict = dict(*args, **kwargs)
        cleaned = {}
        for k, v in raw_dict.items():
            if isinstance(v, datetime.datetime):
                cleaned[k] = v.strftime('%Y-%m-%d %H:%M:%S')
            elif isinstance(v, datetime.date):
                cleaned[k] = v.strftime('%Y-%m-%d')
            else:
                cleaned[k] = v
        super().__init__(cleaned)
        self._keys_list = list(self.keys())

    def __getitem__(self, key):
        if isinstance(key, int):
            try:
                dict_key = self._keys_list[key]
                return super().__getitem__(dict_key)
            except IndexError:
                raise KeyError(key)
        return super().__getitem__(key)

    def get(self, key, default=None):
        if isinstance(key, int):
            try:
                dict_key = self._keys_list[key]
                return super().get(dict_key, default)
            except IndexError:
                return default
        return super().get(key, default)

class MySQLRowCursor(DictCursor):
    def _conv_row(self, row):
        if row is None:
            return None
        return MySQLRow(zip(self._fields, row))

class MySQLCursorWrapper:
    def __init__(self, cursor):
        self._cursor = cursor

    def execute(self, query, args=None):
        if query.strip().upper().startswith("PRAGMA") or re.search(r"^\s*CREATE\s+(UNIQUE\s+)?(TABLE|INDEX)", query, re.IGNORECASE):
            return self
            
        # Translate SQLite strftime(format, col) to MySQL DATE_FORMAT(col, format)
        query = re.sub(r"\bstrftime\s*\(\s*('[^']+'|\"[^\"]+\")\s*,\s*([^)]+)\)", r"DATE_FORMAT(\2, \1)", query, flags=re.IGNORECASE)
        
        # Translate INSERT OR IGNORE and INSERT OR REPLACE to MySQL syntax
        query = re.sub(r"\bINSERT\s+OR\s+IGNORE\b", "INSERT IGNORE", query, flags=re.IGNORECASE)
        query = re.sub(r"\bINSERT\s+OR\s+REPLACE\b", "REPLACE", query, flags=re.IGNORECASE)

        # Translate COLLATE NOCASE to empty string for MySQL compatibility
        query = re.sub(r"\bCOLLATE\s+NOCASE\b", "", query, flags=re.IGNORECASE)
        
        # Translate SQLite CAST(col AS INTEGER) to MySQL-compatible CAST(col AS SIGNED)
        query = re.sub(r"\bAS\s+INTEGER\b", "AS SIGNED", query, flags=re.IGNORECASE)
        
        # Translate SQLite julianday(a) - julianday(b) to MySQL DATEDIFF(a, b)
        query = re.sub(
            r"\bjulianday\s*\(\s*([^)]+)\s*\)\s*-\s*julianday\s*\(\s*([^)]+)\s*\)",
            r"DATEDIFF(\1, \2)",
            query,
            flags=re.IGNORECASE
        )
        
        # Translate SQLite parse_date(expr) to MySQL-compatible inline CASE statement
        # (Bypasses MySQL SUPER privilege restrictions on hosting platforms like PythonAnywhere)
        query = re.sub(
            r"\bparse_date\s*\(\s*([^)]+)\s*\)",
            r"CASE WHEN \1 REGEXP '^[0-9]{2}-[0-9]{2}-[0-9]{4}' THEN DATE_FORMAT(STR_TO_DATE(\1, '%d-%m-%Y'), '%Y-%m-%d') ELSE SUBSTRING(\1, 1, 10) END",
            query,
            flags=re.IGNORECASE
        )
        
        # Translate SQLite string concatenation (||) to MySQL CONCAT
        query = query.replace("'course:' || lp.course_id", "CONCAT('course:', lp.course_id)")
        query = re.sub(
            r"'course:'\s*\|\|\s*\(\s*SELECT\s+MIN\s*\(\s*cpm_group\.course_id\s*\)\s+FROM\s+lms_course_program_map\s+cpm_group\s+WHERE\s+cpm_group\.program_id\s*=\s*lp\.id\s*\)",
            r"CONCAT('course:', (SELECT MIN(cpm_group.course_id) FROM lms_course_program_map cpm_group WHERE cpm_group.program_id = lp.id))",
            query,
            flags=re.IGNORECASE
        )
        query = re.sub(
            r"'ref:'\s*\|\|\s*(lower\s*\(\s*trim\s*\(\s*COALESCE\s*\(\s*NULLIF\s*\(\s*lp\.program_reference_name\s*,\s*(?:''|\"\")\s*\)\s*,\s*lp\.program_name\s*\)\s*\)\s*\))",
            r"CONCAT('ref:', \1)",
            query,
            flags=re.IGNORECASE
        )
            
        if args is not None:
            query = query.replace('?', '%s')
        
        # Translate date('now') and datetime('now') to MySQL CURDATE() and NOW()
        query = re.sub(r"\bdate\s*\(\s*'now'\s*\)", "CURDATE()", query, flags=re.IGNORECASE)
        query = re.sub(r"\bdatetime\s*\(\s*'now'\s*\)", "NOW()", query, flags=re.IGNORECASE)
        query = re.sub(r"\bdatetime\s*\(\s*'now'\s*,\s*'-24 hours'\s*\)", "DATE_SUB(NOW(), INTERVAL 24 HOUR)", query, flags=re.IGNORECASE)
        
        # Translate general datetime(col) functions to CAST(col AS DATETIME)
        query = convert_sqlite_datetime_to_mysql(query)
        
        # Translate SQLite excluded.col_name to MySQL VALUES(col_name)
        query = re.sub(r"\bexcluded\.(\w+)\b", r"VALUES(\1)", query, flags=re.IGNORECASE)
        
        # Translate SQLite 'AS leave' aliases to MySQL-compatible backtick-quoted aliases
        query = re.sub(r"\bAS\s+leave\b", "AS `leave` ", query, flags=re.IGNORECASE)
        
        # Translate UNION ALL subqueries for MySQL compatibility by appending 'AS _last_act_sub'
        query = re.sub(
            r"(\bSELECT\s+MAX\s*\(\s*last_act(?:ivity)?\s*\)\s+FROM\s*\(\s*SELECT\s+MAX\s*\(.*?\)\s+AS\s+last_act(?:ivity)?\s+FROM\s+lms_topic_progress\s+tp\s+.*?\s+UNION\s+ALL\s+SELECT\s+MAX\s*\(\s*mtp\.completed_at\s*\)\s+AS\s+last_act(?:ivity)?\s+FROM\s+lms_master_topic_progress\s+mtp\s+.*?)\s*\)",
            r"\1) AS _last_act_sub",
            query,
            flags=re.IGNORECASE | re.DOTALL
        )
        
        # Translate ON CONFLICT to ON DUPLICATE KEY UPDATE
        if "ON CONFLICT" in query:
            query = re.sub(
                r"ON CONFLICT\s*\([^)]*\)\s*DO\s+UPDATE\s+(?:SET\s+)?",
                "ON DUPLICATE KEY UPDATE ",
                query,
                flags=re.IGNORECASE
            )
            query = re.sub(
                r"ON CONFLICT\s*\([^)]*\)\s*DO\s+NOTHING",
                "",
                query,
                flags=re.IGNORECASE
            )
            
        # Escape any percent sign not used as a parameter placeholder for PyMySQL
        query = re.sub(r"%(?!s|\()", "%%", query)
        
        self._cursor.execute(query, args)
        return self

    def executemany(self, query, args=None):
        if query.strip().upper().startswith("PRAGMA") or re.search(r"^\s*CREATE\s+(UNIQUE\s+)?(TABLE|INDEX)", query, re.IGNORECASE):
            return self
            
        query = re.sub(r"\bstrftime\s*\(\s*('[^']+'|\"[^\"]+\")\s*,\s*([^)]+)\)", r"DATE_FORMAT(\2, \1)", query, flags=re.IGNORECASE)
        
        # Translate INSERT OR IGNORE and INSERT OR REPLACE to MySQL syntax
        query = re.sub(r"\bINSERT\s+OR\s+IGNORE\b", "INSERT IGNORE", query, flags=re.IGNORECASE)
        query = re.sub(r"\bINSERT\s+OR\s+REPLACE\b", "REPLACE", query, flags=re.IGNORECASE)
        
        # Translate COLLATE NOCASE to empty string for MySQL compatibility
        query = re.sub(r"\bCOLLATE\s+NOCASE\b", "", query, flags=re.IGNORECASE)
        
        # Translate SQLite CAST(col AS INTEGER) to MySQL-compatible CAST(col AS SIGNED)
        query = re.sub(r"\bAS\s+INTEGER\b", "AS SIGNED", query, flags=re.IGNORECASE)
        
        # Translate SQLite julianday(a) - julianday(b) to MySQL DATEDIFF(a, b)
        query = re.sub(
            r"\bjulianday\s*\(\s*([^)]+)\s*\)\s*-\s*julianday\s*\(\s*([^)]+)\s*\)",
            r"DATEDIFF(\1, \2)",
            query,
            flags=re.IGNORECASE
        )
        
        # Translate SQLite parse_date(expr) to MySQL-compatible inline CASE statement
        # (Bypasses MySQL SUPER privilege restrictions on hosting platforms like PythonAnywhere)
        query = re.sub(
            r"\bparse_date\s*\(\s*([^)]+)\s*\)",
            r"CASE WHEN \1 REGEXP '^[0-9]{2}-[0-9]{2}-[0-9]{4}' THEN DATE_FORMAT(STR_TO_DATE(\1, '%d-%m-%Y'), '%Y-%m-%d') ELSE SUBSTRING(\1, 1, 10) END",
            query,
            flags=re.IGNORECASE
        )
        
        # Translate SQLite string concatenation (||) to MySQL CONCAT
        query = query.replace("'course:' || lp.course_id", "CONCAT('course:', lp.course_id)")
        query = re.sub(
            r"'course:'\s*\|\|\s*\(\s*SELECT\s+MIN\s*\(\s*cpm_group\.course_id\s*\)\s+FROM\s+lms_course_program_map\s+cpm_group\s+WHERE\s+cpm_group\.program_id\s*=\s*lp\.id\s*\)",
            r"CONCAT('course:', (SELECT MIN(cpm_group.course_id) FROM lms_course_program_map cpm_group WHERE cpm_group.program_id = lp.id))",
            query,
            flags=re.IGNORECASE
        )
        query = re.sub(
            r"'ref:'\s*\|\|\s*(lower\s*\(\s*trim\s*\(\s*COALESCE\s*\(\s*NULLIF\s*\(\s*lp\.program_reference_name\s*,\s*(?:''|\"\")\s*\)\s*,\s*lp\.program_name\s*\)\s*\)\s*\))",
            r"CONCAT('ref:', \1)",
            query,
            flags=re.IGNORECASE
        )
            
        if args is not None:
            query = query.replace('?', '%s')
        query = re.sub(r"\bdate\s*\(\s*'now'\s*\)", "CURDATE()", query, flags=re.IGNORECASE)
        query = re.sub(r"\bdatetime\s*\(\s*'now'\s*\)", "NOW()", query, flags=re.IGNORECASE)
        
        # Translate general datetime(col) functions to CAST(col AS DATETIME)
        query = convert_sqlite_datetime_to_mysql(query)
        
        query = re.sub(r"\bexcluded\.(\w+)\b", r"VALUES(\1)", query, flags=re.IGNORECASE)
        
        # Translate SQLite 'AS leave' aliases to MySQL-compatible backtick-quoted aliases
        query = re.sub(r"\bAS\s+leave\b", "AS `leave` ", query, flags=re.IGNORECASE)
        
        # Translate UNION ALL subqueries for MySQL compatibility by appending 'AS _last_act_sub'
        query = re.sub(
            r"(\bSELECT\s+MAX\s*\(\s*last_act(?:ivity)?\s*\)\s+FROM\s*\(\s*SELECT\s+MAX\s*\(.*?\)\s+AS\s+last_act(?:ivity)?\s+FROM\s+lms_topic_progress\s+tp\s+.*?\s+UNION\s+ALL\s+SELECT\s+MAX\s*\(\s*mtp\.completed_at\s*\)\s+AS\s+last_act(?:ivity)?\s+FROM\s+lms_master_topic_progress\s+mtp\s+.*?)\s*\)",
            r"\1) AS _last_act_sub",
            query,
            flags=re.IGNORECASE | re.DOTALL
        )
        if "ON CONFLICT" in query:
            query = re.sub(
                r"ON CONFLICT\s*\([^)]*\)\s*DO\s+UPDATE\s+(?:SET\s+)?",
                "ON DUPLICATE KEY UPDATE ",
                query,
                flags=re.IGNORECASE
            )
            
        query = re.sub(r"%(?!s|\()", "%%", query)
        
        self._cursor.executemany(query, args)
        return self

    def __getattr__(self, name):
        return getattr(self._cursor, name)

class MySQLConnectionWrapper:
    def __init__(self, conn):
        self._conn = conn

    def cursor(self):
        wrapper = MySQLCursorWrapper(self._conn.cursor(MySQLRowCursor))
        wrapper.connection = self
        return wrapper

    def execute(self, query, args=None):
        cursor = self.cursor()
        cursor.execute(query, args)
        return cursor

    def commit(self):
        return self._conn.commit()

    def rollback(self):
        return self._conn.rollback()

    def close(self):
        return self._conn.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        if exc_type:
            self.rollback()
        else:
            self.commit()
        self.close()

    def __getattr__(self, name):
        return getattr(self._conn, name)

def get_conn():
    if getattr(Config, "DB_TYPE", "sqlite") == "mysql":
        if Config.DB_CONNECTION_MODE == "cloud-sql-connector":
            return MySQLConnectionWrapper(_get_cloud_sql_connection())

        connection_options = {
            "user": Config.MYSQL_USER,
            "password": Config.MYSQL_PASSWORD,
            "database": Config.MYSQL_DB,
            "charset": "utf8mb4",
            "autocommit": False,
        }

        unix_socket = getattr(Config, "MYSQL_UNIX_SOCKET", None)
        if unix_socket:
            connection_options["unix_socket"] = unix_socket
        else:
            connection_options["host"] = Config.MYSQL_HOST
            connection_options["port"] = Config.MYSQL_PORT

        conn = pymysql.connect(**connection_options)
        return MySQLConnectionWrapper(conn)


    conn = sqlite3.connect(DB_PATH, timeout=10.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA busy_timeout = 5000;")

    def parse_ddmmyyyy(date_str):
        if not date_str:
            return None
        try:
            if "-" in date_str:
                parts = date_str.split("-")
                if len(parts) == 3:
                    first_part = int(parts[0])
                    if first_part > 31:
                        return date_str
                    else:
                        day, month, year = parts
                        return f"{year}-{month}-{day}"
        except:
            pass
        return date_str

    conn.create_function("parse_date", 1, parse_ddmmyyyy)
    return conn


_company_cache = {}


def get_company_profile(institute_id=None):
    """Return company profile, cached for 5 minutes to avoid a DB hit on every request."""
    global _company_cache
    if institute_id is None:
        try:
            from services.tenant_context import get_current_institute_id
            institute_id = get_current_institute_id(default=1)
        except Exception:
            institute_id = 1
    cache_key = int(institute_id or 1)
    cached = _company_cache.get(cache_key)
    if cached and (time.time() - cached["ts"]) < 300:
        return cached["data"]
    conn = get_conn()
    try:
        cur = conn.cursor()
        # Institute 1 was historically special-cased to the singleton
        # company_profile table. That leaks the legacy Global IT identity after
        # institute 1 is renamed/rebranded. All tenants, including ID 1, must
        # read their identity from the tenant-owned branding tables.
        cur.execute(
            """
            SELECT i.id, COALESCE(b.display_name, i.name) AS company_name,
                   COALESCE(b.short_name, i.short_name) AS company_short_name,
                   COALESCE(b.tagline, 'ERP System') AS tagline,
                   COALESCE(b.address, '') AS address,
                   COALESCE(b.phone, '') AS phone,
                   COALESCE(b.email, '') AS email,
                   COALESCE(b.website, '') AS website,
                   b.logo_path AS logo_filename,
                   b.logo_path,
                   b.favicon_path,
                   b.primary_color,
                   b.secondary_color,
                   COALESCE(b.registration_number, '') AS reg_number,
                   b.updated_at
            FROM institutes i
            LEFT JOIN institute_branding b ON b.institute_id = i.id
            WHERE i.id = ?
            """,
            (cache_key,),
        )
        row = cur.fetchone()
        # Preserve compatibility only for an incompletely migrated legacy
        # database where institute 1 itself is absent.
        if not row and cache_key == 1:
            cur.execute("SELECT * FROM company_profile WHERE id = 1")
            row = cur.fetchone()
        if row:
            result = dict(row)
        else:
            result = {
                "id": 1,
                "company_name": "My Company",
                "company_short_name": "My Company ERP",
                "tagline": "ERP System",
                "address": "",
                "phone": "",
                "email": "",
                "website": "",
                "logo_filename": None,
                "reg_number": "",
                "updated_at": None,
            }
        _company_cache[cache_key] = {"data": result, "ts": time.time()}
        return result
    finally:
        conn.close()


def clear_company_cache(institute_id=None):
    """Call this after saving company profile so the cache refreshes immediately."""
    global _company_cache
    if institute_id is None:
        _company_cache.clear()
    else:
        _company_cache.pop(int(institute_id), None)



def log_activity(user_id, branch_id, action_type, module_name, record_id, description, conn=None, institute_id=None):
    """
    Insert an activity log entry.
    Pass an existing `conn` to reuse it (caller must commit).
    Without `conn`, opens its own connection and auto-commits.
    """
    _own_conn = conn is None
    if _own_conn:
        conn = get_conn()
    try:
        if institute_id is None:
            try:
                from services.tenant_context import get_current_institute_id
                institute_id = get_current_institute_id(default=1)
            except Exception:
                institute_id = 1
        cur = conn.cursor()
        now = datetime.now().isoformat(timespec="seconds")
        cur.execute("""
            INSERT INTO activity_logs (
                institute_id,
                user_id,
                branch_id,
                action_type,
                module_name,
                record_id,
                description,
                created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            institute_id,
            user_id,
            branch_id,
            action_type,
            module_name,
            record_id,
            description,
            now
        ))
        if _own_conn:
            conn.commit()
    except Exception as e:
        print(f"Activity log error: {e}")
    finally:
        if _own_conn:
            conn.close()


def _get_table_columns_set(cur, table_name):
    """Return a set of column names for a table, compatible with PyMySQL and SQLite."""
    try:
        cur.execute(f"SHOW COLUMNS FROM `{table_name}`")
        rows = cur.fetchall()
        return {r["Field"] if isinstance(r, dict) else r[0] for r in rows}
    except Exception:
        try:
            cur.execute(f"PRAGMA table_info({table_name})")
            rows = cur.fetchall()
            return {r["name"] if isinstance(r, dict) else r[1] for r in rows}
        except Exception:
            return set()


def add_column_if_not_exists(cur, table_name, column_name, column_def):
    try:
        cols = _get_table_columns_set(cur, table_name)
        if column_name not in cols:
            clean_def = column_def.replace(" UNIQUE", "").replace("UNIQUE ", "")
            cur.execute(f"ALTER TABLE {table_name} ADD COLUMN {column_name} {clean_def}")
    except Exception as e:
        print(f"Warning: Could not add column {column_name} to {table_name}: {e}")


def _ensure_lms_batch_topic_progress_table(conn=None):
    close_conn = False
    if not conn:
        conn = get_conn()
        close_conn = True
    try:
        cur = conn.cursor()
        raw_cur = getattr(cur, '_cursor', cur)
        if Config.DB_TYPE == "mysql":
            raw_cur.execute("""
                CREATE TABLE IF NOT EXISTS lms_batch_topic_progress (
                    id INT AUTO_INCREMENT PRIMARY KEY,
                    batch_id INT NOT NULL,
                    program_id INT NOT NULL,
                    master_topic_id INT,
                    topic_id INT,
                    taught_by_user_id INT NOT NULL,
                    taught_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    notes TEXT,
                    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    INDEX idx_lms_batch_topic_progress_batch_topic (batch_id, program_id, master_topic_id)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
            """)
        else:
            raw_cur.execute("""
                CREATE TABLE IF NOT EXISTS lms_batch_topic_progress (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    batch_id INTEGER NOT NULL,
                    program_id INTEGER NOT NULL,
                    master_topic_id INTEGER,
                    topic_id INTEGER,
                    taught_by_user_id INTEGER NOT NULL,
                    taught_at TEXT NOT NULL DEFAULT (datetime('now')),
                    notes TEXT,
                    created_at TEXT NOT NULL DEFAULT (datetime('now'))
                )
            """)
            raw_cur.execute("""
                CREATE INDEX IF NOT EXISTS idx_lms_batch_topic_progress_batch_topic
                ON lms_batch_topic_progress(batch_id, program_id, master_topic_id)
            """)
        conn.commit()
    except Exception:
        pass
    finally:
        if close_conn:
            conn.close()


def init_db():
    _ensure_lms_batch_topic_progress_table()
    if Config.DB_TYPE == "mysql":
        return

    conn = get_conn()
    try:
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA synchronous = NORMAL;")
    except Exception:
        pass
    cur = conn.cursor()
    now = datetime.now().isoformat(timespec="seconds")

    # ---------- COMPANY PROFILE ----------
    cur.execute("""
        CREATE TABLE IF NOT EXISTS company_profile (
            id INTEGER PRIMARY KEY CHECK(id = 1),
            company_name TEXT NOT NULL DEFAULT 'My Company',
            company_short_name TEXT NOT NULL DEFAULT 'My Company ERP',
            tagline TEXT DEFAULT 'ERP System',
            address TEXT,
            phone TEXT,
            email TEXT,
            website TEXT,
            logo_filename TEXT,
            reg_number TEXT,
            updated_at TEXT
        )
    """)

    # ---------- BRANCHES ----------
    cur.execute("""
        CREATE TABLE IF NOT EXISTS branches (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            institute_id INTEGER NOT NULL DEFAULT 1,
            branch_name TEXT NOT NULL,
            branch_code TEXT NOT NULL,
            address TEXT,
            is_active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL,
            UNIQUE (institute_id, branch_name),
            UNIQUE (institute_id, branch_code)
        )
    """)

    # ---------- USERS ----------
    cur.execute("""
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            institute_id INTEGER NOT NULL DEFAULT 1,
            full_name TEXT NOT NULL,
            username TEXT NOT NULL,
            password_hash TEXT NOT NULL,
            role TEXT NOT NULL CHECK(role IN ('admin', 'staff')),
            platform_role TEXT,
            phone TEXT,
            branch_id INTEGER,
            can_view_all_branches INTEGER NOT NULL DEFAULT 1,
            is_active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL,
            updated_at TEXT,
            FOREIGN KEY (branch_id) REFERENCES branches(id),
            UNIQUE (institute_id, username)
        )
    """)

    # ---------- PLATFORM CONTROL PLANE ----------
    cur.execute("""
        CREATE TABLE IF NOT EXISTS platform_accounts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            full_name TEXT NOT NULL,
            username TEXT NOT NULL UNIQUE,
            password_hash TEXT NOT NULL,
            role TEXT NOT NULL DEFAULT 'platform_owner',
            is_active INTEGER NOT NULL DEFAULT 1,
            last_login_at TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS platform_support_sessions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            platform_account_id INTEGER NOT NULL,
            institute_id INTEGER NOT NULL,
            support_user_id INTEGER,
            reason TEXT NOT NULL,
            started_at TEXT NOT NULL,
            expires_at TEXT NOT NULL,
            last_activity_at TEXT NOT NULL,
            ended_at TEXT,
            end_reason TEXT,
            request_ip TEXT,
            user_agent TEXT,
            FOREIGN KEY (platform_account_id) REFERENCES platform_accounts(id),
            FOREIGN KEY (institute_id) REFERENCES institutes(id),
            FOREIGN KEY (support_user_id) REFERENCES users(id)
        )
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS idx_platform_accounts_active_role ON platform_accounts(is_active, role)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_platform_support_active ON platform_support_sessions(platform_account_id, ended_at, expires_at)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_platform_support_institute ON platform_support_sessions(institute_id, started_at)")

    # ---------- LEADS ----------
    cur.execute("""
        CREATE TABLE IF NOT EXISTS leads (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            institute_id INTEGER NOT NULL DEFAULT 1,
            name TEXT NOT NULL,
            phone TEXT NOT NULL,
            whatsapp TEXT,
            gender TEXT,
            age INTEGER,
            education_status TEXT,
            stream TEXT,
            institute_name TEXT,
            career_goal TEXT,
            interested_courses TEXT,
            lead_source TEXT,
            decision_maker TEXT DEFAULT 'Self',
            start_timeframe TEXT,
            lead_score INTEGER DEFAULT 0,
            stage TEXT DEFAULT 'New Lead',
            status TEXT DEFAULT 'active',
            lost_reason TEXT,
            last_contact_date TEXT,
            next_followup_date TEXT,
            followup_count INTEGER DEFAULT 0,
            lead_location TEXT
                CHECK(lead_location IN ('rural', 'urban')),
            notes TEXT,
            is_deleted INTEGER DEFAULT 0,
            assigned_to_id INTEGER,
            created_at TEXT NOT NULL,
            updated_at TEXT,
            FOREIGN KEY (assigned_to_id) REFERENCES users(id),
            FOREIGN KEY (institute_id) REFERENCES institutes(id)
        )
    """)

    # ---------- FOLLOWUPS ----------
    cur.execute("""
        CREATE TABLE IF NOT EXISTS followups (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            institute_id INTEGER NOT NULL DEFAULT 1,
            lead_id INTEGER NOT NULL,
            user_id INTEGER,
            method TEXT,
            outcome TEXT,
            note TEXT,
            next_followup_date TEXT,
            created_at TEXT NOT NULL,
            FOREIGN KEY (lead_id) REFERENCES leads(id) ON DELETE CASCADE,
            FOREIGN KEY (user_id) REFERENCES users(id),
            FOREIGN KEY (institute_id) REFERENCES institutes(id)
        )
    """)

    # ---------- STUDENTS ----------
    cur.execute("""
        CREATE TABLE IF NOT EXISTS students (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            institute_id INTEGER NOT NULL DEFAULT 1,
            student_code TEXT NOT NULL,
            full_name TEXT NOT NULL,
            phone TEXT NOT NULL,
            email TEXT,
            address TEXT,
            joined_date TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'active'
                CHECK(status IN ('active', 'completed', 'dropped')),
            gender TEXT,
            education_level TEXT,
            qualification TEXT,
            employment_status TEXT DEFAULT 'unemployed',
            branch_id INTEGER,
            date_of_birth TEXT,
            parent_name TEXT,
            parent_contact TEXT,
            father_name TEXT,
            mother_name TEXT,
            tenth_institution TEXT,
            tenth_board TEXT,
            tenth_year TEXT,
            tenth_percentage TEXT,
            puc_institution TEXT,
            puc_board TEXT,
            puc_stream TEXT,
            puc_year TEXT,
            puc_percentage TEXT,
            degree_institution TEXT,
            degree_university TEXT,
            degree_course TEXT,
            degree_year TEXT,
            degree_percentage TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT,
            UNIQUE(institute_id, student_code),
            FOREIGN KEY (branch_id) REFERENCES branches(id),
            FOREIGN KEY (institute_id) REFERENCES institutes(id)
        )
    """)

    # ---------- COURSES ----------
    cur.execute("""
        CREATE TABLE IF NOT EXISTS courses (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            institute_id INTEGER NOT NULL,
            course_name TEXT NOT NULL UNIQUE,
            duration TEXT,
            fee REAL NOT NULL DEFAULT 0,
            course_type TEXT DEFAULT 'standard',
            is_active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL,
            updated_at TEXT
        )
    """)

    # ---------- BATCHES ----------
    cur.execute("""
        CREATE TABLE IF NOT EXISTS batches (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            batch_name TEXT NOT NULL,
            course_id INTEGER,
            branch_id INTEGER NOT NULL,
            start_date TEXT,
            end_date TEXT,
            start_time TEXT,
            end_time TEXT,
            trainer_id INTEGER,
            status TEXT NOT NULL DEFAULT 'active'
                CHECK(status IN ('active', 'completed', 'cancelled')),
            created_at TEXT NOT NULL,
            updated_at TEXT,
            FOREIGN KEY (course_id) REFERENCES courses(id),
            FOREIGN KEY (branch_id) REFERENCES branches(id),
            FOREIGN KEY (trainer_id) REFERENCES users(id)
        )
    """)

    # ---------- STUDENT BATCH MAP ----------
    cur.execute("""
        CREATE TABLE IF NOT EXISTS student_batches (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            student_id INTEGER NOT NULL,
            batch_id INTEGER NOT NULL,
            joined_on TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'active'
                CHECK(status IN ('active', 'completed', 'dropped')),
            created_at TEXT NOT NULL,
            updated_at TEXT,
            UNIQUE(student_id, batch_id),
            FOREIGN KEY (student_id) REFERENCES students(id) ON DELETE CASCADE,
            FOREIGN KEY (batch_id) REFERENCES batches(id) ON DELETE CASCADE
        )
    """)

    # ---------- ATTENDANCE RECORDS ----------
    cur.execute("""
        CREATE TABLE IF NOT EXISTS attendance_records (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            attendance_date TEXT NOT NULL,
            student_id INTEGER NOT NULL,
            batch_id INTEGER NOT NULL,
            branch_id INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'absent'
                CHECK(status IN ('present', 'absent', 'late', 'leave')),
            remarks TEXT,
            marked_by INTEGER,
            created_at TEXT NOT NULL,
            updated_at TEXT,
            UNIQUE(attendance_date, student_id, batch_id),
            FOREIGN KEY (student_id) REFERENCES students(id) ON DELETE CASCADE,
            FOREIGN KEY (batch_id) REFERENCES batches(id) ON DELETE CASCADE,
            FOREIGN KEY (branch_id) REFERENCES branches(id),
            FOREIGN KEY (marked_by) REFERENCES users(id)
        )
    """)

    # ---------- ATTENDANCE TIME WARNINGS ----------
    cur.execute("""
        CREATE TABLE IF NOT EXISTS attendance_time_warnings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            batch_id INTEGER NOT NULL,
            branch_id INTEGER NOT NULL,
            student_id INTEGER NOT NULL,
            attendance_date TEXT NOT NULL,
            attendance_status TEXT NOT NULL,
            marked_at TEXT NOT NULL,
            actual_time TEXT NOT NULL,
            batch_start_time TEXT,
            batch_end_time TEXT,
            warning_type TEXT NOT NULL
                CHECK(warning_type IN ('before_start', 'after_end')),
            reason TEXT,
            marked_by INTEGER,
            FOREIGN KEY (batch_id) REFERENCES batches(id) ON DELETE CASCADE,
            FOREIGN KEY (branch_id) REFERENCES branches(id),
            FOREIGN KEY (student_id) REFERENCES students(id) ON DELETE CASCADE,
            FOREIGN KEY (marked_by) REFERENCES users(id)
        )
    """)

    # ---------- ATTENDANCE CALENDAR SETTINGS ----------
    cur.execute("""
        CREATE TABLE IF NOT EXISTS attendance_calendar_settings (
            id INTEGER PRIMARY KEY CHECK(id = 1),
            working_days TEXT NOT NULL DEFAULT '0,1,2,3,4,5',
            created_at TEXT NOT NULL,
            updated_at TEXT
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS attendance_holidays (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            holiday_date TEXT NOT NULL UNIQUE,
            title TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT
        )
    """)

    # Tenant-scoped calendar rules used by the Reports attendance module.
    # The legacy singleton tables above remain for backward compatibility.
    cur.execute("""
        CREATE TABLE IF NOT EXISTS tenant_attendance_calendar_settings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            institute_id INTEGER NOT NULL UNIQUE,
            working_days TEXT NOT NULL DEFAULT '0,1,2,3,4,5',
            created_at TEXT NOT NULL,
            updated_at TEXT
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS tenant_attendance_holidays (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            institute_id INTEGER NOT NULL,
            holiday_date TEXT NOT NULL,
            title TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT,
            UNIQUE(institute_id, holiday_date)
        )
    """)

    # ---------- ATTENDANCE FOLLOWUPS ----------
    cur.execute("""
        CREATE TABLE IF NOT EXISTS attendance_followups (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            institute_id INTEGER NOT NULL DEFAULT 1,
            student_id INTEGER NOT NULL,
            branch_id INTEGER NOT NULL,
            batch_id INTEGER,
            followup_date TEXT NOT NULL,
            reason TEXT,
            action_taken TEXT,
            followup_status TEXT NOT NULL DEFAULT 'pending'
                CHECK(followup_status IN ('pending', 'contacted', 'resolved', 'no_response')),
            last_followup_date TEXT,
            remarks TEXT,
            notes TEXT,
            created_by INTEGER,
            contact_channel TEXT,
            contact_person TEXT,
            next_followup_date TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT,
            FOREIGN KEY (student_id) REFERENCES students(id) ON DELETE CASCADE,
            FOREIGN KEY (branch_id) REFERENCES branches(id) ON DELETE CASCADE,
            FOREIGN KEY (batch_id) REFERENCES batches(id) ON DELETE SET NULL,
            FOREIGN KEY (created_by) REFERENCES users(id)
        )
    """)

    # ---------- INVOICES ----------
    cur.execute("""
        CREATE TABLE IF NOT EXISTS invoices (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            institute_id INTEGER NOT NULL,
            invoice_no TEXT NOT NULL UNIQUE,
            student_id INTEGER NOT NULL,
            invoice_date TEXT NOT NULL,
            subtotal REAL NOT NULL DEFAULT 0,
            discount_type TEXT NOT NULL DEFAULT 'none'
                CHECK(discount_type IN ('none', 'fixed', 'percentage')),
            discount_value REAL NOT NULL DEFAULT 0,
            discount_amount REAL NOT NULL DEFAULT 0,
            total_amount REAL NOT NULL DEFAULT 0,
            installment_type TEXT NOT NULL DEFAULT 'full'
                CHECK(installment_type IN ('full', 'custom')),
            notes TEXT,
            status TEXT NOT NULL DEFAULT 'unpaid'
                CHECK(status IN ('unpaid', 'partially_paid', 'paid', 'cancelled', 'write_off', 'partially_written_off')),
            created_by INTEGER NOT NULL,
            branch_id INTEGER,
            created_at TEXT NOT NULL,
            updated_at TEXT,
            FOREIGN KEY (student_id) REFERENCES students(id),
            FOREIGN KEY (created_by) REFERENCES users(id),
            FOREIGN KEY (branch_id) REFERENCES branches(id)
        )
    """)

    # ---------- INVOICE ITEMS ----------
    cur.execute("""
        CREATE TABLE IF NOT EXISTS invoice_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            invoice_id INTEGER NOT NULL,
            course_id INTEGER,
            description TEXT NOT NULL,
            quantity INTEGER NOT NULL DEFAULT 1,
            unit_price REAL NOT NULL DEFAULT 0,
            discount REAL NOT NULL DEFAULT 0,
            line_total REAL NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            FOREIGN KEY (invoice_id) REFERENCES invoices(id) ON DELETE CASCADE,
            FOREIGN KEY (course_id) REFERENCES courses(id)
        )
    """)

    # ---------- INSTALLMENT PLANS ----------
    cur.execute("""
        CREATE TABLE IF NOT EXISTS installment_plans (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            invoice_id INTEGER NOT NULL,
            installment_no INTEGER NOT NULL,
            due_date TEXT NOT NULL,
            amount_due REAL NOT NULL DEFAULT 0,
            amount_paid REAL NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'pending'
                CHECK(status IN ('pending', 'partially_paid', 'paid', 'overdue')),
            remarks TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT,
            FOREIGN KEY (invoice_id) REFERENCES invoices(id) ON DELETE CASCADE
        )
    """)

    # ---------- RECEIPTS ----------
    cur.execute("""
        CREATE TABLE IF NOT EXISTS receipts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            institute_id INTEGER NOT NULL,
            receipt_no TEXT NOT NULL UNIQUE,
            invoice_id INTEGER NOT NULL,
            receipt_date TEXT NOT NULL,
            amount_received REAL NOT NULL DEFAULT 0,
            payment_mode TEXT DEFAULT 'cash',
            notes TEXT,
            created_by INTEGER NOT NULL,
            created_at TEXT NOT NULL,
            FOREIGN KEY (invoice_id) REFERENCES invoices(id) ON DELETE CASCADE,
            FOREIGN KEY (created_by) REFERENCES users(id)
        )
    """)

    from services.cashfree_payments import init_sqlite_schema
    init_sqlite_schema(conn)

    # ---------- BAD DEBT WRITE-OFFS ----------
    cur.execute("""
        CREATE TABLE IF NOT EXISTS bad_debt_writeoffs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            institute_id INTEGER NOT NULL,
            reference_no TEXT,
            invoice_id INTEGER NOT NULL,
            amount_written_off REAL NOT NULL,
            paid_amount REAL NOT NULL DEFAULT 0,
            reason TEXT NOT NULL,
            student_status_at_writeoff TEXT,
            authorized_by INTEGER,
            writeoff_date TEXT NOT NULL,
            notes TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT,
            FOREIGN KEY (invoice_id) REFERENCES invoices(id),
            FOREIGN KEY (authorized_by) REFERENCES users(id)
        )
    """)

    # ---------- EXPENSE CATEGORIES ----------
    cur.execute("""
        CREATE TABLE IF NOT EXISTS expense_categories (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            category_name TEXT NOT NULL UNIQUE,
            is_active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL
        )
    """)

    # ---------- EXPENSES ----------
    cur.execute("""
        CREATE TABLE IF NOT EXISTS expenses (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            institute_id INTEGER NOT NULL,
            expense_date TEXT NOT NULL,
            branch_id INTEGER NOT NULL,
            category_id INTEGER NOT NULL,
            title TEXT NOT NULL,
            amount REAL NOT NULL DEFAULT 0,
            payment_mode TEXT NOT NULL
                CHECK(payment_mode IN ('cash', 'upi', 'bank_transfer', 'card')),
            reference_no TEXT,
            notes TEXT,
            created_by INTEGER NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT,
            FOREIGN KEY (branch_id) REFERENCES branches(id),
            FOREIGN KEY (category_id) REFERENCES expense_categories(id),
            FOREIGN KEY (created_by) REFERENCES users(id)
        )
    """)

    # ---------- ACTIVITY LOGS ----------
    cur.execute("""
        CREATE TABLE IF NOT EXISTS activity_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            institute_id INTEGER,
            user_id INTEGER,
            branch_id INTEGER,
            action_type TEXT NOT NULL,
            module_name TEXT NOT NULL,
            record_id INTEGER,
            description TEXT NOT NULL,
            created_at TEXT NOT NULL,
            FOREIGN KEY (user_id) REFERENCES users(id),
            FOREIGN KEY (branch_id) REFERENCES branches(id),
            FOREIGN KEY (institute_id) REFERENCES institutes(id)
        )
    """)

    # ---------- ASSETS ----------
    cur.execute("""
        CREATE TABLE IF NOT EXISTS assets (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            institute_id INTEGER NOT NULL,
            asset_code TEXT NOT NULL,
            asset_name TEXT NOT NULL,
            category TEXT NOT NULL,
            brand TEXT,
            purchase_date TEXT,
            purchase_cost REAL DEFAULT 0,
            condition TEXT DEFAULT 'Good'
                CHECK(condition IN ('Good', 'Repair', 'Damaged')),
            status TEXT DEFAULT 'Active'
                CHECK(status IN ('Active', 'In Repair', 'Disposed')),
            branch_id INTEGER,
            created_at TEXT NOT NULL,
            updated_at TEXT,
            UNIQUE (institute_id, asset_code),
            FOREIGN KEY (institute_id) REFERENCES institutes(id) ON DELETE CASCADE,
            FOREIGN KEY (branch_id) REFERENCES branches(id)
        )
    """)

    # ---------- ASSET ALLOCATION ----------
    cur.execute("""
        CREATE TABLE IF NOT EXISTS asset_allocation (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            institute_id INTEGER NOT NULL,
            asset_id INTEGER NOT NULL,
            assigned_to TEXT NOT NULL,
            assigned_role TEXT NOT NULL
                CHECK(assigned_role IN ('staff', 'student')),
            assigned_date TEXT NOT NULL,
            return_date TEXT,
            status TEXT DEFAULT 'Allocated'
                CHECK(status IN ('Allocated', 'Returned')),
            created_at TEXT NOT NULL,
            updated_at TEXT,
            FOREIGN KEY (institute_id) REFERENCES institutes(id) ON DELETE CASCADE,
            FOREIGN KEY (asset_id) REFERENCES assets(id) ON DELETE CASCADE
        )
    """)

    # ---------- ASSET LOGS ----------
    cur.execute("""
        CREATE TABLE IF NOT EXISTS asset_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            institute_id INTEGER NOT NULL,
            asset_id INTEGER NOT NULL,
            action TEXT NOT NULL
                CHECK(action IN ('Created', 'Assigned', 'Returned', 'Repaired', 'Disposed', 'Updated')),
            description TEXT,
            done_by INTEGER,
            created_at TEXT NOT NULL,
            FOREIGN KEY (institute_id) REFERENCES institutes(id) ON DELETE CASCADE,
            FOREIGN KEY (asset_id) REFERENCES assets(id) ON DELETE CASCADE,
            FOREIGN KEY (done_by) REFERENCES users(id)
        )
    """)
    # ---------- REMINDER LOGS ----------
    cur.execute("""
        CREATE TABLE IF NOT EXISTS reminder_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            institute_id INTEGER NOT NULL DEFAULT 1,
            student_id INTEGER NOT NULL,
            invoice_id INTEGER NOT NULL,
            installment_id INTEGER NOT NULL,
            phone_number TEXT,
            reminder_type TEXT NOT NULL,
            message_text TEXT NOT NULL,
            status TEXT NOT NULL,
            sent_via TEXT NOT NULL,
            followup_note TEXT,
            sent_by INTEGER,
            sent_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY(institute_id) REFERENCES institutes(id) ON DELETE CASCADE,
            FOREIGN KEY(student_id) REFERENCES students(id),
            FOREIGN KEY(invoice_id) REFERENCES invoices(id),
            FOREIGN KEY(installment_id) REFERENCES installment_plans(id),
            FOREIGN KEY(sent_by) REFERENCES users(id)
        )
    """)

    # ---------- LEAVE REQUESTS ----------
    cur.execute("""
        CREATE TABLE IF NOT EXISTS leave_requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            student_id INTEGER NOT NULL,
            from_date TEXT NOT NULL,
            to_date TEXT NOT NULL,
            reason TEXT NOT NULL,
            document_filename TEXT,
            status TEXT NOT NULL DEFAULT 'pending'
                CHECK(status IN ('pending', 'approved', 'rejected')),
            reviewed_by INTEGER,
            reviewed_at TEXT,
            review_notes TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT,
            FOREIGN KEY (student_id) REFERENCES students(id) ON DELETE CASCADE,
            FOREIGN KEY (reviewed_by) REFERENCES users(id)
        )
    """)

    # ---------- LMS TABLES ----------
    cur.execute("""
        CREATE TABLE IF NOT EXISTS lms_programs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            course_id INTEGER,
            program_name TEXT NOT NULL,
            program_reference_name TEXT,
            slug TEXT NOT NULL UNIQUE,
            description TEXT,
            thumbnail_path TEXT,
            is_published INTEGER NOT NULL DEFAULT 0,
            is_active INTEGER NOT NULL DEFAULT 1,
            is_deleted INTEGER NOT NULL DEFAULT 0,
            created_by INTEGER,
            created_at TEXT NOT NULL,
            updated_at TEXT,
            FOREIGN KEY (course_id) REFERENCES courses(id),
            FOREIGN KEY (created_by) REFERENCES users(id)
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS lms_program_shares (
            id VARCHAR(32) PRIMARY KEY,
            program_id INTEGER NOT NULL REFERENCES lms_programs(id),
            recipient_institute_id INTEGER NOT NULL,
            allow_copy INTEGER NOT NULL DEFAULT 0,
            UNIQUE (program_id, recipient_institute_id)
        )
    """)
    # Migration: add is_deleted to lms_programs if it doesn't exist yet
    _lp_cols = _get_table_columns_set(cur, "lms_programs")
    if 'program_reference_name' not in _lp_cols:
        cur.execute("ALTER TABLE lms_programs ADD COLUMN program_reference_name TEXT")
        cur.execute("""
            UPDATE lms_programs
            SET program_reference_name = program_name
            WHERE program_reference_name IS NULL OR TRIM(program_reference_name) = ''
        """)
    if 'is_deleted' not in _lp_cols:
        cur.execute("ALTER TABLE lms_programs ADD COLUMN is_deleted INTEGER NOT NULL DEFAULT 0")

    cur.execute("""
        CREATE TABLE IF NOT EXISTS lms_chapters (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            program_id INTEGER NOT NULL,
            chapter_title TEXT NOT NULL,
            chapter_order INTEGER NOT NULL DEFAULT 1,
            description TEXT,
            is_active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL,
            updated_at TEXT,
            FOREIGN KEY (program_id) REFERENCES lms_programs(id) ON DELETE CASCADE
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS lms_topics (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chapter_id INTEGER NOT NULL,
            topic_title TEXT NOT NULL,
            topic_order INTEGER NOT NULL DEFAULT 1,
            short_description TEXT,
            estimated_minutes INTEGER,
            content_type TEXT NOT NULL DEFAULT 'lesson',
            is_preview INTEGER NOT NULL DEFAULT 0,
            is_active INTEGER NOT NULL DEFAULT 1,
            is_required INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            updated_at TEXT,
            FOREIGN KEY (chapter_id) REFERENCES lms_chapters(id) ON DELETE CASCADE
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS lms_topic_contents (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            topic_id INTEGER NOT NULL,
            content_mode TEXT NOT NULL DEFAULT 'text',
            content_title TEXT NOT NULL,
            external_url TEXT,
            file_path TEXT,
            content_body TEXT,
            display_order INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL,
            updated_at TEXT,
            FOREIGN KEY (topic_id) REFERENCES lms_topics(id) ON DELETE CASCADE
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS lms_topic_attachments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            topic_id INTEGER NOT NULL,
            attachment_type TEXT NOT NULL DEFAULT 'other',
            file_name TEXT NOT NULL,
            file_size INTEGER NOT NULL DEFAULT 0,
            file_path TEXT NOT NULL,
            description TEXT,
            uploaded_by INTEGER,
            is_required INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            updated_at TEXT,
            FOREIGN KEY (topic_id) REFERENCES lms_topics(id) ON DELETE CASCADE,
            FOREIGN KEY (uploaded_by) REFERENCES users(id)
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS lms_content_revisions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            content_id INTEGER NOT NULL,
            master_topic_id INTEGER,
            revision_no INTEGER NOT NULL,
            action_type TEXT NOT NULL,
            approval_status TEXT NOT NULL DEFAULT 'approved',
            snapshot_json TEXT NOT NULL,
            change_note TEXT,
            created_by INTEGER,
            created_at TEXT NOT NULL,
            reviewed_by INTEGER,
            reviewed_at TEXT,
            review_note TEXT,
            UNIQUE(content_id, revision_no)
        )
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS idx_lms_content_revision_topic ON lms_content_revisions(master_topic_id, created_at)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_lms_content_revision_approval ON lms_content_revisions(approval_status, created_at)")

    cur.execute("""
        CREATE TABLE IF NOT EXISTS lms_program_resources (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            program_id INTEGER NOT NULL,
            resource_title TEXT NOT NULL,
            resource_type TEXT NOT NULL DEFAULT 'other',
            file_path TEXT,
            is_active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL,
            updated_at TEXT,
            FOREIGN KEY (program_id) REFERENCES lms_programs(id) ON DELETE CASCADE
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS lms_mock_tests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            program_id INTEGER,
            chapter_id INTEGER,
            topic_id INTEGER,
            test_title TEXT NOT NULL,
            description TEXT,
            total_marks REAL NOT NULL DEFAULT 0,
            pass_marks REAL NOT NULL DEFAULT 0,
            is_active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL,
            FOREIGN KEY (program_id) REFERENCES lms_programs(id),
            FOREIGN KEY (chapter_id) REFERENCES lms_chapters(id),
            FOREIGN KEY (topic_id) REFERENCES lms_topics(id)
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS lms_student_program_access (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            student_id INTEGER NOT NULL,
            program_id INTEGER NOT NULL,
            batch_id INTEGER,
            access_start_date TEXT,
            access_end_date TEXT,
            access_status TEXT NOT NULL DEFAULT 'active',
            is_active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL,
            updated_at TEXT,
            FOREIGN KEY (student_id) REFERENCES students(id),
            FOREIGN KEY (program_id) REFERENCES lms_programs(id),
            FOREIGN KEY (batch_id) REFERENCES batches(id)
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS lms_batch_program_access (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            batch_id INTEGER NOT NULL,
            program_id INTEGER NOT NULL,
            access_start_date TEXT,
            access_end_date TEXT,
            is_active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL,
            updated_at TEXT,
            UNIQUE(batch_id, program_id),
            FOREIGN KEY (batch_id) REFERENCES batches(id),
            FOREIGN KEY (program_id) REFERENCES lms_programs(id)
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS lms_course_program_map (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            course_id INTEGER NOT NULL,
            program_id INTEGER NOT NULL,
            display_order INTEGER NOT NULL DEFAULT 0,
            created_by INTEGER,
            created_at TEXT NOT NULL DEFAULT (datetime('now')),
            UNIQUE(course_id, program_id),
            FOREIGN KEY (course_id) REFERENCES courses(id),
            FOREIGN KEY (program_id) REFERENCES lms_programs(id)
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS lms_student_topic_progress (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            student_id INTEGER NOT NULL,
            topic_id INTEGER NOT NULL,
            completion_percentage REAL NOT NULL DEFAULT 0,
            last_accessed TEXT,
            time_spent_minutes INTEGER NOT NULL DEFAULT 0,
            UNIQUE(student_id, topic_id),
            FOREIGN KEY (student_id) REFERENCES students(id),
            FOREIGN KEY (topic_id) REFERENCES lms_topics(id)
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS lms_student_test_results (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            student_id INTEGER NOT NULL,
            test_id INTEGER NOT NULL,
            score REAL,
            total_marks REAL,
            obtained_percentage REAL,
            test_date TEXT,
            FOREIGN KEY (student_id) REFERENCES students(id),
            FOREIGN KEY (test_id) REFERENCES lms_mock_tests(id)
        )
    """)

    # Reusable LMS content library tables (additive, backward-compatible)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS lms_master_chapters (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            description TEXT,
            status TEXT NOT NULL DEFAULT 'active',
            created_by INTEGER,
            created_at TEXT NOT NULL,
            updated_at TEXT,
            FOREIGN KEY (created_by) REFERENCES users(id)
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS lms_question_bank (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chapter_id INTEGER NOT NULL,
            master_topic_id INTEGER,
            question_text TEXT NOT NULL,
            option_a TEXT NOT NULL,
            option_b TEXT NOT NULL,
            option_c TEXT NOT NULL,
            option_d TEXT NOT NULL,
            correct_option TEXT NOT NULL CHECK(correct_option IN ('A', 'B', 'C', 'D')),
            question_type TEXT NOT NULL DEFAULT 'MCQ',
            FOREIGN KEY (chapter_id) REFERENCES lms_master_chapters(id) ON DELETE CASCADE,
            FOREIGN KEY (master_topic_id) REFERENCES lms_master_topics(id) ON DELETE SET NULL
        )
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS idx_lms_question_bank_chapter ON lms_question_bank(chapter_id)")

    # Migration: add master_topic_id to lms_question_bank if it doesn't exist yet
    _qb_cols = _get_table_columns_set(cur, "lms_question_bank")
    if 'master_topic_id' not in _qb_cols:
        cur.execute("ALTER TABLE lms_question_bank ADD COLUMN master_topic_id INTEGER")

    cur.execute("CREATE INDEX IF NOT EXISTS idx_lms_question_bank_topic ON lms_question_bank(master_topic_id)")


    cur.execute("""
        CREATE TABLE IF NOT EXISTS lms_chapter_mock_attempts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            student_id INTEGER NOT NULL,
            chapter_id INTEGER NOT NULL,
            question_ids_json TEXT NOT NULL,
            submitted_answers_json TEXT NOT NULL,
            correct_answers_json TEXT NOT NULL,
            correct_count INTEGER NOT NULL DEFAULT 0,
            total_questions INTEGER NOT NULL DEFAULT 0,
            score_percent REAL NOT NULL DEFAULT 0,
            submitted_at TEXT NOT NULL DEFAULT (datetime('now')),
            FOREIGN KEY (student_id) REFERENCES students(id),
            FOREIGN KEY (chapter_id) REFERENCES lms_master_chapters(id) ON DELETE CASCADE
        )
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS idx_lms_chapter_mock_attempts_student_chapter
        ON lms_chapter_mock_attempts(student_id, chapter_id, submitted_at)
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS lms_final_exam_applications (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            student_id INTEGER NOT NULL,
            course_id INTEGER NOT NULL,
            verified_name TEXT NOT NULL,
            verified_phone TEXT NOT NULL,
            verified_dob TEXT NOT NULL,
            requested_exam_date TEXT NOT NULL,
            status TEXT DEFAULT 'PENDING',
            applied_on TEXT NOT NULL,
            FOREIGN KEY(student_id) REFERENCES students(id)
        )
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS idx_lms_final_exam_applications_student_course
        ON lms_final_exam_applications(student_id, course_id, status)
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS lms_final_exam_attempts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            application_id INTEGER NOT NULL UNIQUE,
            student_id INTEGER NOT NULL,
            course_id INTEGER NOT NULL,
            question_ids_json TEXT NOT NULL,
            submitted_answers_json TEXT NOT NULL,
            correct_answers_json TEXT NOT NULL,
            correct_count INTEGER NOT NULL DEFAULT 0,
            total_questions INTEGER NOT NULL DEFAULT 0,
            score_percent REAL NOT NULL DEFAULT 0,
            submitted_at TEXT NOT NULL DEFAULT (datetime('now')),
            FOREIGN KEY (application_id) REFERENCES lms_final_exam_applications(id),
            FOREIGN KEY (student_id) REFERENCES students(id)
        )
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS idx_lms_final_exam_attempts_student_course
        ON lms_final_exam_attempts(student_id, course_id, submitted_at)
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS lms_master_topics (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            master_chapter_id INTEGER NOT NULL,
            title TEXT NOT NULL,
            short_description TEXT,
            topic_order INTEGER NOT NULL DEFAULT 1,
            status TEXT NOT NULL DEFAULT 'active',
            created_at TEXT NOT NULL,
            updated_at TEXT,
            FOREIGN KEY (master_chapter_id) REFERENCES lms_master_chapters(id) ON DELETE CASCADE
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS lms_program_chapters (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            program_id INTEGER NOT NULL,
            master_chapter_id INTEGER NOT NULL,
            chapter_order INTEGER NOT NULL DEFAULT 1,
            custom_title TEXT,
            is_visible INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL,
            UNIQUE(program_id, master_chapter_id),
            FOREIGN KEY (program_id) REFERENCES lms_programs(id) ON DELETE CASCADE,
            FOREIGN KEY (master_chapter_id) REFERENCES lms_master_chapters(id)
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS lms_master_topic_progress (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            student_id INTEGER NOT NULL,
            program_id INTEGER NOT NULL,
            master_topic_id INTEGER NOT NULL,
            is_completed INTEGER NOT NULL DEFAULT 0,
            completed_at TEXT,
            created_at TEXT NOT NULL DEFAULT (datetime('now')),
            updated_at TEXT DEFAULT (datetime('now')),
            UNIQUE(student_id, program_id, master_topic_id),
            FOREIGN KEY (student_id) REFERENCES students(id),
            FOREIGN KEY (program_id) REFERENCES lms_programs(id),
            FOREIGN KEY (master_topic_id) REFERENCES lms_master_topics(id)
        )
    """)

    last_activity_cols = _get_table_columns_set(cur, "student_program_last_activity")
    if not last_activity_cols:
        cur.execute("""
            CREATE TABLE IF NOT EXISTS student_program_last_activity (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                student_id INTEGER NOT NULL,
                program_id INTEGER NOT NULL,
                master_topic_id INTEGER NOT NULL,
                updated_at TEXT NOT NULL DEFAULT (datetime('now')),
                FOREIGN KEY (student_id) REFERENCES students(id),
                FOREIGN KEY (program_id) REFERENCES lms_programs(id),
                FOREIGN KEY (master_topic_id) REFERENCES lms_master_topics(id)
            )
        """)
    else:
        last_activity_cols = _get_table_columns_set(cur, "student_program_last_activity")
        # Existing production tables may have been created with an older shape.
        # Add only missing columns; do not drop/recreate or discard data.
        if "id" not in last_activity_cols:
            try:
                cur.execute("ALTER TABLE student_program_last_activity ADD COLUMN id INTEGER")
            except Exception:
                pass
        if "student_id" not in last_activity_cols:
            try:
                cur.execute("ALTER TABLE student_program_last_activity ADD COLUMN student_id INTEGER")
            except Exception:
                pass
        if "program_id" not in last_activity_cols:
            try:
                cur.execute("ALTER TABLE student_program_last_activity ADD COLUMN program_id INTEGER")
            except Exception:
                pass
        if "master_topic_id" not in last_activity_cols:
            try:
                cur.execute("ALTER TABLE student_program_last_activity ADD COLUMN master_topic_id INTEGER")
            except Exception:
                pass
        if "updated_at" not in last_activity_cols:
            try:
                cur.execute("ALTER TABLE student_program_last_activity ADD COLUMN updated_at TEXT")
            except Exception:
                pass
    # --- Phase 7 Migration: LMS & Exams Multi-Tenant Scoping ---
    lms_tenant_tables = [
        "lms_programs",
        "lms_assignments",
        "lms_assignment_submissions",
        "lms_batch_program_access",
        "lms_student_program_access",
        "lms_student_topic_progress",
        "lms_master_topic_progress",
        "lms_final_exam_applications",
        "lms_final_exam_attempts",
        "lms_chapter_mock_attempts",
        "lms_master_chapters",
        "lms_master_topics",
        "lms_question_bank",
        "certificates",
        "certificate_templates",
        "certificate_settings",
        "certificate_audit_logs",
        "activity_logs",
        "bad_debt_writeoffs",
        "company_profile",
    ]
    for tbl in lms_tenant_tables:
        cols = _get_table_columns_set(cur, tbl)
        if "institute_id" not in cols:
            try:
                cur.execute(f"ALTER TABLE `{tbl}` ADD COLUMN institute_id INT DEFAULT 1")
            except Exception:
                pass
        if "is_shared" not in cols and tbl in ("lms_master_chapters", "lms_master_topics", "lms_question_bank"):
            try:
                cur.execute(f"ALTER TABLE `{tbl}` ADD COLUMN is_shared INT DEFAULT 1")
            except Exception:
                pass

    # Backfill institute_id from student/batch tables where available
    cur.execute("""
        UPDATE lms_assignment_submissions
        SET institute_id = COALESCE((SELECT institute_id FROM students WHERE students.id = lms_assignment_submissions.student_id), 1)
        WHERE student_id IS NOT NULL AND (institute_id IS NULL OR institute_id = 1)
    """)
    cur.execute("""
        UPDATE lms_batch_program_access
        SET institute_id = COALESCE((SELECT institute_id FROM batches WHERE batches.id = lms_batch_program_access.batch_id), 1)
        WHERE batch_id IS NOT NULL AND (institute_id IS NULL OR institute_id = 1)
    """)
    cur.execute("""
        UPDATE lms_student_program_access
        SET institute_id = COALESCE((SELECT institute_id FROM students WHERE students.id = lms_student_program_access.student_id), 1)
        WHERE student_id IS NOT NULL AND (institute_id IS NULL OR institute_id = 1)
    """)
    cur.execute("""
        UPDATE lms_student_topic_progress
        SET institute_id = COALESCE((SELECT institute_id FROM students WHERE students.id = lms_student_topic_progress.student_id), 1)
        WHERE student_id IS NOT NULL AND (institute_id IS NULL OR institute_id = 1)
    """)
    cur.execute("""
        UPDATE lms_master_topic_progress
        SET institute_id = COALESCE((SELECT institute_id FROM students WHERE students.id = lms_master_topic_progress.student_id), 1)
        WHERE student_id IS NOT NULL AND (institute_id IS NULL OR institute_id = 1)
    """)
    cur.execute("""
        UPDATE lms_final_exam_applications
        SET institute_id = COALESCE((SELECT institute_id FROM students WHERE students.id = lms_final_exam_applications.student_id), 1)
        WHERE student_id IS NOT NULL AND (institute_id IS NULL OR institute_id = 1)
    """)
    cur.execute("""
        UPDATE lms_final_exam_attempts
        SET institute_id = COALESCE((SELECT institute_id FROM students WHERE students.id = lms_final_exam_attempts.student_id), 1)
        WHERE student_id IS NOT NULL AND (institute_id IS NULL OR institute_id = 1)
    """)
    cur.execute("""
        UPDATE lms_chapter_mock_attempts
        SET institute_id = COALESCE((SELECT institute_id FROM students WHERE students.id = lms_chapter_mock_attempts.student_id), 1)
        WHERE student_id IS NOT NULL AND (institute_id IS NULL OR institute_id = 1)
    """)

    if getattr(Config, "DB_TYPE", "sqlite") != "mysql":
        try:
            cur.execute("""
                UPDATE student_program_last_activity
                SET updated_at = datetime('now')
                WHERE updated_at IS NULL OR updated_at = ''
            """)

            cur.execute("PRAGMA index_list(student_program_last_activity)")
            has_last_activity_unique = False
            for idx in cur.fetchall():
                if not idx["unique"]:
                    continue
                cur.execute(f"PRAGMA index_info({idx['name']})")
                idx_cols = [row["name"] for row in cur.fetchall()]
                if idx_cols == ["student_id", "program_id"]:
                    has_last_activity_unique = True
                    break

            if not has_last_activity_unique:
                cur.execute("""
                    DELETE FROM student_program_last_activity
                    WHERE student_id IS NOT NULL
                      AND program_id IS NOT NULL
                      AND rowid NOT IN (
                          SELECT rowid
                          FROM (
                              SELECT
                                  rowid,
                                  ROW_NUMBER() OVER (
                                      PARTITION BY student_id, program_id
                                      ORDER BY datetime(updated_at) DESC, COALESCE(id, rowid) DESC, rowid DESC
                                  ) AS rn
                              FROM student_program_last_activity
                              WHERE student_id IS NOT NULL
                                AND program_id IS NOT NULL
                          )
                          WHERE rn = 1
                      )
                """)
                cur.execute("""
                    CREATE UNIQUE INDEX IF NOT EXISTS idx_student_program_last_activity_unique
                    ON student_program_last_activity(student_id, program_id)
                """)
        except Exception:
            pass

    cur.execute("""
        CREATE TABLE IF NOT EXISTS lms_master_topic_bridge (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            master_topic_id INTEGER NOT NULL UNIQUE,
            legacy_topic_id INTEGER NOT NULL UNIQUE,
            created_at TEXT NOT NULL,
            FOREIGN KEY (master_topic_id) REFERENCES lms_master_topics(id) ON DELETE CASCADE,
            FOREIGN KEY (legacy_topic_id) REFERENCES lms_topics(id) ON DELETE CASCADE
        )
    """)

    cur.execute("""
        CREATE INDEX IF NOT EXISTS idx_lms_master_topics_chapter
        ON lms_master_topics(master_chapter_id)
    """)

    cur.execute("""
        CREATE INDEX IF NOT EXISTS idx_lms_program_chapters_program
        ON lms_program_chapters(program_id)
    """)

    cur.execute("""
        CREATE INDEX IF NOT EXISTS idx_lms_program_chapters_chapter
        ON lms_program_chapters(master_chapter_id)
    """)

    cur.execute("""
        CREATE INDEX IF NOT EXISTS idx_lms_master_topic_progress_lookup
        ON lms_master_topic_progress(student_id, program_id, master_topic_id)
    """)

    cur.execute("""
        CREATE INDEX IF NOT EXISTS idx_student_program_last_activity_lookup
        ON student_program_last_activity(student_id, program_id, master_topic_id)
    """)

    cur.execute("""
        CREATE INDEX IF NOT EXISTS idx_lms_master_topic_bridge_master
        ON lms_master_topic_bridge(master_topic_id)
    """)

    # ---------- SAFE MIGRATIONS ----------
    add_column_if_not_exists(cur, "leads", "institute_id", "INTEGER NOT NULL DEFAULT 1")
    add_column_if_not_exists(cur, "followups", "institute_id", "INTEGER NOT NULL DEFAULT 1")
    add_column_if_not_exists(cur, "students", "institute_id", "INTEGER NOT NULL DEFAULT 1")
    add_column_if_not_exists(cur, "student_uploaded_documents", "institute_id", "INTEGER NOT NULL DEFAULT 1")
    add_column_if_not_exists(cur, "student_profile_update_requests", "institute_id", "INTEGER NOT NULL DEFAULT 1")
    add_column_if_not_exists(cur, "student_notes", "institute_id", "INTEGER NOT NULL DEFAULT 1")
    add_column_if_not_exists(cur, "attendance_followups", "institute_id", "INTEGER")
    add_column_if_not_exists(cur, "attendance_followups", "contact_channel", "TEXT")
    add_column_if_not_exists(cur, "attendance_followups", "contact_person", "TEXT")
    add_column_if_not_exists(cur, "attendance_followups", "next_followup_date", "TEXT")

    add_column_if_not_exists(cur, "users", "phone", "TEXT")
    add_column_if_not_exists(cur, "users", "branch_id", "INTEGER")
    add_column_if_not_exists(cur, "users", "can_view_all_branches", "INTEGER NOT NULL DEFAULT 1")
    add_column_if_not_exists(cur, "users", "updated_at", "TEXT")

    add_column_if_not_exists(cur, "students", "gender", "TEXT")
    add_column_if_not_exists(cur, "students", "education_level", "TEXT")
    add_column_if_not_exists(cur, "students", "qualification", "TEXT")
    add_column_if_not_exists(cur, "students", "employment_status", "TEXT DEFAULT 'unemployed'")
    add_column_if_not_exists(cur, "students", "branch_id", "INTEGER")
    add_column_if_not_exists(cur, "students", "student_location", "TEXT")
    add_column_if_not_exists(cur, "students", "date_of_birth", "TEXT")
    add_column_if_not_exists(cur, "students", "parent_name", "TEXT")
    add_column_if_not_exists(cur, "students", "parent_contact", "TEXT")
    add_column_if_not_exists(cur, "students", "father_name", "TEXT")
    add_column_if_not_exists(cur, "students", "mother_name", "TEXT")
    add_column_if_not_exists(cur, "students", "tenth_institution", "TEXT")
    add_column_if_not_exists(cur, "students", "tenth_board", "TEXT")
    add_column_if_not_exists(cur, "students", "tenth_year", "TEXT")
    add_column_if_not_exists(cur, "students", "tenth_percentage", "TEXT")
    add_column_if_not_exists(cur, "students", "puc_institution", "TEXT")
    add_column_if_not_exists(cur, "students", "puc_board", "TEXT")
    add_column_if_not_exists(cur, "students", "puc_stream", "TEXT")
    add_column_if_not_exists(cur, "students", "puc_year", "TEXT")
    add_column_if_not_exists(cur, "students", "puc_percentage", "TEXT")
    add_column_if_not_exists(cur, "students", "degree_institution", "TEXT")
    add_column_if_not_exists(cur, "students", "degree_university", "TEXT")
    add_column_if_not_exists(cur, "students", "degree_course", "TEXT")
    add_column_if_not_exists(cur, "students", "degree_year", "TEXT")
    add_column_if_not_exists(cur, "students", "degree_percentage", "TEXT")
    add_column_if_not_exists(cur, "students", "photo_filename", "TEXT")
    add_column_if_not_exists(cur, "students", "student_signature_filename", "TEXT")
    add_column_if_not_exists(cur, "students", "student_signature_date", "TEXT")
    add_column_if_not_exists(cur, "students", "parent_signature_filename", "TEXT")
    add_column_if_not_exists(cur, "students", "parent_signature_date", "TEXT")
    # Student portal login
    add_column_if_not_exists(cur, "students", "password_hash", "TEXT")
    add_column_if_not_exists(cur, "students", "portal_enabled", "INTEGER NOT NULL DEFAULT 0")
    add_column_if_not_exists(cur, "students", "password_changed_at", "TEXT")
    # Lead-to-student linkage
    add_column_if_not_exists(cur, "students", "lead_id", "INTEGER")
    add_column_if_not_exists(cur, "leads", "branch_id", "INTEGER")
    add_column_if_not_exists(cur, "leads", "conversion_date", "TEXT")
    add_column_if_not_exists(cur, "leads", "parent_discussion_status", "TEXT DEFAULT 'Pending'")
    add_column_if_not_exists(cur, "leads", "visit_status", "TEXT DEFAULT 'Not Visited'")
    add_column_if_not_exists(cur, "leads", "lead_location", "TEXT")
    add_column_if_not_exists(cur, "leads", "email", "TEXT")

    # ---------- SAFE BACKFILL (CRM REDESIGN PHASE 11C) ----------
    # Fill branch_id from assigned user when possible (legacy leads).
    cur.execute("""
        UPDATE leads
        SET branch_id = (
            SELECT u.branch_id
            FROM users u
            WHERE u.id = leads.assigned_to_id
        )
        WHERE branch_id IS NULL
          AND assigned_to_id IS NOT NULL
          AND EXISTS (
              SELECT 1
              FROM users u2
              WHERE u2.id = leads.assigned_to_id
                AND u2.branch_id IS NOT NULL
          )
    """)

    # Approximate historical conversion date for existing converted leads.
    cur.execute("""
        UPDATE leads
        SET conversion_date = COALESCE(substr(updated_at, 1, 10), substr(created_at, 1, 10))
        WHERE conversion_date IS NULL
          AND (status = 'converted' OR stage = 'Converted')
    """)

    cur.execute("""
        UPDATE leads
        SET parent_discussion_status = 'Pending'
        WHERE parent_discussion_status IS NULL
           OR TRIM(parent_discussion_status) = ''
    """)

    cur.execute("""
        UPDATE leads
        SET visit_status = 'Not Visited'
        WHERE visit_status IS NULL
           OR TRIM(visit_status) = ''
    """)

    add_column_if_not_exists(cur, "courses", "course_type", "TEXT DEFAULT 'standard'")
    add_column_if_not_exists(cur, "courses", "institute_id", "INTEGER NOT NULL DEFAULT 1")
    add_column_if_not_exists(cur, "courses", "course_domain", "TEXT")
    add_column_if_not_exists(cur, "courses", "course_category", "TEXT")
    add_column_if_not_exists(cur, "courses", "show_on_website", "INTEGER NOT NULL DEFAULT 0")
    add_column_if_not_exists(cur, "courses", "duration_hours", "INTEGER")
    add_column_if_not_exists(cur, "courses", "course_slug", "TEXT")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_courses_institute_public ON courses(institute_id, is_active, show_on_website)")

    add_column_if_not_exists(cur, "invoices", "branch_id", "INTEGER")
    add_column_if_not_exists(cur, "invoices", "sms_token", "TEXT")
    add_column_if_not_exists(cur, "invoices", "sms_sent_at", "TEXT")

    add_column_if_not_exists(cur, "invoice_items", "discount", "REAL NOT NULL DEFAULT 0")

    add_column_if_not_exists(cur, "receipts", "payment_mode", "TEXT DEFAULT 'cash'")
    add_column_if_not_exists(cur, "receipts", "notes", "TEXT")
    add_column_if_not_exists(cur, "receipts", "sms_token", "TEXT")
    add_column_if_not_exists(cur, "receipts", "sms_sent_at", "TEXT")

    add_column_if_not_exists(cur, "branches", "no_of_computers", "INTEGER NOT NULL DEFAULT 0")
    add_column_if_not_exists(cur, "branches", "opening_time", "TEXT")
    add_column_if_not_exists(cur, "branches", "closing_time", "TEXT")

    add_column_if_not_exists(cur, "student_batches", "uses_own_laptop", "INTEGER NOT NULL DEFAULT 0")

    # LMS rich text and interactive image support
    add_column_if_not_exists(cur, "lms_topic_contents", "hotspots_json", "TEXT")
    add_column_if_not_exists(cur, "lms_topic_contents", "master_topic_id", "INTEGER")
    add_column_if_not_exists(cur, "lms_topic_attachments", "master_topic_id", "INTEGER")

    # Phase 8: soft-archive flag for fully-migrated legacy chapters
    add_column_if_not_exists(cur, "lms_chapters", "is_archived", "INTEGER NOT NULL DEFAULT 0")

    cur.execute("""
        CREATE INDEX IF NOT EXISTS idx_lms_topic_contents_master_topic
        ON lms_topic_contents(master_topic_id)
    """)

    cur.execute("""
        CREATE INDEX IF NOT EXISTS idx_lms_topic_attachments_master_topic
        ON lms_topic_attachments(master_topic_id)
    """)

    # LMS topic progress tracking
    cur.execute("""
        CREATE TABLE IF NOT EXISTS lms_topic_progress (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            student_id INTEGER NOT NULL,
            topic_id INTEGER NOT NULL,
            is_completed INTEGER NOT NULL DEFAULT 0,
            completed_at TEXT,
            UNIQUE(student_id, topic_id)
        )
    """)

    # ---------- MIGRATE attendance_records FK (batch_id: CASCADE -> SET NULL) ----------
    # Makes batch_id nullable so deleting a batch does not wipe attendance history
    try:
        cur.execute("PRAGMA table_info(attendance_records)")
        cols = {row['name']: row for row in cur.fetchall()}
        if cols.get('batch_id') and cols['batch_id']['notnull'] == 1:
            # batch_id is still NOT NULL - recreate table with nullable + SET NULL
            cur.execute("PRAGMA foreign_keys = OFF")
            conn.commit()
            cur.execute("SELECT * FROM attendance_records")
            att_backup = cur.fetchall()
            cur.execute("DROP TABLE IF EXISTS attendance_records")
            cur.execute("""
                CREATE TABLE attendance_records (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    attendance_date TEXT NOT NULL,
                    student_id INTEGER NOT NULL,
                    batch_id INTEGER,
                    branch_id INTEGER NOT NULL,
                    status TEXT NOT NULL DEFAULT 'absent'
                        CHECK(status IN ('present', 'absent', 'late', 'leave')),
                    remarks TEXT,
                    marked_by INTEGER,
                    created_at TEXT NOT NULL,
                    updated_at TEXT,
                    UNIQUE(attendance_date, student_id, batch_id),
                    FOREIGN KEY (student_id) REFERENCES students(id) ON DELETE CASCADE,
                    FOREIGN KEY (batch_id) REFERENCES batches(id) ON DELETE SET NULL,
                    FOREIGN KEY (branch_id) REFERENCES branches(id),
                    FOREIGN KEY (marked_by) REFERENCES users(id)
                )
            """)
            if att_backup:
                for row in att_backup:
                    cur.execute("""
                        INSERT INTO attendance_records
                            (id, attendance_date, student_id, batch_id, branch_id,
                             status, remarks, marked_by, created_at, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """, (
                        row['id'], row['attendance_date'], row['student_id'],
                        row['batch_id'], row['branch_id'], row['status'],
                        row['remarks'], row['marked_by'], row['created_at'], row['updated_at']
                    ))
            conn.commit()
            cur.execute("PRAGMA foreign_keys = ON")
    except Exception as e:
        print(f"Warning: attendance_records FK migration failed: {e}")

    # ---------- MIGRATE asset_logs CONSTRAINT ----------
    # Update asset_logs table to allow 'Updated' action
    try:
        cur.execute("PRAGMA table_info(asset_logs)")
        if cur.fetchone():
            # Create backupof asset_logs data
            cur.execute("SELECT * FROM asset_logs")
            backup_data = cur.fetchall()
            
            # Drop old table and create new one with updated constraint
            cur.execute("DROP TABLE IF EXISTS asset_logs")
            cur.execute("""
                CREATE TABLE asset_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    asset_id INTEGER NOT NULL,
                    action TEXT NOT NULL
                        CHECK(action IN ('Created', 'Assigned', 'Returned', 'Repaired', 'Disposed', 'Updated')),
                    description TEXT,
                    done_by INTEGER,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (asset_id) REFERENCES assets(id) ON DELETE CASCADE,
                    FOREIGN KEY (done_by) REFERENCES users(id)
                )
            """)
            
            # Restore data if exists
            if backup_data:
                for row in backup_data:
                    cur.execute("""
                        INSERT INTO asset_logs (id, asset_id, action, description, done_by, created_at)
                        VALUES (?, ?, ?, ?, ?, ?)
                    """, (row["id"], row["asset_id"], row["action"], row["description"], row["done_by"], row["created_at"]))
    except:
        pass

    # ---------- MULTI-INSTITUTE PHASE 1 FOUNDATION ----------
    cur.execute("""
        CREATE TABLE IF NOT EXISTS institutes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            short_name TEXT NOT NULL,
            slug TEXT NOT NULL UNIQUE,
            status TEXT NOT NULL DEFAULT 'active',
            timezone TEXT NOT NULL DEFAULT 'Asia/Kolkata',
            locale TEXT NOT NULL DEFAULT 'en-IN',
            currency_code TEXT NOT NULL DEFAULT 'INR',
            created_at TEXT NOT NULL,
            updated_at TEXT
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS institute_domains (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            institute_id INTEGER NOT NULL,
            hostname TEXT NOT NULL UNIQUE,
            domain_type TEXT NOT NULL DEFAULT 'platform',
            is_primary INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'active',
            verified_at TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT,
            FOREIGN KEY (institute_id) REFERENCES institutes(id) ON DELETE CASCADE
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS institute_branding (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            institute_id INTEGER NOT NULL UNIQUE,
            display_name TEXT NOT NULL,
            short_name TEXT,
            tagline TEXT,
            logo_path TEXT,
            favicon_path TEXT,
            primary_color TEXT NOT NULL DEFAULT '#2563EB',
            secondary_color TEXT NOT NULL DEFAULT '#16A34A',
            address TEXT,
            phone TEXT,
            email TEXT,
            website TEXT,
            registration_number TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT,
            FOREIGN KEY (institute_id) REFERENCES institutes(id) ON DELETE CASCADE
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS institute_settings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            institute_id INTEGER NOT NULL UNIQUE,
            invoice_prefix TEXT NOT NULL DEFAULT 'INV',
            receipt_prefix TEXT NOT NULL DEFAULT 'RCP',
            student_prefix TEXT NOT NULL DEFAULT 'STU',
            certificate_prefix TEXT NOT NULL DEFAULT 'CERT',
            date_format TEXT NOT NULL DEFAULT 'DD-MMM-YYYY',
            settings_json TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT,
            FOREIGN KEY (institute_id) REFERENCES institutes(id) ON DELETE CASCADE
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS institute_document_sequences (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            institute_id INTEGER NOT NULL,
            document_type TEXT NOT NULL,
            series_prefix TEXT NOT NULL,
            next_value INTEGER NOT NULL DEFAULT 1 CHECK (next_value > 0),
            created_at TEXT NOT NULL,
            updated_at TEXT,
            UNIQUE (institute_id, document_type, series_prefix),
            CHECK (document_type IN ('invoice', 'receipt', 'writeoff', 'asset')),
            FOREIGN KEY (institute_id) REFERENCES institutes(id) ON DELETE CASCADE
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS institute_integrations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            institute_id INTEGER NOT NULL,
            integration_type TEXT NOT NULL,
            provider TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'inactive',
            secret_reference TEXT,
            configuration_json TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT,
            UNIQUE (institute_id, integration_type),
            FOREIGN KEY (institute_id) REFERENCES institutes(id) ON DELETE CASCADE
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS institute_memberships (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            institute_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            membership_role TEXT NOT NULL DEFAULT 'staff',
            is_active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL,
            updated_at TEXT,
            UNIQUE (institute_id, user_id),
            FOREIGN KEY (institute_id) REFERENCES institutes(id) ON DELETE CASCADE,
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS tenant_migration_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            institute_id INTEGER,
            migration_key TEXT NOT NULL,
            status TEXT NOT NULL,
            checkpoint_json TEXT,
            started_by INTEGER,
            started_at TEXT NOT NULL,
            completed_at TEXT,
            error_message TEXT,
            FOREIGN KEY (institute_id) REFERENCES institutes(id) ON DELETE SET NULL,
            FOREIGN KEY (started_by) REFERENCES users(id) ON DELETE SET NULL
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS tenant_security_audit (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            institute_id INTEGER,
            user_id INTEGER,
            student_id INTEGER,
            event_type TEXT NOT NULL,
            request_host TEXT,
            request_path TEXT,
            details_json TEXT,
            created_at TEXT NOT NULL,
            FOREIGN KEY (institute_id) REFERENCES institutes(id) ON DELETE SET NULL,
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE SET NULL,
            FOREIGN KEY (student_id) REFERENCES students(id) ON DELETE SET NULL
        )
    """)
    add_column_if_not_exists(cur, "activity_logs", "institute_id", "INTEGER")
    add_column_if_not_exists(cur, "branches", "institute_id", "INTEGER NOT NULL DEFAULT 1")
    add_column_if_not_exists(cur, "users", "institute_id", "INTEGER NOT NULL DEFAULT 1")
    add_column_if_not_exists(cur, "users", "platform_role", "TEXT")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_activity_logs_institute_created ON activity_logs(institute_id, created_at)")
    cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS uq_branches_institute_code ON branches(institute_id, branch_code)")
    cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS uq_branches_institute_name ON branches(institute_id, branch_name)")
    cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS uq_users_institute_username ON users(institute_id, username)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_branches_institute_active ON branches(institute_id, is_active)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_users_institute_active ON users(institute_id, is_active)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_institute_domains_institute ON institute_domains(institute_id, status)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_institute_memberships_user ON institute_memberships(user_id, is_active)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_tenant_security_audit_institute ON tenant_security_audit(institute_id, created_at)")

    # ---------- DEFAULT COMPANY PROFILE ----------
    cur.execute("SELECT id FROM company_profile WHERE id = 1")
    if not cur.fetchone():
        cur.execute("""
            INSERT INTO company_profile (
                id, company_name, company_short_name, tagline,
                address, phone, email, website, logo_filename, reg_number, updated_at
            ) VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            "Global IT Education",
            "Global IT ERP",
            "ERP System",
            "J C Galaxy Building, 2nd Floor, College Road, Near Ayyapaswamy Temple, Hoskote - 562114",
            "9071717161",
            "help@globaliteducation.com",
            "https://globaliteducation.com",
            None,
            "29AMEPL6934C2ZZ",
            now
        ))

    # ---------- BACKFILL OLD DATA ----------
    # Startup must never create shared credentials or branches. Existing
    # single-institute installations can still have branchless historical rows,
    # so attach them only when institute 1 already has a branch.
    cur.execute("""
        SELECT id
        FROM branches
        WHERE institute_id = 1
        ORDER BY CASE WHEN branch_code = 'HO' THEN 0 ELSE 1 END, id
        LIMIT 1
    """)
    head_office = cur.fetchone()
    head_office_id = head_office["id"] if head_office else None
    if head_office_id is not None:
        cur.execute("UPDATE users SET branch_id = ? WHERE branch_id IS NULL", (head_office_id,))
        cur.execute("UPDATE students SET branch_id = ? WHERE branch_id IS NULL", (head_office_id,))
        cur.execute("UPDATE invoices SET branch_id = ? WHERE branch_id IS NULL", (head_office_id,))
    cur.execute("UPDATE users SET can_view_all_branches = 1 WHERE can_view_all_branches IS NULL")
    cur.execute("UPDATE branches SET institute_id = 1 WHERE institute_id IS NULL")
    cur.execute("UPDATE users SET institute_id = 1 WHERE institute_id IS NULL")

    cur.execute("""
        INSERT OR IGNORE INTO institutes (
            id, name, short_name, slug, status, timezone, locale,
            currency_code, created_at, updated_at
        ) VALUES (1, 'Global IT Education', 'Global IT', 'global-it-education',
                  'active', 'Asia/Kolkata', 'en-IN', 'INR', ?, ?)
    """, (now, now))
    for hostname, is_primary in (("www.globaliterp.com", 1), ("globaliterp.com", 0)):
        cur.execute("""
            INSERT OR IGNORE INTO institute_domains (
                institute_id, hostname, domain_type, is_primary, status,
                verified_at, created_at
            ) VALUES (1, ?, 'custom', ?, 'active', ?, ?)
        """, (hostname, is_primary, now, now))
    cur.execute("""
        INSERT OR IGNORE INTO institute_branding (
            institute_id, display_name, short_name, tagline, logo_path, address,
            phone, email, website, registration_number, created_at, updated_at
        )
        SELECT 1, company_name, company_short_name, tagline, logo_filename, address,
               phone, email, website, reg_number, ?, ?
        FROM company_profile WHERE id = 1
    """, (now, now))
    cur.execute("""
        INSERT OR IGNORE INTO institute_settings (
            institute_id, invoice_prefix, receipt_prefix, student_prefix,
            certificate_prefix, date_format, created_at, updated_at
        ) VALUES (1, 'GIT/B', 'GIT', 'STU', 'GIT', 'DD-MMM-YYYY', ?, ?)
    """, (now, now))
    cur.execute("""
        INSERT OR IGNORE INTO institute_memberships (
            institute_id, user_id, membership_role, is_active, created_at, updated_at
        )
        SELECT institute_id, id,
               CASE WHEN role = 'admin' THEN 'institute_admin' ELSE role END,
               is_active, ?, ?
        FROM users
    """, (now, now))
    cur.execute("UPDATE activity_logs SET institute_id = 1 WHERE institute_id IS NULL")

    # ---------- DEFAULT EXPENSE CATEGORIES ----------
    default_categories = [
        "Rent",
        "Salary",
        "Electricity",
        "Internet",
        "Marketing",
        "Stationery",
        "Travel",
        "Maintenance",
        "Tea/Snacks",
        "Software/Tools",
        "Uncollectible Receivables",
        "Miscellaneous"
    ]

    for category_name in default_categories:
        cur.execute("SELECT id FROM expense_categories WHERE category_name = ?", (category_name,))
        if not cur.fetchone():
            cur.execute("""
                INSERT INTO expense_categories (category_name, is_active, created_at)
                VALUES (?, ?, ?)
            """, (category_name, 1, now))

    # ---------- RECEIPT DATE STANDARDIZATION ----------
    try:
        cur.execute("SELECT id, receipt_date FROM receipts WHERE receipt_date IS NOT NULL")
        receipt_dates = cur.fetchall()

        for receipt in receipt_dates:
            date_str = receipt["receipt_date"]
            if date_str and "-" in date_str:
                parts = date_str.split("-")
                if len(parts) == 3:
                    try:
                        first_part = int(parts[0])
                        if first_part <= 31:
                            day, month, year_val = parts
                            normalized_date = f"{year_val}-{month}-{day}"
                            cur.execute("""
                                UPDATE receipts
                                SET receipt_date = ?
                                WHERE id = ?
                            """, (normalized_date, receipt["id"]))
                    except:
                        pass
    except:
        pass

    # ---------- RECEIPT NUMBER NORMALIZATION ----------
    try:
        cur.execute("""
            SELECT id, receipt_no
            FROM receipts
            WHERE receipt_no LIKE 'GIT/P/%' OR receipt_no LIKE 'RCP%'
            ORDER BY id ASC
        """)
        old_receipts = cur.fetchall()

        for receipt in old_receipts:
            new_receipt_no = f"GIT/{receipt['id']}"
            cur.execute("""
                UPDATE receipts
                SET receipt_no = ?
                WHERE id = ?
            """, (new_receipt_no, receipt["id"]))
    except:
        pass

    # ---------- RECALCULATE INVOICE STATUS ----------
    try:
        cur.execute("SELECT id, total_amount FROM invoices")
        all_invoices = cur.fetchall()

        for invoice in all_invoices:
            invoice_id = invoice["id"]
            total_amount = float(invoice["total_amount"] or 0)

            cur.execute("""
                SELECT IFNULL(SUM(amount_received), 0) AS total_received
                FROM receipts
                WHERE invoice_id = ?
            """, (invoice_id,))
            receipt_result = cur.fetchone()
            total_received = float(receipt_result["total_received"] or 0)

            cur.execute("""
                SELECT IFNULL(SUM(amount_written_off), 0) AS total_written_off
                FROM bad_debt_writeoffs
                WHERE invoice_id = ?
            """, (invoice_id,))
            writeoff_result = cur.fetchone()
            total_written_off = float(writeoff_result["total_written_off"] or 0)

            covered = round(total_received + total_written_off, 2)
            if covered >= round(total_amount, 2) and total_amount > 0:
                if total_written_off > 0:
                    new_status = "write_off"
                else:
                    new_status = "paid"
            elif total_written_off > 0:
                new_status = "partially_written_off"
            elif total_received > 0:
                new_status = "partially_paid"
            else:
                new_status = "unpaid"

            cur.execute("""
                UPDATE invoices
                SET status = ?, updated_at = ?
                WHERE id = ?
            """, (new_status, now, invoice_id))
    except:
        pass

    # ---------- MIGRATIONS ----------
    try:
        # Add branch_id to attendance_followups if missing
        add_column_if_not_exists(cur, 'attendance_followups', 'branch_id', 'INTEGER NOT NULL DEFAULT 1')
        
        # Add last_followup_date to attendance_followups if missing
        add_column_if_not_exists(cur, 'attendance_followups', 'last_followup_date', 'TEXT')
        
        # Add remarks to attendance_followups if missing
        add_column_if_not_exists(cur, 'attendance_followups', 'remarks', 'TEXT')
        add_column_if_not_exists(cur, 'attendance_followups', 'institute_id', 'INTEGER')
        add_column_if_not_exists(cur, 'attendance_followups', 'created_by', 'INTEGER')
        add_column_if_not_exists(cur, 'attendance_followups', 'contact_channel', 'TEXT')
        add_column_if_not_exists(cur, 'attendance_followups', 'contact_person', 'TEXT')
        add_column_if_not_exists(cur, 'attendance_followups', 'next_followup_date', 'TEXT')
        cur.execute("""
            UPDATE attendance_followups
            SET institute_id = (
                SELECT institute_id FROM students
                WHERE students.id = attendance_followups.student_id
            )
            WHERE institute_id IS NULL
        """)

        # Add reason to attendance_time_warnings if missing (added Apr 2026)
        add_column_if_not_exists(cur, 'attendance_time_warnings', 'reason', 'TEXT')
    except Exception:
        pass

    # ---------- ADDRESS FIELDS MIGRATION (Apr 2026) ----------
    try:
        add_column_if_not_exists(cur, 'students', 'pincode', 'TEXT')
        add_column_if_not_exists(cur, 'students', 'locality', 'TEXT')
        add_column_if_not_exists(cur, 'students', 'city', 'TEXT')
        add_column_if_not_exists(cur, 'students', 'state', 'TEXT')
        add_column_if_not_exists(cur, 'students', 'landmark', 'TEXT')
        add_column_if_not_exists(cur, 'students', 'alternate_phone', 'TEXT')
        add_column_if_not_exists(cur, 'students', 'address_type', 'TEXT')
    except:
        pass

    # ---------- SAFE INDEXES (CRM REDESIGN PHASE 2) ----------
    cur.execute("CREATE INDEX IF NOT EXISTS idx_leads_assigned_to_id ON leads(assigned_to_id)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_leads_status ON leads(status)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_leads_stage ON leads(stage)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_leads_next_followup_date ON leads(next_followup_date)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_leads_created_at ON leads(created_at)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_leads_is_deleted ON leads(is_deleted)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_leads_branch_id ON leads(branch_id)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_leads_conversion_date ON leads(conversion_date)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_leads_lost_reason ON leads(lost_reason)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_leads_parent_discussion_status ON leads(parent_discussion_status)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_leads_visit_status ON leads(visit_status)")

    cur.execute("CREATE INDEX IF NOT EXISTS idx_followups_lead_id ON followups(lead_id)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_followups_created_at ON followups(created_at)")

    cur.execute("CREATE INDEX IF NOT EXISTS idx_activity_logs_module_name ON activity_logs(module_name)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_activity_logs_user_id ON activity_logs(user_id)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_activity_logs_created_at ON activity_logs(created_at)")

    # ---------- Student Notes (per content item) ----------
    cur.execute("""
        CREATE TABLE IF NOT EXISTS student_notes (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            student_id INTEGER NOT NULL,
            content_id INTEGER NOT NULL,
            note_body  TEXT    NOT NULL DEFAULT '',
            updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE (student_id, content_id)
        )
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS idx_student_notes_student ON student_notes(student_id)")

    # ---------- LMS Assignments ----------
    cur.execute("""
        CREATE TABLE IF NOT EXISTS lms_assignments (
            id                INTEGER PRIMARY KEY AUTOINCREMENT,
            master_topic_id   INTEGER NOT NULL,
            title             TEXT    NOT NULL,
            description       TEXT,
            file_path         TEXT,
            original_filename TEXT,
            uploaded_by       INTEGER,
            created_at        TEXT NOT NULL DEFAULT (datetime('now')),
            updated_at        TEXT,
            FOREIGN KEY (master_topic_id) REFERENCES lms_master_topics(id) ON DELETE CASCADE,
            FOREIGN KEY (uploaded_by)     REFERENCES users(id)
        )
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS idx_lms_assignments_topic ON lms_assignments(master_topic_id)")

    cur.execute("""
        CREATE TABLE IF NOT EXISTS lms_assignment_submissions (
            id                INTEGER PRIMARY KEY AUTOINCREMENT,
            assignment_id     INTEGER NOT NULL,
            student_id        INTEGER NOT NULL,
            file_path         TEXT    NOT NULL,
            original_filename TEXT    NOT NULL,
            feedback          TEXT,
            status            TEXT    NOT NULL DEFAULT 'submitted',
            reviewed_by       INTEGER,
            submitted_at      TEXT NOT NULL DEFAULT (datetime('now')),
            reviewed_at       TEXT,
            updated_at        TEXT,
            UNIQUE(assignment_id, student_id),
            FOREIGN KEY (assignment_id) REFERENCES lms_assignments(id) ON DELETE CASCADE,
            FOREIGN KEY (student_id)    REFERENCES students(id),
            FOREIGN KEY (reviewed_by)   REFERENCES users(id)
        )
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS idx_lms_asn_sub_assignment ON lms_assignment_submissions(assignment_id)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_lms_asn_sub_student    ON lms_assignment_submissions(student_id)")

    # ---------- CERTIFICATION MODULE TABLES ----------
    cur.execute("""
        CREATE TABLE IF NOT EXISTS certificate_templates (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            template_name TEXT NOT NULL,
            template_code TEXT NOT NULL DEFAULT 'CERT',
            background_filename TEXT NOT NULL DEFAULT 'default.png',
            version INTEGER NOT NULL DEFAULT 1,
            effective_from TEXT NOT NULL,
            effective_to TEXT,
            is_default INTEGER NOT NULL DEFAULT 0,
            is_active INTEGER NOT NULL DEFAULT 1,
            institution_id INTEGER,
            branch_id INTEGER,
            authorized_signature_name TEXT NOT NULL,
            authorized_signature_designation TEXT NOT NULL,
            authorized_signature_image TEXT,
            seal_image TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT,
            UNIQUE(template_name, version),
            FOREIGN KEY (branch_id) REFERENCES branches(id) ON DELETE SET NULL
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS certificate_template_fields (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            template_id INTEGER NOT NULL,
            field_name TEXT NOT NULL,
            left_position TEXT NOT NULL,
            top_position TEXT,
            width TEXT,
            height TEXT,
            font_family TEXT NOT NULL DEFAULT 'Arial',
            font_size TEXT NOT NULL DEFAULT '14px',
            font_weight TEXT NOT NULL DEFAULT 'normal',
            font_color TEXT NOT NULL DEFAULT '#000000',
            text_align TEXT NOT NULL DEFAULT 'left',
            rotation INTEGER NOT NULL DEFAULT 0,
            is_visible INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL,
            updated_at TEXT,
            FOREIGN KEY (template_id) REFERENCES certificate_templates(id) ON DELETE CASCADE,
            UNIQUE(template_id, field_name)
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS certificate_settings (
            id INTEGER PRIMARY KEY CHECK(id = 1),
            prefix TEXT NOT NULL DEFAULT 'GIT',
            default_template_id INTEGER,
            default_pass_percentage REAL NOT NULL DEFAULT 50.0,
            qr_verification_url_pattern TEXT NOT NULL DEFAULT '{root}verify-certificate/{cert_no}',
            auto_generate_certificates INTEGER NOT NULL DEFAULT 1,
            allow_manual_issue INTEGER NOT NULL DEFAULT 1,
            allow_reissue INTEGER NOT NULL DEFAULT 1,
            show_student_photo INTEGER NOT NULL DEFAULT 1,
            show_grade INTEGER NOT NULL DEFAULT 1,
            enable_certificate_verification INTEGER NOT NULL DEFAULT 1,
            year_format TEXT NOT NULL DEFAULT 'YYYY',
            sequence_length INTEGER NOT NULL DEFAULT 6,
            created_at TEXT NOT NULL,
            updated_at TEXT,
            FOREIGN KEY (default_template_id) REFERENCES certificate_templates(id) ON DELETE SET NULL
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS certificate_sequences (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            template_code TEXT NOT NULL,
            year INTEGER NOT NULL,
            current_sequence INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL,
            UNIQUE(template_code, year)
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS certificates (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            certificate_number TEXT NOT NULL UNIQUE,
            student_id INTEGER NOT NULL,
            course_id INTEGER NOT NULL,
            program_id INTEGER,
            template_id INTEGER NOT NULL,
            snapshot_student_name TEXT NOT NULL,
            snapshot_student_reg TEXT NOT NULL,
            snapshot_course_name TEXT NOT NULL,
            snapshot_course_duration TEXT NOT NULL,
            snapshot_grade TEXT NOT NULL DEFAULT 'Pass',
            snapshot_completion_date TEXT NOT NULL,
            issue_date TEXT NOT NULL,
            score REAL,
            status TEXT NOT NULL DEFAULT 'Active' CHECK(status IN ('Active', 'Revoked', 'Re-issued')),
            notes TEXT,
            created_by INTEGER,
            created_at TEXT NOT NULL,
            updated_at TEXT,
            FOREIGN KEY (student_id) REFERENCES students(id) ON DELETE CASCADE,
            FOREIGN KEY (course_id) REFERENCES courses(id) ON DELETE CASCADE,
            FOREIGN KEY (program_id) REFERENCES lms_programs(id) ON DELETE SET NULL,
            FOREIGN KEY (template_id) REFERENCES certificate_templates(id),
            FOREIGN KEY (created_by) REFERENCES users(id) ON DELETE SET NULL
        )
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS idx_certificates_student ON certificates(student_id)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_certificates_course ON certificates(course_id)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_certificates_number ON certificates(certificate_number)")

    cur.execute("""
        CREATE TABLE IF NOT EXISTS certificate_audit_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            certificate_id INTEGER NOT NULL,
            action TEXT NOT NULL,
            previous_status TEXT,
            new_status TEXT,
            reason TEXT,
            performed_by INTEGER,
            ip_address TEXT,
            user_agent TEXT,
            created_at TEXT NOT NULL,
            FOREIGN KEY (certificate_id) REFERENCES certificates(id) ON DELETE CASCADE,
            FOREIGN KEY (performed_by) REFERENCES users(id) ON DELETE SET NULL
        )
    """)

    # Course migration column
    add_column_if_not_exists(cur, "courses", "certificate_template_id", "INTEGER")
    add_column_if_not_exists(cur, "certificate_templates", "orientation", "TEXT DEFAULT 'Landscape'")

    # Migration: Seed completion_month and completion_year to certificate_template_fields for existing templates
    try:
        templates = cur.execute("SELECT id FROM certificate_templates").fetchall()
        for t in templates:
            tid = t["id"]
            # Check if completion_month exists for this template
            has_month = cur.execute("SELECT 1 FROM certificate_template_fields WHERE template_id = ? AND field_name = 'completion_month'", (tid,)).fetchone()
            if not has_month:
                cur.execute("""
                    INSERT INTO certificate_template_fields (
                        template_id, field_name, left_position, top_position, width, height,
                        font_family, font_size, font_weight, font_color, text_align, is_visible, created_at
                    ) VALUES (?, 'completion_month', '40%', '570px', '120px', NULL, 'Arial', '14px', 'normal', '#475569', 'center', 1, ?)
                """, (tid, now))
            
            # Check if completion_year exists for this template
            has_year = cur.execute("SELECT 1 FROM certificate_template_fields WHERE template_id = ? AND field_name = 'completion_year'", (tid,)).fetchone()
            if not has_year:
                cur.execute("""
                    INSERT INTO certificate_template_fields (
                        template_id, field_name, left_position, top_position, width, height,
                        font_family, font_size, font_weight, font_color, text_align, is_visible, created_at
                    ) VALUES (?, 'completion_year', '60%', '570px', '80px', NULL, 'Arial', '14px', 'normal', '#475569', 'center', 1, ?)
                """, (tid, now))
            
            # Check if branch_name exists for this template
            has_branch = cur.execute("SELECT 1 FROM certificate_template_fields WHERE template_id = ? AND field_name = 'branch_name'", (tid,)).fetchone()
            if not has_branch:
                cur.execute("""
                    INSERT INTO certificate_template_fields (
                        template_id, field_name, left_position, top_position, width, height,
                        font_family, font_size, font_weight, font_color, text_align, is_visible, created_at
                    ) VALUES (?, 'branch_name', '150px', '650px', NULL, NULL, 'Arial', '14px', 'normal', '#1e293b', 'left', 1, ?)
                """, (tid, now))
    except Exception as e:
        print("Error during template fields migration:", e)

    # Seed Default Template if not exists
    cur.execute("SELECT id FROM certificate_templates WHERE template_name = 'Default Template' AND version = 1")
    template_row = cur.fetchone()
    if not template_row:
        cur.execute("""
            INSERT INTO certificate_templates (
                template_name, template_code, background_filename, version, effective_from, is_default, is_active,
                authorized_signature_name, authorized_signature_designation, created_at
            ) VALUES ('Default Template', 'CERT', 'default.png', 1, ?, 1, 1, 'Director', 'Global IT Education', ?)
        """, (now[:10], now))
        template_id = cur.lastrowid
        
        # Seed fields for Default Template
        default_fields = [
            ('student_photo', '780px', '140px', '120px', '150px', 'Arial', '14px', 'normal', '#000000', 'left', 1),
            ('certificate_number', '100px', '60px', None, None, 'Courier New', '14px', 'bold', '#1e293b', 'left', 1),
            ('issue_date', '150px', '620px', None, None, 'Arial', '14px', 'normal', '#1e293b', 'left', 1),
            ('student_name', '50%', '320px', '80%', None, 'Georgia', '32px', 'bold', '#1e3b8b', 'center', 1),
            ('student_reg', '50%', '375px', '80%', None, 'Arial', '14px', 'normal', '#475569', 'center', 1),
            ('course_name', '50%', '450px', '80%', None, 'Arial', '28px', 'bold', '#b45309', 'center', 1),
            ('course_duration', '50%', '500px', '80%', None, 'Arial', '16px', 'normal', '#475569', 'center', 1),
            ('grade', '50%', '535px', '80%', None, 'Arial', '18px', 'bold', '#1e293b', 'center', 1),
            ('completion_date', '50%', '570px', '80%', None, 'Arial', '14px', 'normal', '#475569', 'center', 1),
            ('completion_month', '40%', '570px', '120px', None, 'Arial', '14px', 'normal', '#475569', 'center', 1),
            ('completion_year', '60%', '570px', '80%', None, 'Arial', '14px', 'normal', '#475569', 'center', 1),
            ('branch_name', '150px', '650px', None, None, 'Arial', '14px', 'normal', '#1e293b', 'left', 1),
            ('qr_code', '780px', '550px', '100px', '100px', 'Arial', '14px', 'normal', '#000000', 'left', 1)
        ]
        for field in default_fields:
            cur.execute("""
                INSERT INTO certificate_template_fields (
                    template_id, field_name, left_position, top_position, width, height,
                    font_family, font_size, font_weight, font_color, text_align, is_visible, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (template_id, field[0], field[1], field[2], field[3], field[4], field[5], field[6], field[7], field[8], field[9], field[10], now))
    else:
        template_id = template_row["id"]

    # Seed Default Settings if not exists
    cur.execute("SELECT id FROM certificate_settings WHERE id = 1")
    if not cur.fetchone():
        cur.execute("""
            INSERT OR IGNORE INTO certificate_settings (
                id, prefix, default_template_id, default_pass_percentage, qr_verification_url_pattern,
                auto_generate_certificates, allow_manual_issue, allow_reissue, show_student_photo,
                show_grade, enable_certificate_verification, year_format, sequence_length, created_at
            ) VALUES (1, 'GIT', ?, 50.0, '{root}verify-certificate/{cert_no}', 1, 1, 1, 1, 1, 1, 'YYYY', 6, ?)
        """, (template_id, now))

    cur.execute("SELECT id FROM attendance_calendar_settings WHERE id = 1")
    if not cur.fetchone():
        cur.execute("""
            INSERT OR IGNORE INTO attendance_calendar_settings (id, working_days, created_at)
            VALUES (1, '0,1,2,3,4,5', ?)
        """, (now,))

    # Migration: Add profile_approved_updates_count to students if not exists
    student_cols = _get_table_columns_set(cur, "students")
    if "profile_approved_updates_count" not in student_cols:
        try:
            cur.execute("ALTER TABLE students ADD COLUMN profile_approved_updates_count INTEGER DEFAULT 0")
        except Exception:
            pass

    # Create student_uploaded_documents table
    cur.execute("""
        CREATE TABLE IF NOT EXISTS student_uploaded_documents (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            institute_id INTEGER NOT NULL DEFAULT 1,
            student_id INTEGER NOT NULL,
            category TEXT NOT NULL CHECK(category IN ('qualification', 'identity', 'address')),
            document_type TEXT NOT NULL,
            file_path TEXT NOT NULL,
            uploaded_at TEXT NOT NULL DEFAULT (datetime('now')),
            FOREIGN KEY(institute_id) REFERENCES institutes(id),
            FOREIGN KEY(student_id) REFERENCES students(id)
        )
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS idx_student_uploaded_documents_student
        ON student_uploaded_documents(institute_id, student_id, category)
    """)

    # Create student_profile_update_requests table
    cur.execute("""
        CREATE TABLE IF NOT EXISTS student_profile_update_requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            institute_id INTEGER NOT NULL DEFAULT 1,
            student_id INTEGER NOT NULL,
            requested_data TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'PENDING' CHECK(status IN ('PENDING', 'APPROVED', 'REJECTED')),
            rejection_reason TEXT,
            created_at TEXT NOT NULL DEFAULT (datetime('now')),
            processed_by INTEGER,
            processed_at TEXT,
            FOREIGN KEY(institute_id) REFERENCES institutes(id),
            FOREIGN KEY(student_id) REFERENCES students(id)
        )
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS idx_student_profile_update_requests_student
        ON student_profile_update_requests(student_id, status)
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS lms_batch_topic_progress (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            batch_id INTEGER NOT NULL,
            program_id INTEGER NOT NULL,
            master_topic_id INTEGER,
            topic_id INTEGER,
            taught_by_user_id INTEGER NOT NULL,
            taught_at TEXT NOT NULL DEFAULT (datetime('now')),
            notes TEXT,
            created_at TEXT NOT NULL DEFAULT (datetime('now'))
        )
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS idx_lms_batch_topic_progress_batch_topic
        ON lms_batch_topic_progress(batch_id, program_id, master_topic_id)
    """)

    # New installs require explicit ownership. Old SQLite rows stay unresolved;
    # do not manufacture ownership or branch history during startup.
    for accuracy_table in ('courses','invoices','receipts','bad_debt_writeoffs','expenses'):
        add_column_if_not_exists(cur, accuracy_table, 'institute_id', 'INTEGER')
    add_column_if_not_exists(cur, 'bad_debt_writeoffs', 'reference_no', 'TEXT')

    from services.erp_schema import init_sqlite_schema as init_accuracy_schema
    init_accuracy_schema(conn)

    # ---------- SMART COUNSELLING PHASE 2 ----------
    from modules.smart_counselling.schema import ensure_smart_counselling_schema
    ensure_smart_counselling_schema(conn)

    conn.commit()
    if Config.DB_TYPE == "mysql":
        conn.execute("SELECT RELEASE_LOCK('attn_billing_init_db')")
    conn.close()
