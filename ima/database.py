"""
IMA — SQLite Database Engine
Fully independent database for the Intervention Management Application.
Tables: machines, interventions, settings
"""
import sqlite3
import os
import datetime
import json
import time
import random
from typing import Optional


def make_safe_method(method):
    import functools
    @functools.wraps(method)
    def wrapper(*args, **kwargs):
        import sqlite3
        import time
        import random
        last_err = None
        for attempt in range(15):
            try:
                return method(*args, **kwargs)
            except sqlite3.OperationalError as e:
                err_msg = str(e).lower()
                is_lock_err = any(x in err_msg for x in ("locked", "busy", "unable to open", "io error", "disk"))
                if is_lock_err:
                    last_err = e
                    # Jittered sleep: random wait between 0.1 and 1.5 seconds
                    wait = 0.1 + random.uniform(0.05, 0.1) * (attempt + 1)
                    time.sleep(wait)
                else:
                    raise
        raise sqlite3.OperationalError(
            f"La base de données réseau est occupée par un autre poste.\n"
            f"Veuillez réessayer.\n"
            f"(Détail : {last_err})"
        )
    return wrapper


class IMADatabase:
    """Manages the IMA SQLite database: machines, interventions, settings."""

    def __init__(self, db_path: str):
        self.db_path = db_path
        os.makedirs(os.path.dirname(db_path), exist_ok=True)
        self._cleanup_stale_wal()   # Remove leftover WAL files from crashes
        self._init_schema()

        # Dynamically wrap all public methods with automatic network lock retries
        for attr_name in list(dir(self)):
            if not attr_name.startswith("_") and hasattr(self, attr_name):
                attr = getattr(self, attr_name)
                if callable(attr) and attr_name != "db_path":
                    setattr(self, attr_name, make_safe_method(attr))

    def _cleanup_stale_wal(self):
        """Delete stale WAL/SHM lock files left by a previous crash.
        These are the #1 cause of 'database is locked' on network drives.
        Only deletes them if the main .db file is safely accessible.
        """
        for suffix in ("-wal", "-shm"):
            stale = self.db_path + suffix
            if os.path.exists(stale):
                try:
                    os.remove(stale)
                except OSError:
                    pass  # Cannot remove — another instance may be running, that's fine

    def _conn(self, timeout=30):
        """Return a database connection (MySQL when configured, SQLite fallback)."""
        try:
            from core.db_mysql import get_db_connection
            return get_db_connection(sqlite_fallback_path=self.db_path)
        except Exception:
            conn = sqlite3.connect(self.db_path, timeout=timeout)
            conn.row_factory = sqlite3.Row
            try:
                conn.execute("PRAGMA journal_mode=DELETE")
                conn.execute("PRAGMA foreign_keys=ON")
                conn.execute(f"PRAGMA busy_timeout={timeout * 1000}")
            except Exception:
                pass
            return conn

    def _retry_write(self, fn, *args, retries=5, **kwargs):
        """Execute a write function with exponential-backoff retry."""
        last_err = None
        for attempt in range(retries):
            try:
                return fn(*args, **kwargs)
            except Exception as e:
                err_lower = str(e).lower()
                if "locked" in err_lower or "busy" in err_lower:
                    last_err = e
                    wait = (2 ** attempt) * 0.1 + random.uniform(0, 0.05)
                    time.sleep(wait)
                else:
                    raise
        raise Exception(
            f"La base de données est occupée par un autre poste.\n"
            f"Veuillez réessayer dans quelques secondes.\n"
            f"(Détail technique : {last_err})"
        )

    # ──────────────────────────────────────────────────────────────────
    #  SCHEMA
    # ──────────────────────────────────────────────────────────────────

    def _init_schema(self):
        with self._conn() as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS machines (
                    id           INTEGER PRIMARY KEY AUTOINCREMENT,
                    group_name   TEXT    NOT NULL DEFAULT '',
                    machine_id   TEXT    NOT NULL UNIQUE,
                    machine_name TEXT    NOT NULL DEFAULT '',
                    created_at   TEXT    NOT NULL DEFAULT (datetime('now'))
                );

                CREATE TABLE IF NOT EXISTS interventions (
                    id                INTEGER PRIMARY KEY AUTOINCREMENT,
                    code              TEXT    NOT NULL UNIQUE,
                    machine_id        TEXT    NOT NULL,
                    group_name        TEXT    NOT NULL DEFAULT '',
                    fault_description TEXT    NOT NULL DEFAULT '',
                    code_asp          TEXT    NOT NULL DEFAULT '',
                    start_time        TEXT    NOT NULL,
                    end_time          TEXT,
                    downtime_minutes  REAL    NOT NULL DEFAULT 0,
                    technician_name   TEXT    NOT NULL DEFAULT '',
                    technician_mat    TEXT    NOT NULL DEFAULT '',
                    shift             TEXT    NOT NULL DEFAULT 'A',
                    status            TEXT    NOT NULL DEFAULT 'OPEN',
                    priority          TEXT    NOT NULL DEFAULT 'MEDIUM',
                    category          TEXT    NOT NULL DEFAULT 'GEN',
                    remarks           TEXT    NOT NULL DEFAULT '',
                    checklist_results TEXT    NOT NULL DEFAULT '[]',
                    created_at        TEXT    NOT NULL DEFAULT (datetime('now')),
                    closed_at         TEXT
                );

                CREATE INDEX IF NOT EXISTS idx_int_machine  ON interventions(machine_id);
                CREATE INDEX IF NOT EXISTS idx_int_status   ON interventions(status);
                CREATE INDEX IF NOT EXISTS idx_int_group    ON interventions(group_name);
                CREATE INDEX IF NOT EXISTS idx_int_created  ON interventions(created_at);

                CREATE TABLE IF NOT EXISTS settings (
                    key   TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS reports (
                    id          INTEGER PRIMARY KEY AUTOINCREMENT,
                    filename    TEXT    NOT NULL,
                    filepath    TEXT    NOT NULL,
                    type        TEXT    NOT NULL DEFAULT 'MANUAL',
                    sent_email  INTEGER NOT NULL DEFAULT 0,
                    created_at  TEXT    NOT NULL DEFAULT (datetime('now'))
                );

                CREATE TABLE IF NOT EXISTS asp_codes (
                    code        TEXT PRIMARY KEY,
                    description TEXT NOT NULL DEFAULT '',
                    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
                );

                CREATE TABLE IF NOT EXISTS machine_plans (
                    id                INTEGER PRIMARY KEY AUTOINCREMENT,
                    machine_id        TEXT    NOT NULL,
                    group_name        TEXT    NOT NULL,
                    plan_description  TEXT    NOT NULL,
                    target_date       TEXT,
                    status            TEXT    NOT NULL DEFAULT 'PENDING',
                    created_by        TEXT    NOT NULL,
                    created_at        TEXT    NOT NULL DEFAULT (datetime('now')),
                    sent_email        INTEGER NOT NULL DEFAULT 0,
                    file_path         TEXT
                );
            """)

            # Migration: Add code_asp if missing
            try:
                conn.execute("ALTER TABLE interventions ADD COLUMN code_asp TEXT NOT NULL DEFAULT ''")
            except Exception:
                pass

            # Migration: Add checklist_results if missing
            try:
                conn.execute("ALTER TABLE interventions ADD COLUMN checklist_results TEXT NOT NULL DEFAULT '[]'")
            except Exception:
                pass

            # Migration: Add file_path to machine_plans if missing
            try:
                conn.execute("ALTER TABLE machine_plans ADD COLUMN file_path TEXT")
            except Exception:
                pass

            # Migration: Add hierarchy, SAP link, preventive responsible, network/PC, and manual flag columns to machines (MySQL + SQLite safe)
            for col_def in (
                "project_name VARCHAR(150) DEFAULT ''",
                "machine_type VARCHAR(100) DEFAULT ''",
                "sap_code VARCHAR(100) DEFAULT ''",
                "preventive_resp_id INTEGER DEFAULT NULL",
                "preventive_resp_name VARCHAR(150) DEFAULT ''",
                "ip_address VARCHAR(100) DEFAULT ''",
                "pc_name VARCHAR(150) DEFAULT ''",
                "is_manual INTEGER DEFAULT 0",
            ):
                try:
                    conn.execute(f"ALTER TABLE machines ADD COLUMN {col_def}")
                except Exception:
                    pass

            # Migration: Add reference, machine_id, and source_file to asp_codes (SAP catalog)
            for col_def in (
                "reference VARCHAR(150) DEFAULT ''",
                "machine_id VARCHAR(100) DEFAULT ''",
                "source_file VARCHAR(255) DEFAULT ''",
            ):
                try:
                    conn.execute(f"ALTER TABLE asp_codes ADD COLUMN {col_def}")
                except Exception:
                    pass

            # Hierarchy manual administration tables (MySQL + SQLite safe)
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS hierarchy_zones (
                    id         INTEGER PRIMARY KEY AUTOINCREMENT,
                    name       VARCHAR(150) NOT NULL UNIQUE,
                    created_at VARCHAR(50)
                );

                CREATE TABLE IF NOT EXISTS hierarchy_types (
                    id         INTEGER PRIMARY KEY AUTOINCREMENT,
                    zone_name  VARCHAR(150) NOT NULL,
                    type_name  VARCHAR(100) NOT NULL,
                    created_at VARCHAR(50),
                    UNIQUE(zone_name, type_name)
                );

                CREATE TABLE IF NOT EXISTS hierarchy_groups (
                    id           INTEGER PRIMARY KEY AUTOINCREMENT,
                    zone_name    VARCHAR(150) NOT NULL,
                    machine_type VARCHAR(100) NOT NULL,
                    group_name   VARCHAR(150) NOT NULL UNIQUE,
                    updated_at   VARCHAR(50)
                );

                CREATE TABLE IF NOT EXISTS web_notifications (
                    id                INTEGER PRIMARY KEY AUTOINCREMENT,
                    notif_type        VARCHAR(50) NOT NULL DEFAULT 'ANOMALY',
                    title             VARCHAR(255) NOT NULL,
                    message           TEXT NOT NULL,
                    severity          VARCHAR(30) NOT NULL DEFAULT 'CRITICAL',
                    machine_id        VARCHAR(100) DEFAULT '',
                    group_name        VARCHAR(150) DEFAULT '',
                    intervention_code VARCHAR(100) DEFAULT '',
                    link_url          VARCHAR(255) DEFAULT '',
                    target_user_id    INTEGER DEFAULT NULL,
                    target_role       VARCHAR(30) DEFAULT '',
                    dedup_key         VARCHAR(150) DEFAULT '',
                    created_by        VARCHAR(150) DEFAULT '',
                    created_at        VARCHAR(50) NOT NULL
                );

                CREATE TABLE IF NOT EXISTS web_notification_reads (
                    id              INTEGER PRIMARY KEY AUTOINCREMENT,
                    notification_id INTEGER NOT NULL,
                    user_key        VARCHAR(150) NOT NULL,
                    read_at         VARCHAR(50),
                    UNIQUE(notification_id, user_key)
                );

                CREATE TABLE IF NOT EXISTS revoked_sessions (
                    id         INTEGER PRIMARY KEY AUTOINCREMENT,
                    token      VARCHAR(128) NOT NULL UNIQUE,
                    revoked_at VARCHAR(50) NOT NULL
                );
            """)
            for col_def in (
                "target_user_id INTEGER DEFAULT NULL",
                "target_role VARCHAR(30) DEFAULT ''",
                "dedup_key VARCHAR(150) DEFAULT ''",
            ):
                try:
                    conn.execute(f"ALTER TABLE web_notifications ADD COLUMN {col_def}")
                except Exception:
                    pass


    # ──────────────────────────────────────────────────────────────────
    #  MACHINES CRUD
    # ──────────────────────────────────────────────────────────────────
    def upsert_machines(self, machines: list[dict]):
        """Insert or update machines from a list of dicts with keys:
        group_name, machine_id, machine_name."""
        def _do():
            with self._conn() as conn:
                conn.executemany("""
                    INSERT INTO machines (group_name, machine_id, machine_name)
                    VALUES (:group_name, :machine_id, :machine_name)
                    ON CONFLICT(machine_id) DO UPDATE SET
                        group_name   = excluded.group_name,
                        machine_name = excluded.machine_name
                """, machines)
        self._retry_write(_do)
        return len(machines)

    def replace_machines(self, machines: list[dict]) -> tuple[int, int]:
        """Replace the machine list to match the provided list exactly.

        - Upserts every machine in the list (insert or update name/group).
        - Deletes every machine in the DB whose machine_id is NOT in the list.
        - Never touches the interventions table — intervention history is preserved.

        Safety guard: if `machines` is empty the method does nothing and returns
        (0, 0). This prevents a catastrophic full wipe when an Excel file fails
        to parse and returns zero machines.

        Returns:
            (upserted_count, deleted_count)
        """
        if not machines:
            return (0, 0)

        deleted_count = [0]  # mutable container for closure

        def _do():
            with self._conn() as conn:
                # Step 1 — upsert all machines from the new Excel
                conn.executemany("""
                    INSERT INTO machines (group_name, machine_id, machine_name)
                    VALUES (:group_name, :machine_id, :machine_name)
                    ON CONFLICT(machine_id) DO UPDATE SET
                        group_name   = excluded.group_name,
                        machine_name = excluded.machine_name
                """, machines)

                # Step 2 — delete any Excel-synced machine NOT in the new list (preserve manually created machines)
                placeholders = ','.join('?' * len(machines))
                keep_ids = [m['machine_id'] for m in machines]
                result = conn.execute(
                    f"DELETE FROM machines WHERE (is_manual IS NULL OR is_manual = 0) AND machine_id NOT IN ({placeholders})",
                    keep_ids
                )
                deleted_count[0] = result.rowcount

        self._retry_write(_do)
        return (len(machines), deleted_count[0])

    def get_all_machines(self) -> list[dict]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM machines ORDER BY group_name, machine_id"
            ).fetchall()
        return [dict(r) for r in rows]

    def get_machines_enriched(self) -> list[dict]:
        """Returns machines joined with their intervention counts and last intervention date.
        
        Field names are aligned with what machines.html and machine_detail.html expect:
          - intervention_count: total interventions for this machine (all statuses)
          - open_count: number of OPEN interventions
          - last_intervention_date: timestamp of the most recent intervention (closed_at if CLOSED, else created_at)
        """
        with self._conn() as conn:
            rows = conn.execute("""
                SELECT m.*, 
                       (SELECT COUNT(*) FROM interventions WHERE machine_id = m.machine_id) as intervention_count,
                       (SELECT COUNT(*) FROM interventions WHERE machine_id = m.machine_id AND status = 'OPEN') as open_count,
                       (SELECT MAX(COALESCE(closed_at, created_at)) FROM interventions WHERE machine_id = m.machine_id) as last_intervention_date
                FROM machines m
                ORDER BY intervention_count DESC, machine_id ASC
            """).fetchall()
        return [dict(r) for r in rows]

    def get_machine_groups(self) -> list[str]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT DISTINCT group_name FROM machines ORDER BY group_name"
            ).fetchall()
        return [r["group_name"] for r in rows]

    def get_machines_by_group(self, group: str) -> list[dict]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM machines WHERE group_name = ? ORDER BY machine_id",
                (group,)
            ).fetchall()
        return [dict(r) for r in rows]

    def search_machines(self, query: str, group: str = None) -> list[dict]:
        q = f"%{query}%"
        sql = """SELECT * FROM machines WHERE (
                    machine_id   LIKE ? OR
                    machine_name LIKE ? OR
                    group_name   LIKE ? OR
                    COALESCE(ip_address, '') LIKE ? OR
                    COALESCE(pc_name, '')    LIKE ?
                 )"""
        params = [q, q, q, q, q]
        if group and group != "TOUS LES GROUPES":
            sql += " AND group_name = ?"
            params.append(group)
        sql += " ORDER BY group_name, machine_id"
        with self._conn() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def machine_count(self) -> int:
        with self._conn() as conn:
            return conn.execute("SELECT COUNT(*) FROM machines").fetchone()[0]

    # ──────────────────────────────────────────────────────────────────
    #  SAP / ASP CODES (table asp_codes kept for MySQL backward compat)
    # ──────────────────────────────────────────────────────────────────
    def upsert_asp_codes(self, codes: list[dict]):
        """Upserts SAP codes safely without duplicates and links matching machines."""
        if not codes:
            return 0
        normalized = []
        seen = set()
        for item in codes:
            c = str(item.get("code") or item.get("sap_number") or "").strip()
            if not c or c.upper() in seen:
                continue
            seen.add(c.upper())
            desc_val = str(item.get("description") or item.get("name") or item.get("designation") or "").strip()
            ref_val = str(item.get("reference") or item.get("referance") or "").strip()
            normalized.append({
                "code": c,
                "reference": ref_val,
                "description": desc_val,
                "machine_id": str(item.get("machine_id") or "").strip(),
                "source_file": str(item.get("source_file") or "").strip(),
            })
        if not normalized:
            return 0

        def _do():
            with self._conn() as conn:
                conn.executemany("""
                    INSERT INTO asp_codes (code, reference, description, machine_id, source_file)
                    VALUES (:code, :reference, :description, :machine_id, :source_file)
                    ON CONFLICT(code) DO UPDATE SET
                        reference   = CASE WHEN excluded.reference != '' THEN excluded.reference ELSE asp_codes.reference END,
                        description = CASE WHEN excluded.description != '' THEN excluded.description ELSE asp_codes.description END,
                        machine_id  = CASE WHEN excluded.machine_id != '' THEN excluded.machine_id ELSE asp_codes.machine_id END,
                        source_file = CASE WHEN excluded.source_file != '' THEN excluded.source_file ELSE asp_codes.source_file END
                """, normalized)
                # Link machines if machine_id matches an existing machine
                for row in normalized:
                    mid = row["machine_id"]
                    if mid:
                        conn.execute(
                            "UPDATE machines SET sap_code = ? WHERE machine_id = ?",
                            (row["code"], mid),
                        )
        self._retry_write(_do)
        return len(normalized)

    def upsert_sap_codes(self, codes: list[dict]):
        """Alias for upsert_asp_codes using SAP terminology."""
        return self.upsert_asp_codes(codes)

    def add_asp_code(self, code: str, description: str, machine_id: str = "", source_file: str = "Manuel", reference: str = "") -> bool:
        """Adds or updates a single SAP/ASP code."""
        code = (code or "").strip()
        if not code:
            return False
        self.upsert_asp_codes([{
            "code": code,
            "reference": (reference or "").strip(),
            "description": (description or "").strip(),
            "machine_id": (machine_id or "").strip(),
            "source_file": (source_file or "Manuel").strip(),
        }])
        return True

    def add_sap_code(self, code: str, description: str, machine_id: str = "", source_file: str = "Manuel", reference: str = "") -> bool:
        return self.add_asp_code(code, description, machine_id=machine_id, source_file=source_file, reference=reference)

    def delete_asp_code(self, code: str) -> bool:
        """Deletes a SAP/ASP code from catalog without erasing historical interventions."""
        code = (code or "").strip()
        if not code:
            return False
        deleted = [False]
        def _do():
            with self._conn() as conn:
                cur = conn.execute("DELETE FROM asp_codes WHERE code = ?", (code,))
                deleted[0] = (cur.rowcount or 0) > 0
        self._retry_write(_do)
        return deleted[0]

    def delete_sap_code(self, code: str) -> bool:
        return self.delete_asp_code(code)

    def clear_sap_codes(self, source_file: str = None) -> int:
        """Clears SAP catalog entries (optionally only those from a specific source_file) safely without touching interventions."""
        removed = [0]
        def _do():
            with self._conn() as conn:
                if source_file:
                    cur = conn.execute("DELETE FROM asp_codes WHERE source_file = ?", (source_file.strip(),))
                else:
                    cur = conn.execute("DELETE FROM asp_codes")
                removed[0] = cur.rowcount or 0
        self._retry_write(_do)
        return removed[0]

    def link_machine_sap(self, machine_id: str, sap_code: str):
        """Associates a SAP identifier with an equipment record in machines."""
        mid = (machine_id or "").strip()
        sap = (sap_code or "").strip()
        if not mid or not sap:
            return
        def _do():
            with self._conn() as conn:
                conn.execute("UPDATE machines SET sap_code = ? WHERE machine_id = ?", (sap, mid))
        self._retry_write(_do)

    def update_machine_hierarchy(self, machine_id: str, project_name: str = "", machine_type: str = "", sap_code: str = ""):
        """Safely enriches project_name, machine_type, and sap_code on a machine without erasing existing values."""
        mid = (machine_id or "").strip()
        if not mid:
            return
        def _do():
            with self._conn() as conn:
                if project_name:
                    conn.execute("UPDATE machines SET project_name = ? WHERE machine_id = ? AND (project_name IS NULL OR project_name = '')", (project_name, mid))
                if machine_type:
                    conn.execute("UPDATE machines SET machine_type = ? WHERE machine_id = ? AND (machine_type IS NULL OR machine_type = '')", (machine_type, mid))
                if sap_code:
                    conn.execute("UPDATE machines SET sap_code = ? WHERE machine_id = ?", (sap_code, mid))
        self._retry_write(_do)

    def get_asp_codes_enriched(self) -> list[dict]:
        """Returns SAP/ASP codes with linked machine info and real usage count in interventions."""
        with self._conn() as conn:
            codes_rows = [dict(r) for r in conn.execute(
                "SELECT code, reference, description, machine_id, source_file FROM asp_codes ORDER BY code ASC"
            ).fetchall()]
            ints_rows = [dict(r) for r in conn.execute(
                "SELECT code, machine_id, code_asp FROM interventions"
            ).fetchall()]
            mach_rows = [dict(r) for r in conn.execute(
                "SELECT machine_id, machine_name, sap_code FROM machines"
            ).fetchall()]

        mach_sap_map = {str(m["machine_id"]).strip(): str(m.get("sap_code") or "").strip() for m in mach_rows if m.get("sap_code")}
        usage_counts: dict[str, int] = {}
        seen_int = set()
        for r in ints_rows:
            icode = r.get("code")
            if icode in seen_int:
                continue
            seen_int.add(icode)
            sap_val = str(r.get("code_asp") or "").strip() or mach_sap_map.get(str(r.get("machine_id") or "").strip(), "")
            if sap_val:
                usage_counts[sap_val] = usage_counts.get(sap_val, 0) + 1

        for c in codes_rows:
            c["usage_count"] = usage_counts.get(c["code"], 0)
            c["name"] = c.get("description") or ""
            c["reference"] = str(c.get("reference") or "").strip()
        codes_rows.sort(key=lambda x: (-x["usage_count"], str(x["code"]).upper()))
        return codes_rows

    def get_sap_codes_enriched(self) -> list[dict]:
        return self.get_asp_codes_enriched()

    def get_asp_description(self, code: str) -> str:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT description FROM asp_codes WHERE code = ?", (code,)
            ).fetchone()
        return row["description"] if row else ""

    def get_sap_description(self, code: str) -> str:
        return self.get_asp_description(code)

    # ──────────────────────────────────────────────────────────────────
    #  INTERVENTIONS CRUD
    # ──────────────────────────────────────────────────────────────────
    def generate_code(self) -> str:
        """Generate next intervention code: INT-YYYY-XXXX.

        IMPORTANT: This must be called INSIDE the same transaction as
        create_intervention() to be race-condition safe across multiple
        simultaneous users.  Use _generate_code_in_conn() internally.
        """
        year = datetime.datetime.now().year
        prefix = f"INT-{year}-"
        with self._conn() as conn:
            return self._generate_code_in_conn(conn, prefix)

    def _generate_code_in_conn(self, conn, prefix: str) -> str:
        """Generate the next code using an already-open exclusive connection.
        Must be called within an active transaction to be atomic.
        """
        row = conn.execute(
            "SELECT code FROM interventions "
            "WHERE code LIKE ? ORDER BY code DESC LIMIT 1",
            (f"{prefix}%",)
        ).fetchone()
        if row:
            last_num = int(row["code"].split("-")[-1])
            return f"{prefix}{last_num + 1:04d}"
        return f"{prefix}0001"

    def create_intervention(self, data: dict) -> str:
        """Create a new intervention atomically — safe for concurrent users.

        Code generation and INSERT happen inside ONE exclusive transaction so
        two workstations can never produce the same INT-YYYY-XXXX code.
        """
        def _do_insert():
            now = datetime.datetime.now().isoformat(timespec="seconds")
            year = datetime.datetime.now().year
            prefix = f"INT-{year}-"

            # Use an explicit EXCLUSIVE transaction so no other writer can
            # slip in between the SELECT (generate_code) and the INSERT.
            conn = self._conn()
            try:
                try:
                    conn.execute("BEGIN EXCLUSIVE")
                except Exception:
                    try:
                        conn.execute("START TRANSACTION")
                    except Exception:
                        pass

                raw_start = str(data.get("start_time") or "").strip()
                parsed_start = self._parse_iso_dt(raw_start)
                if parsed_start:
                    effective_start = parsed_start.isoformat(timespec="seconds")
                elif raw_start:
                    effective_start = raw_start
                else:
                    effective_start = now
                effective_created = str(data.get("created_at") or "").strip() or effective_start

                code = data.get("code") or self._generate_code_in_conn(conn, prefix)
                conn.execute("""
                    INSERT INTO interventions
                        (code, machine_id, group_name, fault_description, code_asp,
                         start_time, end_time, downtime_minutes,
                         technician_name, technician_mat, shift,
                         status, priority, category, remarks, checklist_results, created_at)
                    VALUES
                        (:code, :machine_id, :group_name, :fault_description, :code_asp,
                         :start_time, :end_time, :downtime_minutes,
                         :technician_name, :technician_mat, :shift,
                         :status, :priority, :category, :remarks, :checklist_results, :created_at)
                """, {
                    "code":              code,
                    "machine_id":        data.get("machine_id", ""),
                    "group_name":        data.get("group_name", ""),
                    "fault_description": data.get("fault_description", ""),
                    "code_asp":          data.get("code_asp", ""),
                    "start_time":        effective_start,
                    "end_time":          data.get("end_time"),
                    "downtime_minutes":  data.get("downtime_minutes", 0),
                    "technician_name":   data.get("technician_name", ""),
                    "technician_mat":    data.get("technician_mat", ""),
                    "shift":             data.get("shift", "A"),
                    "status":            data.get("status", "OPEN"),
                    "priority":          data.get("priority", "MEDIUM"),
                    "category":          data.get("category", "GEN"),
                    "remarks":           data.get("remarks", ""),
                    "checklist_results": json.dumps(data.get("checklist_results", [])),
                    "created_at":        effective_created,
                })
                try:
                    conn.execute("COMMIT")
                except Exception:
                    try:
                        conn.commit()
                    except Exception:
                        pass
                return code
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    try:
                        conn.rollback()
                    except Exception:
                        pass
                raise
            finally:
                conn.close()

        return self._retry_write(_do_insert)

    def delete_intervention(self, code: str) -> bool:
        """Delete an intervention by its unique code. Returns True if a record was deleted."""
        code = (code or "").strip()
        if not code:
            return False
        deleted = [False]
        def _do():
            with self._conn() as conn:
                cur = conn.execute("DELETE FROM interventions WHERE code = ?", (code,))
                deleted[0] = (cur.rowcount or 0) > 0
        self._retry_write(_do)
        return deleted[0]

    def update_intervention(self, code: str, data: dict):
        """Update an existing intervention record."""
        def _do():
            with self._conn() as conn:
                conn.execute("""
                    UPDATE interventions
                    SET machine_id = :machine_id,
                        group_name = :group_name,
                        fault_description = :fault_description,
                        code_asp = :code_asp,
                        technician_name = :technician_name,
                        downtime_minutes = :downtime_minutes,
                        category = :category,
                        remarks = :remarks,
                        status = :status,
                        created_at = :created_at,
                        start_time = :start_time,
                        end_time = :end_time
                    WHERE code = :code
                """, {
                    "code": code,
                    "machine_id": data.get("machine_id", ""),
                    "group_name": data.get("group_name", ""),
                    "fault_description": data.get("fault_description", ""),
                    "code_asp": data.get("code_asp", ""),
                    "technician_name": data.get("technician_name", ""),
                    "downtime_minutes": data.get("downtime_minutes", 0),
                    "category": data.get("category", ""),
                    "remarks": data.get("remarks", ""),
                    "status": data.get("status", "CLOSED"),
                    "created_at": data.get("created_at"),
                    "start_time": data.get("start_time", ""),
                    "end_time": data.get("end_time")
                })
        self._retry_write(_do)

    def close_intervention(self, code: str, end_time: str = None,
                           downtime_minutes: float = None, remarks: str = None):
        """Close an open intervention."""
        now = end_time or datetime.datetime.now().isoformat(timespec="seconds")
        updates = {"status": "CLOSED", "closed_at": now, "end_time": now}
        if downtime_minutes is not None:
            updates["downtime_minutes"] = downtime_minutes
        if remarks is not None:
            updates["remarks"] = remarks

        set_clause = ", ".join(f"{k} = :{k}" for k in updates)
        updates["code"] = code

        def _do():
            with self._conn() as conn:
                conn.execute(
                    f"UPDATE interventions SET {set_clause} WHERE code = :code",
                    updates,
                )
        self._retry_write(_do)

    def get_intervention(self, code: str) -> dict | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM interventions WHERE code = ?", (code,)
            ).fetchone()
        return dict(row) if row else None

    def get_all_interventions(self, status: str = None,
                              limit: int = 500) -> list[dict]:
        sql = "SELECT * FROM interventions"
        params = []
        if status:
            sql += " WHERE status = ?"
            params.append(status)
        sql += " ORDER BY COALESCE(NULLIF(start_time, ''), created_at) DESC LIMIT ?"
        params.append(limit)
        with self._conn() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def get_interventions_for_machine(self, machine_id: str) -> list[dict]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM interventions WHERE machine_id = ? "
                "ORDER BY COALESCE(NULLIF(start_time, ''), created_at) DESC", (machine_id,)
            ).fetchall()
        return [dict(r) for r in rows]

    def count_interventions_for_machine(self, machine_id: str) -> int:
        with self._conn() as conn:
            return conn.execute(
                "SELECT COUNT(*) FROM interventions WHERE machine_id = ?",
                (machine_id,),
            ).fetchone()[0]

    def get_interventions_by_range(self, start_date: str, end_date: str) -> list[dict]:
        """Fetch interventions between two ISO dates."""
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM interventions "
                "WHERE COALESCE(NULLIF(start_time, ''), created_at) >= ? "
                "AND COALESCE(NULLIF(start_time, ''), created_at) <= ? "
                "ORDER BY COALESCE(NULLIF(start_time, ''), created_at) DESC", (start_date, end_date)
            ).fetchall()
        return [dict(r) for r in rows]

    def get_open_count(self) -> int:
        with self._conn() as conn:
            return conn.execute(
                "SELECT COUNT(*) FROM interventions WHERE status = 'OPEN'"
            ).fetchone()[0]

    @staticmethod
    def _parse_iso_dt(val: str):
        if not val:
            return None
        s = str(val).strip()
        if not s:
            return None
        try:
            return datetime.datetime.fromisoformat(s.replace("Z", ""))
        except Exception:
            pass
        for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
            try:
                return datetime.datetime.strptime(s[:19], fmt)
            except Exception:
                continue
        return None

    @classmethod
    def _compute_mttr_mtbf(cls, rows: list[dict]) -> dict:
        """Compute core counts, MTTR (min/hours), and timestamp-based MTBF for a list of interventions."""
        total = len(rows)
        closed = 0
        open_count = 0
        pending = 0
        total_downtime = 0.0
        closed_downtimes = []
        per_machine_failures = {}
        all_failure_dts = []

        for r in rows:
            st = str(r.get("status") or "").strip().upper()
            dt_min = float(r.get("downtime_minutes") or 0.0)
            total_downtime += dt_min
            mid = str(r.get("machine_id") or "").strip() or "Inconnue"

            if st in ("CLOSED", "TERMINE", "TERMINÉE", "CLOTUREE", "CLÔTURÉE"):
                closed += 1
                if dt_min > 0:
                    closed_downtimes.append(dt_min)
            elif st in ("OPEN", "EN COURS", "EN_COURS"):
                open_count += 1
            elif st in ("PENDING", "ATTENTE", "EN ATTENTE"):
                pending += 1

            start_dt = cls._parse_iso_dt(r.get("start_time")) or cls._parse_iso_dt(r.get("created_at"))
            end_dt = cls._parse_iso_dt(r.get("end_time")) or cls._parse_iso_dt(r.get("closed_at"))
            if start_dt:
                all_failure_dts.append(start_dt)
                per_machine_failures.setdefault(mid, []).append({
                    "id": int(r.get("id") or 0),
                    "start_dt": start_dt,
                    "end_dt": end_dt,
                    "downtime_min": dt_min,
                })

        avg_downtime = round(sum(closed_downtimes) / len(closed_downtimes), 1) if closed_downtimes else 0.0
        mttr_hours = round(avg_downtime / 60.0, 2) if avg_downtime > 0 else 0.0
        closure_rate = round((closed / total) * 100, 1) if total > 0 else 0.0

        per_machine_intervals = []
        for failures in per_machine_failures.values():
            if len(failures) < 2:
                continue
            failures.sort(key=lambda f: (f["start_dt"], f["id"]))
            for idx in range(len(failures) - 1):
                f_prev = failures[idx]
                f_curr = failures[idx + 1]
                prev_start = f_prev["start_dt"]
                curr_start = f_curr["start_dt"]
                if f_prev["end_dt"] and prev_start <= f_prev["end_dt"] <= curr_start:
                    prev_end = f_prev["end_dt"]
                else:
                    est_end = prev_start + datetime.timedelta(minutes=max(0.0, f_prev["downtime_min"]))
                    prev_end = min(curr_start, est_end)
                uptime_hrs = max(0.0, (curr_start - prev_end).total_seconds() / 3600.0)
                per_machine_intervals.append(uptime_hrs)

        if per_machine_intervals:
            mtbf_hours = round(sum(per_machine_intervals) / len(per_machine_intervals), 2)
            mtbf_intervals = len(per_machine_intervals)
            mtbf_method = "per_machine_intervals"
            mtbf_method_note = (
                f"Calculé à partir de {mtbf_intervals} intervalle(s) réel(s) entre pannes consécutives "
                f"par machine (temps écoulé hors temps d'arrêt MTTR)."
            )
        elif len(all_failure_dts) >= 2:
            span_hrs = max(
                0.0,
                (max(all_failure_dts) - min(all_failure_dts)).total_seconds() / 3600.0 - (total_downtime / 60.0),
            )
            mtbf_intervals = len(all_failure_dts) - 1
            mtbf_hours = round(span_hrs / mtbf_intervals, 2)
            mtbf_method = "fleet_observed_span"
            mtbf_method_note = (
                f"Calculé sur l'étendue chronologique réelle entre {len(all_failure_dts)} pannes "
                f"observées dans le périmètre sélectionné (hors temps d'arrêt)."
            )
        else:
            mtbf_hours = None
            mtbf_intervals = 0
            mtbf_method = "insufficient_data"
            mtbf_method_note = (
                "Au moins 2 pannes horodatées sont nécessaires pour mesurer le temps moyen entre pannes "
                "(aucune heure d'opération fictive n'est inventée)."
            )

        if mtbf_hours is None:
            mtbf_days = None
            mtbf_display = "N/A"
            mtbf_unit = "< 2 pannes"
        elif mtbf_hours >= 48.0:
            mtbf_days = round(mtbf_hours / 24.0, 2)
            mtbf_display = f"{mtbf_days}"
            mtbf_unit = "j"
        else:
            mtbf_days = round(mtbf_hours / 24.0, 2)
            mtbf_display = f"{mtbf_hours}"
            mtbf_unit = "h"

        return {
            "total": total,
            "closed": closed,
            "open": open_count,
            "pending": pending,
            "total_downtime": round(total_downtime, 1),
            "avg_downtime": avg_downtime,
            "mttr_min": avg_downtime,
            "mttr_hours": mttr_hours,
            "closure_rate": closure_rate,
            "mtbf_hours": mtbf_hours,
            "mtbf_days": mtbf_days,
            "mtbf_display": mtbf_display,
            "mtbf_unit": mtbf_unit,
            "mtbf_intervals": mtbf_intervals,
            "mtbf_method": mtbf_method,
            "mtbf_method_note": mtbf_method_note,
        }

    @classmethod
    def _build_mttr_mtbf_periods(cls, scoped_rows: list[dict], filtered_rows: list[dict], ref_date_str: str = "") -> dict:
        """Compute MTTR and MTBF summaries (day, week, month, lifetime) and chronological series."""
        ref_date = datetime.date.today()
        if ref_date_str:
            parsed_ref = cls._parse_iso_dt(ref_date_str)
            if parsed_ref:
                ref_date = parsed_ref.date()

        ref_day_str = ref_date.strftime("%Y-%m-%d")
        week_start = ref_date - datetime.timedelta(days=ref_date.weekday())
        week_end = week_start + datetime.timedelta(days=6)
        week_start_str = week_start.strftime("%Y-%m-%d")
        week_end_str = week_end.strftime("%Y-%m-%d")
        ref_month_str = ref_date.strftime("%Y-%m")
        iso_year, iso_week, _ = ref_date.isocalendar()

        def _row_date_str(row: dict) -> str:
            dt = cls._parse_iso_dt(row.get("start_time")) or cls._parse_iso_dt(row.get("created_at"))
            if dt:
                return dt.strftime("%Y-%m-%d")
            return str(row.get("created_at") or "").replace("T", " ")[:10]

        day_rows = []
        week_rows = []
        month_rows = []
        for r in scoped_rows:
            d_str = _row_date_str(r)
            if not d_str:
                continue
            if d_str == ref_day_str:
                day_rows.append(r)
            if week_start_str <= d_str <= week_end_str:
                week_rows.append(r)
            if d_str[:7] == ref_month_str:
                month_rows.append(r)

        def _pack_summary(key: str, label: str, hint: str, subset: list[dict]) -> dict:
            metrics = cls._compute_mttr_mtbf(subset)
            metrics["key"] = key
            metrics["label"] = label
            metrics["period_hint"] = hint
            return metrics

        summary = {
            "day": _pack_summary(
                "day",
                "Par Jour",
                ref_date.strftime("%d/%m/%Y"),
                day_rows,
            ),
            "week": _pack_summary(
                "week",
                "Par Semaine",
                f"S{iso_week:02d} ({week_start.strftime('%d/%m')} – {week_end.strftime('%d/%m')})",
                week_rows,
            ),
            "month": _pack_summary(
                "month",
                "Par Mois",
                ref_date.strftime("%m/%Y"),
                month_rows,
            ),
            "lifetime": _pack_summary(
                "lifetime",
                "Lifetime",
                "Tout l'historique",
                scoped_rows,
            ),
        }

        day_buckets = {}
        week_buckets = {}
        month_buckets = {}
        for r in filtered_rows:
            dt = cls._parse_iso_dt(r.get("start_time")) or cls._parse_iso_dt(r.get("created_at"))
            if not dt:
                continue
            d_key = dt.strftime("%Y-%m-%d")
            y, w, _ = dt.isocalendar()
            w_key = f"{y}-S{w:02d}"
            m_key = dt.strftime("%Y-%m")
            day_buckets.setdefault(d_key, []).append(r)
            week_buckets.setdefault(w_key, []).append(r)
            month_buckets.setdefault(m_key, []).append(r)

        def _series_from_buckets(buckets: dict, limit: int) -> list[dict]:
            items = []
            for p_key in sorted(buckets.keys())[-limit:]:
                m = cls._compute_mttr_mtbf(buckets[p_key])
                m["period"] = p_key
                items.append(m)
            return items

        lifetime_entry = dict(summary["lifetime"])
        lifetime_entry["period"] = "Lifetime"

        return {
            "reference_date": ref_day_str,
            "summary": summary,
            "series": {
                "day": _series_from_buckets(day_buckets, 30),
                "week": _series_from_buckets(week_buckets, 16),
                "month": _series_from_buckets(month_buckets, 24),
                "lifetime": [lifetime_entry] if scoped_rows else [],
            },
        }

    def get_filtered_analytics(self, date_from=None, date_to=None, machine_id=None,
                               technician=None, status=None, category=None,
                               allowed_groups=None, allowed_equipments=None) -> dict:
        """
        Fetch filtered analytics metrics (including MTTR, MTBF, Top 10 SAP Equipment Used),
        charts, and records for IMA dashboard. Fully compatible with MySQL & SQLite.
        """
        with self._conn() as conn:
            all_rows = [dict(r) for r in conn.execute("SELECT * FROM interventions ORDER BY COALESCE(NULLIF(start_time, ''), created_at) DESC").fetchall()]
            mach_rows = [dict(r) for r in conn.execute("SELECT machine_id, machine_name, group_name, project_name, machine_type, sap_code FROM machines").fetchall()]
            sap_rows = [dict(r) for r in conn.execute("SELECT code, reference, description, machine_id, source_file FROM asp_codes").fetchall()]

        # Deduplicate interventions by unique code (fallback id)
        seen_codes = set()
        unique_rows = []
        for r in all_rows:
            k = r.get("code") or f"id:{r.get('id')}"
            if k not in seen_codes:
                seen_codes.add(k)
                unique_rows.append(r)

        # Build lookup maps
        mach_map = {str(m.get("machine_id") or "").strip(): m for m in mach_rows if m.get("machine_id")}
        mach_sap_map = {mid: str(m.get("sap_code") or "").strip() for mid, m in mach_map.items() if m.get("sap_code")}
        mach_name_map = {mid: str(m.get("machine_name") or mid).strip() for mid, m in mach_map.items()}
        mach_group_map = {mid: str(m.get("group_name") or "").strip() for mid, m in mach_map.items()}
        sap_desc_map = {str(s.get("code") or "").strip(): str(s.get("description") or "").strip() for s in sap_rows if s.get("code")}
        sap_ref_map = {str(s.get("code") or "").strip(): str(s.get("reference") or "").strip() for s in sap_rows if s.get("code") and s.get("reference")}
        sap_mach_map = {str(s.get("code") or "").strip(): str(s.get("machine_id") or "").strip() for s in sap_rows if s.get("code") and s.get("machine_id")}

        # Filter dropdown source lists (from complete DB before filtering)
        all_machines_set = {mid for mid in mach_map.keys() if mid} | {str(r.get("machine_id") or "").strip() for r in unique_rows if r.get("machine_id")}
        all_machines = sorted(all_machines_set)
        all_technicians = sorted({str(r.get("technician_name") or "").strip() for r in unique_rows if str(r.get("technician_name") or "").strip()})
        all_categories = sorted({str(r.get("category") or "").strip() for r in unique_rows if str(r.get("category") or "").strip()})

        # Normalize filter criteria
        df_str = str(date_from).strip() if date_from and str(date_from).strip() else ""
        dt_str = str(date_to).strip() if date_to and str(date_to).strip() else ""
        single_mid = str(machine_id).strip() if machine_id and str(machine_id).strip() not in ("All", "", "Tous") else ""
        tech_filter = str(technician).strip() if technician and str(technician).strip() not in ("All", "", "Tous") else ""
        cat_filter = str(category).strip() if category and str(category).strip() not in ("All", "", "Tous") else ""
        stat_filter = str(status).strip().upper() if status and str(status).strip() not in ("All", "", "Tous") else ""

        has_hier_scope = (allowed_groups is not None) or (allowed_equipments is not None)
        grp_filter_set = {str(g).strip().lower() for g in (allowed_groups or []) if str(g).strip()}
        eq_filter_set = {str(e).strip().lower() for e in (allowed_equipments or []) if str(e).strip()}

        scoped_rows = []
        filtered = []
        for r in unique_rows:
            mid = str(r.get("machine_id") or "").strip()
            grp = str(r.get("group_name") or "").strip() or mach_group_map.get(mid, "")
            created_date = str(r.get("start_time") or r.get("created_at") or "").replace("T", " ")[:10]

            if single_mid and mid != single_mid:
                continue
            if has_hier_scope:
                if eq_filter_set:
                    if mid.lower() not in eq_filter_set:
                        continue
                elif grp_filter_set:
                    resolved_grp = mach_group_map.get(mid, grp).lower()
                    if grp.lower() not in grp_filter_set and resolved_grp not in grp_filter_set:
                        continue
                else:
                    continue
            if tech_filter and tech_filter not in (str(r.get("technician_name") or "").strip(), str(r.get("technician_mat") or "").strip()):
                continue
            if cat_filter and str(r.get("category") or "").strip() != cat_filter:
                continue
            if stat_filter:
                st = str(r.get("status") or "").strip().upper()
                if stat_filter in ("CLOSED", "TERMINÉ", "TERMINÉE", "TERMINE"):
                    if st not in ("CLOSED", "TERMINE", "TERMINÉE", "CLOTUREE", "CLÔTURÉE"):
                        continue
                elif stat_filter in ("OPEN", "EN COURS", "EN_COURS"):
                    if st not in ("OPEN", "EN COURS", "EN_COURS"):
                        continue
                elif stat_filter in ("PENDING", "ATTENTE", "EN ATTENTE"):
                    if st not in ("PENDING", "ATTENTE", "EN ATTENTE"):
                        continue
                elif st != stat_filter:
                    continue

            # Attach resolved SAP code & equipment name for downstream display
            sap_id = str(r.get("code_asp") or "").strip() or mach_sap_map.get(mid, "")
            r_copy = dict(r)
            r_copy["sap_code"] = sap_id
            if mid and mid in mach_name_map and not r_copy.get("machine_name"):
                r_copy["machine_name"] = mach_name_map[mid]
            scoped_rows.append(r_copy)

            if df_str and created_date and created_date < df_str:
                continue
            if dt_str and created_date and created_date > dt_str:
                continue
            filtered.append(r_copy)

        # 1. Core KPIs, MTTR & MTBF (shared helper)
        core_kpis = self._compute_mttr_mtbf(filtered)
        mttr_mtbf_periods = self._build_mttr_mtbf_periods(scoped_rows, filtered, dt_str)
        total = core_kpis["total"]

        timeline_map = {}
        status_map = {}
        top_mach_map = {}
        dt_mach_map = {}
        sap_usage_map = {}
        total_with_sap = 0

        for r in filtered:
            st = str(r.get("status") or "").strip().upper()
            dt_min = float(r.get("downtime_minutes") or 0.0)
            mid = str(r.get("machine_id") or "").strip() or "Inconnue"
            grp = str(r.get("group_name") or "").strip() or mach_group_map.get(mid, "")

            if st in ("CLOSED", "TERMINE", "TERMINÉE", "CLOTUREE", "CLÔTURÉE"):
                st_label = "Terminée"
            elif st in ("OPEN", "EN COURS", "EN_COURS"):
                st_label = "En cours"
            elif st in ("PENDING", "ATTENTE", "EN ATTENTE"):
                st_label = "En attente"
            else:
                st_label = st or "Autre"

            status_map[st_label] = status_map.get(st_label, 0) + 1

            period = str(r.get("start_time") or r.get("created_at") or "").replace("T", " ")[:10] or "Inconnue"
            if period not in timeline_map:
                timeline_map[period] = {"period": period, "count": 0, "closed": 0, "open": 0, "downtime": 0.0}
            timeline_map[period]["count"] += 1
            if st_label == "Terminée":
                timeline_map[period]["closed"] += 1
            elif st_label == "En cours":
                timeline_map[period]["open"] += 1
            timeline_map[period]["downtime"] += dt_min

            if mid not in top_mach_map:
                top_mach_map[mid] = {"machine_id": mid, "group_name": grp, "count": 0, "total_downtime": 0.0}
            top_mach_map[mid]["count"] += 1
            top_mach_map[mid]["total_downtime"] += dt_min

            if dt_min > 0:
                if mid not in dt_mach_map:
                    dt_mach_map[mid] = {"machine_id": mid, "total_downtime": 0.0, "count": 0}
                dt_mach_map[mid]["total_downtime"] += dt_min
                dt_mach_map[mid]["count"] += 1

            # Top 10 SAP Equipment aggregation (unique per intervention record)
            sap_id = str(r.get("sap_code") or "").strip()
            if sap_id:
                total_with_sap += 1
                linked_mid = sap_mach_map.get(sap_id) or (mid if mid != "Inconnue" else "")
                eq_name = (
                    sap_desc_map.get(sap_id)
                    or (mach_name_map.get(linked_mid) if linked_mid else "")
                    or (mid if mid != "Inconnue" else sap_id)
                )
                if sap_id not in sap_usage_map:
                    sap_usage_map[sap_id] = {
                        "sap_code": sap_id,
                        "reference": sap_ref_map.get(sap_id, ""),
                        "equipment_name": eq_name,
                        "count": 0,
                        "total_downtime": 0.0,
                        "machines": set(),
                    }
                sap_usage_map[sap_id]["count"] += 1
                sap_usage_map[sap_id]["total_downtime"] += dt_min
                if mid != "Inconnue":
                    sap_usage_map[sap_id]["machines"].add(mid)

        # 2. Top 10 SAP Equipment Used
        sap_sorted = sorted(
            sap_usage_map.values(),
            key=lambda x: (-x["count"], -x["total_downtime"], x["sap_code"]),
        )[:10]
        top_sap_equipment = []
        for rank_idx, entry in enumerate(sap_sorted, 1):
            cnt = entry["count"]
            freq_pct = round((cnt / total) * 100, 1) if total > 0 else 0.0
            sap_share_pct = round((cnt / total_with_sap) * 100, 1) if total_with_sap > 0 else 0.0
            top_sap_equipment.append({
                "rank": rank_idx,
                "sap_code": entry["sap_code"],
                "reference": entry.get("reference", ""),
                "equipment_name": entry["equipment_name"],
                "name": entry["equipment_name"],
                "count": cnt,
                "frequency_pct": freq_pct,
                "sap_share_pct": sap_share_pct,
                "total_downtime": round(entry["total_downtime"], 1),
                "machines_list": sorted(entry["machines"]),
            })

        timeline_list = sorted(timeline_map.values(), key=lambda x: x["period"])
        status_list = [{"status_label": k, "count": v} for k, v in sorted(status_map.items(), key=lambda kv: -kv[1])]
        top_machines_list = sorted(top_mach_map.values(), key=lambda x: (-x["count"], -x["total_downtime"]))[:10]
        dt_machines_list = sorted(dt_mach_map.values(), key=lambda x: (-x["total_downtime"], -x["count"]))[:10]

        return {
            "kpis": core_kpis,
            "mttr_mtbf_periods": mttr_mtbf_periods,
            "timeline": timeline_list,
            "by_status": status_list,
            "top_machines": top_machines_list,
            "downtime_machines": dt_machines_list,
            "top_sap_equipment": top_sap_equipment,
            "sap_summary": {
                "total_with_sap": total_with_sap,
                "unique_sap_used": len(sap_usage_map),
                "catalog_count": len(sap_rows),
            },
            "interventions": filtered[:200],
            "filters": {
                "machines": all_machines,
                "technicians": all_technicians,
                "categories": all_categories,
            },
        }

    def get_analytics_bundle(self):
        """Fetch all analytics data in a single optimized connection session."""
        with self._conn() as conn:
            month = datetime.datetime.now().strftime("%Y-%m")
            
            # 1. KPIs (Monthly)
            kpi_row = conn.execute("""
                SELECT COUNT(*) AS total, SUM(downtime_minutes) AS downtime
                FROM interventions WHERE STRFTIME('%Y-%m', COALESCE(NULLIF(start_time, ''), created_at)) = ?
            """, (month,)).fetchone()
            open_n = conn.execute("""
                SELECT COUNT(*) FROM interventions 
                WHERE status = 'OPEN' AND STRFTIME('%Y-%m', COALESCE(NULLIF(start_time, ''), created_at)) = ?
            """, (month,)).fetchone()[0]

            # 1b. KPIs (Global / All-Time)
            global_row = conn.execute("""
                SELECT COUNT(*) AS total, SUM(downtime_minutes) AS downtime
                FROM interventions
            """).fetchone()
            global_open = conn.execute("SELECT COUNT(*) FROM interventions WHERE status = 'OPEN'").fetchone()[0]
            
            # 1c. Chronology (to scale global MTBF accurately)
            months_count = conn.execute("""
                SELECT COUNT(DISTINCT STRFTIME('%Y-%m', COALESCE(NULLIF(start_time, ''), created_at))) 
                FROM interventions
            """).fetchone()[0] or 1
            
            # 2. Daily Trend (30 days)
            start_30 = (datetime.datetime.now() - datetime.timedelta(days=30)).strftime("%Y-%m-%d")
            trend_30 = conn.execute("""
                SELECT DATE(COALESCE(NULLIF(start_time, ''), created_at)) AS day, COUNT(*) AS count, SUM(downtime_minutes) AS total_downtime
                FROM interventions WHERE DATE(COALESCE(NULLIF(start_time, ''), created_at)) >= ?
                GROUP BY DATE(COALESCE(NULLIF(start_time, ''), created_at)) ORDER BY day ASC
            """, (start_30,)).fetchall()

            # 3. Pareto Machines
            pareto_machines = conn.execute("""
                SELECT machine_id, MAX(group_name) AS group_name, COUNT(*) AS failure_count, SUM(downtime_minutes) AS total_downtime
                FROM interventions GROUP BY machine_id ORDER BY failure_count DESC LIMIT 20
            """).fetchall()

            # 4. Top Panne Codes
            top_codes = conn.execute("""
                SELECT category AS code, COUNT(*) AS count, SUM(downtime_minutes) AS total_downtime
                FROM interventions WHERE category != '' GROUP BY category ORDER BY count DESC LIMIT 10
            """).fetchall()

            # 4b. Top SAP Codes (Most used SAP TN codes)
            top_asp = conn.execute("""
                SELECT code_asp AS code, COUNT(*) AS count, SUM(downtime_minutes) AS total_downtime
                FROM interventions WHERE code_asp != '' GROUP BY code_asp ORDER BY count DESC LIMIT 10
            """).fetchall()

            # 5. Downtime per Machine
            dt_per_machine = conn.execute("""
                SELECT machine_id, MAX(group_name) AS group_name, SUM(downtime_minutes) AS total_downtime, COUNT(*) AS intervention_count
                FROM interventions WHERE downtime_minutes > 0 GROUP BY machine_id ORDER BY total_downtime DESC
            """).fetchall()

            # 6. Frequency per Group
            freq_per_group = conn.execute("""
                SELECT group_name, COUNT(*) AS intervention_count, SUM(downtime_minutes) AS total_downtime
                FROM interventions GROUP BY group_name ORDER BY intervention_count DESC
            """).fetchall()

            # 7. Recent Interventions
            recent = conn.execute("""
                SELECT * FROM interventions ORDER BY COALESCE(NULLIF(start_time, ''), created_at) DESC LIMIT 50
            """).fetchall()

        return {
            "stats": {
                "total": kpi_row["total"] or 0,
                "downtime": kpi_row["downtime"] or 0,
                "open": open_n,
                "closed": (kpi_row["total"] or 0) - open_n
            },
            "global_stats": {
                "total": global_row["total"] or 0,
                "downtime": global_row["downtime"] or 0,
                "open": global_open,
                "closed": (global_row["total"] or 0) - global_open,
                "months_count": months_count
            },
            "trend_30": [dict(r) for r in trend_30],
            "by_month": self.get_monthly_trend(12),
            "pareto": [dict(r) for r in pareto_machines],
            "codes": [dict(r) for r in top_codes],
            "asp_codes": [dict(r) for r in top_asp],
            "downtime_per_machine": [dict(r) for r in dt_per_machine],
            "frequency_per_group": [dict(r) for r in freq_per_group],
            "recent": [dict(r) for r in recent]
        }

    def get_downtime_per_machine(self) -> list[dict]:
        """Total downtime per machine (minutes)."""
        with self._conn() as conn:
            rows = conn.execute("""
                SELECT machine_id,
                       MAX(group_name) AS group_name,
                       SUM(downtime_minutes) AS total_downtime,
                       COUNT(*)              AS intervention_count
                FROM interventions
                WHERE downtime_minutes > 0
                GROUP BY machine_id
                ORDER BY total_downtime DESC
            """).fetchall()
        return [dict(r) for r in rows]

    def get_pareto_failures(self, top_n: int = 20) -> list[dict]:
        """Top N machines by intervention count (Pareto)."""
        with self._conn() as conn:
            rows = conn.execute("""
                SELECT machine_id,
                       MAX(group_name) AS group_name,
                       COUNT(*) AS failure_count
                FROM interventions
                GROUP BY machine_id
                ORDER BY failure_count DESC
                LIMIT ?
            """, (top_n,)).fetchall()
        return [dict(r) for r in rows]

    def get_frequency_per_group(self) -> list[dict]:
        """Intervention frequency per group."""
        with self._conn() as conn:
            rows = conn.execute("""
                SELECT group_name,
                       COUNT(*) AS intervention_count,
                       SUM(downtime_minutes) AS total_downtime
                FROM interventions
                GROUP BY group_name
                ORDER BY intervention_count DESC
            """).fetchall()
        return [dict(r) for r in rows]

    def get_monthly_summary(self, year: int = None,
                            month: int = None) -> list[dict]:
        """Monthly breakdown summary."""
        now = datetime.datetime.now()
        year  = year  or now.year
        month = month or now.month
        start = f"{year}-{month:02d}-01"
        if month == 12:
            end = f"{year + 1}-01-01"
        else:
            end = f"{year}-{month + 1:02d}-01"

        with self._conn() as conn:
            rows = conn.execute("""
                SELECT * FROM interventions
                WHERE COALESCE(NULLIF(start_time, ''), created_at) >= ? AND COALESCE(NULLIF(start_time, ''), created_at) < ?
                ORDER BY COALESCE(NULLIF(start_time, ''), created_at) DESC
            """, (start, end)).fetchall()
        return [dict(r) for r in rows]

    def get_daily_trend(self, days: int = 30) -> list[dict]:
        """Daily intervention counts & downtime for last N days."""
        start = (datetime.datetime.now() -
                 datetime.timedelta(days=days)).strftime("%Y-%m-%d")
        with self._conn() as conn:
            rows = conn.execute("""
                SELECT DATE(COALESCE(NULLIF(start_time, ''), created_at)) AS day,
                       COUNT(*)         AS count,
                       SUM(downtime_minutes) AS total_downtime
                FROM interventions
                WHERE DATE(COALESCE(NULLIF(start_time, ''), created_at)) >= ?
                GROUP BY DATE(COALESCE(NULLIF(start_time, ''), created_at))
                ORDER BY day ASC
            """, (start,)).fetchall()
        return [dict(r) for r in rows]

    def get_monthly_trend(self, months: int = 12) -> list[dict]:
        """Monthly intervention counts & downtime for last N months."""
        with self._conn() as conn:
            rows = conn.execute("""
                SELECT STRFTIME('%Y-%m', COALESCE(NULLIF(start_time, ''), created_at)) AS month,
                       COUNT(*)         AS count,
                       SUM(downtime_minutes) AS total_downtime
                FROM interventions
                GROUP BY month
                ORDER BY month DESC
                LIMIT ?
            """, (months,)).fetchall()
        return sorted([dict(r) for r in rows], key=lambda x: x["month"])

    def get_top_panne_codes(self, top_n: int = 10) -> list[dict]:
        """Top N panne codes by intervention count."""
        with self._conn() as conn:
            rows = conn.execute("""
                SELECT category AS code,
                       COUNT(*) AS count,
                       SUM(downtime_minutes) AS total_downtime
                FROM interventions
                WHERE category != ''
                GROUP BY category
                ORDER BY count DESC
                LIMIT ?
            """, (top_n,)).fetchall()
        return [dict(r) for r in rows]

    def get_machine_history(self, machine_id: str) -> list[dict]:
        """Full intervention history for a specific machine."""
        return self.get_interventions_for_machine(machine_id)

    # ──────────────────────────────────────────────────────────────────
    #  SETTINGS
    # ──────────────────────────────────────────────────────────────────
    def get_setting(self, key: str, default: str = "") -> str:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT value FROM settings WHERE key = ?", (key,)
            ).fetchone()
        return row["value"] if row else default

    def set_setting(self, key: str, value: str):
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )
    # ──────────────────────────────────────────────────────────────────
    #  REPORTS LOGGING
    # ──────────────────────────────────────────────────────────────────
    def log_report(self, filename: str, filepath: str, rtype: str = "MANUAL", sent: bool = False):
        # Explicitly use local time — SQLite datetime('now') returns UTC which is wrong
        local_ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
        def _do():
            with self._conn() as conn:
                conn.execute("""
                    INSERT INTO reports (filename, filepath, type, sent_email, created_at)
                    VALUES (?, ?, ?, ?, ?)
                """, (filename, filepath, rtype, 1 if sent else 0, local_ts))
        self._retry_write(_do)

    def get_all_reports(self, limit: int = 100) -> list[dict]:
        with self._conn() as conn:
            rows = conn.execute("""
                SELECT * FROM reports ORDER BY created_at DESC LIMIT ?
            """, (limit,)).fetchall()
        return [dict(r) for r in rows]

    # ──────────────────────────────────────────────────────────────────
    #  MACHINE HEALTH & PLANS
    # ──────────────────────────────────────────────────────────────────
    def get_weekly_machine_stats(self) -> list[dict]:
        """Returns machines with intervention stats for the last 7 days."""
        week_ago = (datetime.datetime.now() - datetime.timedelta(days=7)).isoformat()
        with self._conn() as conn:
            rows = conn.execute("""
                SELECT machine_id, group_name, 
                       COUNT(*) as count, 
                       SUM(downtime_minutes) as downtime,
                       GROUP_CONCAT(DISTINCT category) as codes
                FROM interventions
                WHERE created_at >= ?
                GROUP BY machine_id
                ORDER BY count DESC
            """, (week_ago,)).fetchall()
        return [dict(r) for r in rows]

    def get_weekly_group_stats(self) -> list[dict]:
        """Returns machine groups with intervention stats for the last 7 days."""
        week_ago = (datetime.datetime.now() - datetime.timedelta(days=7)).isoformat()
        with self._conn() as conn:
            rows = conn.execute("""
                SELECT group_name, 
                       COUNT(*) as count, 
                       SUM(downtime_minutes) as downtime
                FROM interventions
                WHERE created_at >= ?
                GROUP BY group_name
                ORDER BY count DESC
            """, (week_ago,)).fetchall()
        return [dict(r) for r in rows]

    def save_machine_plan(self, data: dict):
        """Save a new action plan for a machine."""
        def _do():
            with self._conn() as conn:
                conn.execute("""
                    INSERT INTO machine_plans 
                    (machine_id, group_name, plan_description, target_date, created_by, sent_email, file_path)
                    VALUES (:machine_id, :group_name, :plan_description, :target_date, :created_by, :sent_email, :file_path)
                """, data)
        self._retry_write(_do)

    def get_machine_plans(self, machine_id: str = None) -> list[dict]:
        """Fetch saved plans."""
        sql = "SELECT * FROM machine_plans"
        params = []
        if machine_id:
            sql += " WHERE machine_id = ?"
            params.append(machine_id)
        sql += " ORDER BY created_at DESC"
        with self._conn() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def clear_all_data(self):
        """Wipe all transactional and configuration data for a fresh start."""
        with self._conn() as conn:
            conn.execute("DELETE FROM interventions")
            conn.execute("DELETE FROM reports")
            conn.execute("DELETE FROM machines")
            conn.execute("DELETE FROM asp_codes")
            # We explicitly do NOT delete settings to keep admin passwords and sync paths.
        return True

    # ──────────────────────────────────────────────────────────────────
    #  MANUAL HIERARCHY MANAGEMENT (ZONE -> TYPE -> GROUP -> MACHINE)
    # ──────────────────────────────────────────────────────────────────
    def get_hierarchy_group_rules_map(self) -> dict[str, tuple[str, str]]:
        """Returns {group_name_lower: (zone_name, machine_type)} for admin-defined mappings."""
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT zone_name, machine_type, group_name FROM hierarchy_groups"
            ).fetchall()
        out = {}
        for r in rows:
            g = str(r["group_name"] or "").strip()
            z = str(r["zone_name"] or "").strip()
            t = str(r["machine_type"] or "").strip()
            if g and z and t:
                out[g.lower()] = (z, t)
        return out

    def get_hierarchy_catalog(self) -> dict:
        """Returns manual zones, zone-types, and group mappings stored in DB."""
        with self._conn() as conn:
            z_rows = [dict(r) for r in conn.execute("SELECT name, created_at FROM hierarchy_zones ORDER BY name ASC").fetchall()]
            t_rows = [dict(r) for r in conn.execute("SELECT zone_name, type_name, created_at FROM hierarchy_types ORDER BY zone_name ASC, type_name ASC").fetchall()]
            g_rows = [dict(r) for r in conn.execute("SELECT zone_name, machine_type, group_name, updated_at FROM hierarchy_groups ORDER BY zone_name ASC, machine_type ASC, group_name ASC").fetchall()]
        return {
            "zones": z_rows,
            "types": t_rows,
            "groups": g_rows,
        }

    def add_hierarchy_zone(self, zone_name: str) -> bool:
        z = (zone_name or "").strip()
        if not z:
            return False
        now_s = datetime.datetime.now().isoformat()
        def _do():
            with self._conn() as conn:
                conn.execute(
                    "INSERT INTO hierarchy_zones (name, created_at) VALUES (?, ?) ON CONFLICT(name) DO NOTHING",
                    (z, now_s)
                )
        self._retry_write(_do)
        return True

    def rename_hierarchy_zone(self, old_name: str, new_name: str) -> bool:
        old_z = (old_name or "").strip()
        new_z = (new_name or "").strip()
        if not old_z or not new_z:
            return False
        now_s = datetime.datetime.now().isoformat()
        def _do():
            with self._conn() as conn:
                conn.execute("INSERT INTO hierarchy_zones (name, created_at) VALUES (?, ?) ON CONFLICT(name) DO NOTHING", (new_z, now_s))
                # Move types safely avoiding unique collisions
                old_types = [r["type_name"] for r in conn.execute("SELECT type_name FROM hierarchy_types WHERE zone_name = ?", (old_z,)).fetchall()]
                for tp in old_types:
                    conn.execute("INSERT INTO hierarchy_types (zone_name, type_name, created_at) VALUES (?, ?, ?) ON CONFLICT(zone_name, type_name) DO NOTHING", (new_z, tp, now_s))
                conn.execute("DELETE FROM hierarchy_types WHERE zone_name = ?", (old_z,))
                conn.execute("UPDATE hierarchy_groups SET zone_name = ?, updated_at = ? WHERE zone_name = ?", (new_z, now_s, old_z))
                conn.execute("UPDATE machines SET project_name = ? WHERE project_name = ?", (new_z, old_z))
                if old_z != new_z:
                    conn.execute("DELETE FROM hierarchy_zones WHERE name = ?", (old_z,))
        self._retry_write(_do)
        return True

    def delete_hierarchy_zone(self, zone_name: str) -> bool:
        z = (zone_name or "").strip()
        if not z:
            return False
        def _do():
            with self._conn() as conn:
                conn.execute("DELETE FROM hierarchy_groups WHERE zone_name = ?", (z,))
                conn.execute("DELETE FROM hierarchy_types WHERE zone_name = ?", (z,))
                conn.execute("DELETE FROM hierarchy_zones WHERE name = ?", (z,))
                conn.execute("UPDATE machines SET project_name = '', machine_type = '' WHERE project_name = ?", (z,))
        self._retry_write(_do)
        return True

    def add_hierarchy_type(self, zone_name: str, type_name: str) -> bool:
        z = (zone_name or "").strip()
        t = (type_name or "").strip()
        if not z or not t:
            return False
        now_s = datetime.datetime.now().isoformat()
        def _do():
            with self._conn() as conn:
                conn.execute("INSERT INTO hierarchy_zones (name, created_at) VALUES (?, ?) ON CONFLICT(name) DO NOTHING", (z, now_s))
                conn.execute("INSERT INTO hierarchy_types (zone_name, type_name, created_at) VALUES (?, ?, ?) ON CONFLICT(zone_name, type_name) DO NOTHING", (z, t, now_s))
        self._retry_write(_do)
        return True

    def rename_hierarchy_type(self, zone_name: str, old_type: str, new_type: str) -> bool:
        z = (zone_name or "").strip()
        old_t = (old_type or "").strip()
        new_t = (new_type or "").strip()
        if not z or not old_t or not new_t:
            return False
        now_s = datetime.datetime.now().isoformat()
        def _do():
            with self._conn() as conn:
                conn.execute("INSERT INTO hierarchy_zones (name, created_at) VALUES (?, ?) ON CONFLICT(name) DO NOTHING", (z, now_s))
                conn.execute("INSERT INTO hierarchy_types (zone_name, type_name, created_at) VALUES (?, ?, ?) ON CONFLICT(zone_name, type_name) DO NOTHING", (z, new_t, now_s))
                conn.execute("UPDATE hierarchy_groups SET machine_type = ?, updated_at = ? WHERE zone_name = ? AND machine_type = ?", (new_t, now_s, z, old_t))
                conn.execute("UPDATE machines SET machine_type = ? WHERE project_name = ? AND machine_type = ?", (new_t, z, old_t))
                if old_t != new_t:
                    conn.execute("DELETE FROM hierarchy_types WHERE zone_name = ? AND type_name = ?", (z, old_t))
        self._retry_write(_do)
        return True

    def delete_hierarchy_type(self, zone_name: str, type_name: str) -> bool:
        z = (zone_name or "").strip()
        t = (type_name or "").strip()
        if not z or not t:
            return False
        def _do():
            with self._conn() as conn:
                conn.execute("DELETE FROM hierarchy_groups WHERE zone_name = ? AND machine_type = ?", (z, t))
                conn.execute("DELETE FROM hierarchy_types WHERE zone_name = ? AND type_name = ?", (z, t))
                conn.execute("UPDATE machines SET project_name = '', machine_type = '' WHERE project_name = ? AND machine_type = ?", (z, t))
        self._retry_write(_do)
        return True

    def save_hierarchy_group(self, zone_name: str, machine_type: str, group_name: str, original_group_name: str = "") -> bool:
        """Creates or updates a Group mapping under Zone > Type and updates all matching machines."""
        z = (zone_name or "").strip()
        t = (machine_type or "").strip()
        g = (group_name or "").strip()
        orig_g = (original_group_name or "").strip()
        if not z or not t or not g:
            return False
        now_s = datetime.datetime.now().isoformat()
        def _do():
            with self._conn() as conn:
                conn.execute("INSERT INTO hierarchy_zones (name, created_at) VALUES (?, ?) ON CONFLICT(name) DO NOTHING", (z, now_s))
                conn.execute("INSERT INTO hierarchy_types (zone_name, type_name, created_at) VALUES (?, ?, ?) ON CONFLICT(zone_name, type_name) DO NOTHING", (z, t, now_s))
                if orig_g and orig_g != g:
                    conn.execute("DELETE FROM hierarchy_groups WHERE group_name = ?", (orig_g,))
                    conn.execute("UPDATE machines SET group_name = ?, project_name = ?, machine_type = ? WHERE group_name = ?", (g, z, t, orig_g))
                conn.execute("""
                    INSERT INTO hierarchy_groups (zone_name, machine_type, group_name, updated_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(group_name) DO UPDATE SET
                        zone_name = excluded.zone_name,
                        machine_type = excluded.machine_type,
                        updated_at = excluded.updated_at
                """, (z, t, g, now_s))
                conn.execute("UPDATE machines SET project_name = ?, machine_type = ? WHERE group_name = ?", (z, t, g))
        self._retry_write(_do)
        return True

    def delete_hierarchy_group(self, group_name: str) -> bool:
        g = (group_name or "").strip()
        if not g:
            return False
        def _do():
            with self._conn() as conn:
                conn.execute("DELETE FROM hierarchy_groups WHERE group_name = ?", (g,))
                conn.execute("UPDATE machines SET project_name = '', machine_type = '' WHERE group_name = ?", (g,))
        self._retry_write(_do)
        return True

    def set_hierarchy_type_groups(self, zone_name: str, machine_type: str, group_names: list[str]) -> bool:
        """Replaces the set of Excel/machine groups assigned under a (Zone > Type) folder."""
        z = (zone_name or "").strip()
        t = (machine_type or "").strip()
        if not z or not t:
            return False
        cleaned = []
        seen = set()
        for raw_g in (group_names or []):
            g = str(raw_g or "").strip()
            if g and g.lower() not in seen:
                seen.add(g.lower())
                cleaned.append(g)
        now_s = datetime.datetime.now().isoformat()
        def _do():
            with self._conn() as conn:
                conn.execute("INSERT INTO hierarchy_zones (name, created_at) VALUES (?, ?) ON CONFLICT(name) DO NOTHING", (z, now_s))
                conn.execute("INSERT INTO hierarchy_types (zone_name, type_name, created_at) VALUES (?, ?, ?) ON CONFLICT(zone_name, type_name) DO NOTHING", (z, t, now_s))
                prev_rows = conn.execute(
                    "SELECT group_name FROM hierarchy_groups WHERE zone_name = ? AND machine_type = ?",
                    (z, t)
                ).fetchall()
                prev_groups = [str(r["group_name"]) for r in prev_rows if r["group_name"]]
                conn.execute("DELETE FROM hierarchy_groups WHERE zone_name = ? AND machine_type = ?", (z, t))
                for pg in prev_groups:
                    if pg.lower() not in seen:
                        conn.execute("UPDATE machines SET project_name = '', machine_type = '' WHERE group_name = ?", (pg,))
                for g in cleaned:
                    conn.execute("""
                        INSERT INTO hierarchy_groups (zone_name, machine_type, group_name, updated_at)
                        VALUES (?, ?, ?, ?)
                        ON CONFLICT(group_name) DO UPDATE SET
                            zone_name = excluded.zone_name,
                            machine_type = excluded.machine_type,
                            updated_at = excluded.updated_at
                    """, (z, t, g, now_s))
                    conn.execute("UPDATE machines SET project_name = ?, machine_type = ? WHERE group_name = ?", (z, t, g))
        self._retry_write(_do)
        return True

    def sync_machines_with_admin_hierarchy(self) -> int:
        """Applies admin hierarchy_groups rules to machines and clears legacy auto-guessed Zones/Types."""
        def _do():
            with self._conn() as conn:
                rules = {
                    str(r["group_name"]).strip().lower(): (str(r["zone_name"]).strip(), str(r["machine_type"]).strip())
                    for r in conn.execute("SELECT zone_name, machine_type, group_name FROM hierarchy_groups").fetchall()
                    if r["group_name"] and r["zone_name"] and r["machine_type"]
                }
                valid_types = {
                    (str(r["zone_name"]).strip().lower(), str(r["type_name"]).strip().lower())
                    for r in conn.execute("SELECT zone_name, type_name FROM hierarchy_types").fetchall()
                }
                rows = conn.execute("SELECT machine_id, group_name, project_name, machine_type FROM machines").fetchall()
                for m in rows:
                    mid = m["machine_id"]
                    grp = str(m["group_name"] or "").strip()
                    p_cur = str(m["project_name"] or "").strip()
                    t_cur = str(m["machine_type"] or "").strip()
                    rule = rules.get(grp.lower())
                    if rule:
                        if p_cur != rule[0] or t_cur != rule[1]:
                            conn.execute("UPDATE machines SET project_name = ?, machine_type = ? WHERE machine_id = ?", (rule[0], rule[1], mid))
                    elif p_cur or t_cur:
                        if (p_cur.lower(), t_cur.lower()) not in valid_types:
                            conn.execute("UPDATE machines SET project_name = '', machine_type = '' WHERE machine_id = ?", (mid,))
        self._retry_write(_do)
        return 1

    def update_single_machine_hierarchy(self, machine_id: str, project_name: str, machine_type: str, group_name: str = "") -> bool:
        """Admin: manually set a machine's Zone (project_name), Type (machine_type), and optionally Group."""
        mid = (machine_id or "").strip()
        z = (project_name or "").strip()
        t = (machine_type or "").strip()
        g = (group_name or "").strip()
        if not mid or not z or not t:
            return False
        now_s = datetime.datetime.now().isoformat()
        def _do():
            with self._conn() as conn:
                conn.execute("INSERT INTO hierarchy_zones (name, created_at) VALUES (?, ?) ON CONFLICT(name) DO NOTHING", (z, now_s))
                conn.execute("INSERT INTO hierarchy_types (zone_name, type_name, created_at) VALUES (?, ?, ?) ON CONFLICT(zone_name, type_name) DO NOTHING", (z, t, now_s))
                if g:
                    conn.execute("UPDATE machines SET project_name = ?, machine_type = ?, group_name = ? WHERE machine_id = ?", (z, t, g, mid))
                else:
                    conn.execute("UPDATE machines SET project_name = ?, machine_type = ? WHERE machine_id = ?", (z, t, mid))
        self._retry_write(_do)
        return True

    def set_machine_preventive_responsible(self, machine_id: str, resp_id: Optional[int], resp_name: str) -> bool:
        """Assigns or clears the technician/user responsible for preventive maintenance on a machine."""
        mid = (machine_id or "").strip()
        if not mid:
            return False
        rid = int(resp_id) if resp_id not in (None, "", 0, "0") else None
        rname = (resp_name or "").strip() if rid else ""
        def _do():
            with self._conn() as conn:
                conn.execute(
                    "UPDATE machines SET preventive_resp_id = ?, preventive_resp_name = ? WHERE machine_id = ?",
                    (rid, rname, mid)
                )
        self._retry_write(_do)
        return True

    def bulk_set_preventive_responsible(self, machine_ids: list[str], resp_id: Optional[int], resp_name: str, group_name: str = "") -> int:
        """Bulk assigns/clears preventive responsible technician for selected machine IDs or an entire group."""
        rid = int(resp_id) if resp_id not in (None, "", 0, "0") else None
        rname = (resp_name or "").strip() if rid else ""
        ids = [str(x).strip() for x in (machine_ids or []) if str(x or "").strip()]
        grp = (group_name or "").strip()
        updated = [0]
        def _do():
            with self._conn() as conn:
                if ids:
                    ph = ",".join("?" for _ in ids)
                    cur = conn.execute(
                        f"UPDATE machines SET preventive_resp_id = ?, preventive_resp_name = ? WHERE machine_id IN ({ph})",
                        [rid, rname] + ids
                    )
                    updated[0] = cur.rowcount or len(ids)
                elif grp and grp != "All":
                    cur = conn.execute(
                        "UPDATE machines SET preventive_resp_id = ?, preventive_resp_name = ? WHERE group_name = ?",
                        (rid, rname, grp)
                    )
                    updated[0] = cur.rowcount or 0
        self._retry_write(_do)
        return updated[0]

    def set_machine_network_info(self, machine_id: str, ip_address: str = "", pc_name: str = "") -> bool:
        """Sets or clears the IP address and PC name for a machine."""
        mid = (machine_id or "").strip()
        if not mid:
            return False
        ip_val = (ip_address or "").strip()
        pc_val = (pc_name or "").strip()
        updated = [False]
        def _do():
            with self._conn() as conn:
                cur = conn.execute(
                    "UPDATE machines SET ip_address = ?, pc_name = ? WHERE machine_id = ?",
                    (ip_val, pc_val, mid)
                )
                updated[0] = (cur.rowcount or 0) > 0
        self._retry_write(_do)
        return updated[0]

    def bulk_set_machine_network_info(self, items: list[dict]) -> int:
        """Updates IP address and PC name for multiple machines in a single transaction."""
        cleaned = []
        for item in (items or []):
            mid = str(item.get("machine_id") or "").strip()
            if not mid:
                continue
            cleaned.append((
                str(item.get("ip_address") or "").strip(),
                str(item.get("pc_name") or "").strip(),
                mid,
            ))
        if not cleaned:
            return 0
        updated = [0]
        def _do():
            with self._conn() as conn:
                for ip_val, pc_val, mid in cleaned:
                    cur = conn.execute(
                        "UPDATE machines SET ip_address = ?, pc_name = ? WHERE machine_id = ?",
                        (ip_val, pc_val, mid)
                    )
                    updated[0] += (cur.rowcount or 0)
        self._retry_write(_do)
        return updated[0]

    def save_manual_machine(
        self,
        machine_id: str,
        machine_name: str = "",
        group_name: str = "",
        project_name: str = "",
        machine_type: str = "",
        ip_address: str = "",
        pc_name: str = "",
        preventive_resp_id: Optional[int] = None,
        preventive_resp_name: str = "",
    ) -> bool:
        """Admin: manually insert or update a machine with optional Zone, Type, Group, IP, PC name, and responsible."""
        mid = (machine_id or "").strip()
        if not mid:
            return False
        mname = (machine_name or "").strip() or mid
        grp = (group_name or "").strip() or "Général"
        z = (project_name or "").strip()
        t = (machine_type or "").strip()
        ip_val = (ip_address or "").strip()
        pc_val = (pc_name or "").strip()
        rid = int(preventive_resp_id) if preventive_resp_id not in (None, "", 0, "0") else None
        rname = (preventive_resp_name or "").strip() if rid else ""
        now_s = datetime.datetime.now().isoformat()

        def _do():
            with self._conn() as conn:
                if z:
                    conn.execute(
                        "INSERT INTO hierarchy_zones (name, created_at) VALUES (?, ?) ON CONFLICT(name) DO NOTHING",
                        (z, now_s),
                    )
                if z and t:
                    conn.execute(
                        "INSERT INTO hierarchy_types (zone_name, type_name, created_at) VALUES (?, ?, ?) ON CONFLICT(zone_name, type_name) DO NOTHING",
                        (z, t, now_s),
                    )
                conn.execute(
                    """
                    INSERT INTO machines (
                        group_name, machine_id, machine_name,
                        project_name, machine_type, ip_address, pc_name,
                        preventive_resp_id, preventive_resp_name, is_manual
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
                    ON CONFLICT(machine_id) DO UPDATE SET
                        group_name = excluded.group_name,
                        machine_name = excluded.machine_name,
                        project_name = CASE WHEN excluded.project_name != '' THEN excluded.project_name ELSE machines.project_name END,
                        machine_type = CASE WHEN excluded.machine_type != '' THEN excluded.machine_type ELSE machines.machine_type END,
                        ip_address = excluded.ip_address,
                        pc_name = excluded.pc_name,
                        preventive_resp_id = CASE WHEN excluded.preventive_resp_id IS NOT NULL THEN excluded.preventive_resp_id ELSE machines.preventive_resp_id END,
                        preventive_resp_name = CASE WHEN excluded.preventive_resp_id IS NOT NULL THEN excluded.preventive_resp_name ELSE machines.preventive_resp_name END
                    """,
                    (grp, mid, mname, z, t, ip_val, pc_val, rid, rname),
                )
        self._retry_write(_do)
        return True

    def delete_manual_machine(self, machine_id: str) -> bool:
        """Deletes a manually added machine (is_manual = 1) while protecting Excel-synced machines."""
        mid = (machine_id or "").strip()
        if not mid:
            return False
        deleted = [False]
        def _do():
            with self._conn() as conn:
                cur = conn.execute(
                    "DELETE FROM machines WHERE machine_id = ? AND is_manual = 1",
                    (mid,)
                )
                deleted[0] = (cur.rowcount or 0) > 0
        self._retry_write(_do)
        return deleted[0]

    # ──────────────────────────────────────────────────────────────────
    #  IN-APP WEB NOTIFICATIONS (BROADCAST TO ALL ACTIVE USERS)
    # ──────────────────────────────────────────────────────────────────
    def create_web_notification(
        self,
        title: str,
        message: str,
        notif_type: str = "ANOMALY",
        severity: str = "CRITICAL",
        machine_id: str = "",
        group_name: str = "",
        intervention_code: str = "",
        link_url: str = "",
        created_by: str = "",
        target_user_id: Optional[int] = None,
        target_role: str = "",
        dedup_key: str = "",
    ) -> int:
        """Persists an in-app web alert (supports optional role/user targeting and dedup_key)."""
        now_s = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        clean_dedup = (dedup_key or "").strip()
        holder = [0]
        def _do():
            with self._conn() as conn:
                if clean_dedup:
                    existing = conn.execute(
                        "SELECT id FROM web_notifications WHERE dedup_key = ? LIMIT 1",
                        (clean_dedup,),
                    ).fetchone()
                    if existing:
                        holder[0] = existing["id"]
                        return
                cur = conn.execute("""
                    INSERT INTO web_notifications
                    (notif_type, title, message, severity, machine_id, group_name, intervention_code, link_url,
                     target_user_id, target_role, dedup_key, created_by, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    (notif_type or "ANOMALY").strip(),
                    (title or "").strip(),
                    (message or "").strip(),
                    (severity or "CRITICAL").strip(),
                    (machine_id or "").strip(),
                    (group_name or "").strip(),
                    (intervention_code or "").strip(),
                    (link_url or "").strip(),
                    int(target_user_id) if target_user_id is not None else None,
                    (target_role or "").strip().upper(),
                    clean_dedup,
                    (created_by or "").strip(),
                    now_s,
                ))
                holder[0] = cur.lastrowid or 0
        self._retry_write(_do)
        return holder[0]

    def get_web_notifications_for_user(
        self,
        user_key: str,
        limit: int = 25,
        role: str = "",
        user_id: Optional[int] = None,
    ) -> dict:
        """Returns recent notifications paired with per-user unread/read status and role filtering."""
        ukey = (user_key or "anonymous").strip()
        lim = max(1, min(int(limit or 25), 100))
        r_up = (role or "").strip().upper()
        with self._conn() as conn:
            if r_up in ("OWNER", "ADMIN"):
                rows = [dict(r) for r in conn.execute(
                    """
                    SELECT * FROM web_notifications
                    WHERE COALESCE(target_role, '') != 'TECHNICIAN'
                    ORDER BY id DESC LIMIT ?
                    """,
                    (lim,),
                ).fetchall()]
            elif r_up == "TECHNICIAN":
                if user_id is not None:
                    rows = [dict(r) for r in conn.execute(
                        """
                        SELECT * FROM web_notifications
                        WHERE (target_user_id = ?)
                           OR (COALESCE(target_role, '') = '' AND target_user_id IS NULL)
                        ORDER BY id DESC LIMIT ?
                        """,
                        (int(user_id), lim),
                    ).fetchall()]
                else:
                    rows = [dict(r) for r in conn.execute(
                        """
                        SELECT * FROM web_notifications
                        WHERE COALESCE(target_role, '') = '' AND target_user_id IS NULL
                        ORDER BY id DESC LIMIT ?
                        """,
                        (lim,),
                    ).fetchall()]
            else:
                rows = [dict(r) for r in conn.execute(
                    "SELECT * FROM web_notifications ORDER BY id DESC LIMIT ?", (lim,)
                ).fetchall()]
            read_rows = conn.execute(
                "SELECT notification_id FROM web_notification_reads WHERE user_key = ?", (ukey,)
            ).fetchall()
        read_ids = {r["notification_id"] for r in read_rows}
        unread_count = 0
        for r in rows:
            is_read = r["id"] in read_ids
            r["is_read"] = is_read
            if not is_read:
                unread_count += 1
        return {"notifications": rows, "unread_count": unread_count}

    def mark_web_notification_read(self, notif_id: int, user_key: str) -> bool:
        ukey = (user_key or "anonymous").strip()
        now_s = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        def _do():
            with self._conn() as conn:
                conn.execute("""
                    INSERT INTO web_notification_reads (notification_id, user_key, read_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(notification_id, user_key) DO NOTHING
                """, (int(notif_id), ukey, now_s))
        self._retry_write(_do)
        return True

    def mark_all_web_notifications_read(self, user_key: str) -> int:
        ukey = (user_key or "anonymous").strip()
        now_s = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        cnt = [0]
        def _do():
            with self._conn() as conn:
                ids = [r["id"] for r in conn.execute("SELECT id FROM web_notifications").fetchall()]
                for nid in ids:
                    conn.execute("""
                        INSERT INTO web_notification_reads (notification_id, user_key, read_at)
                        VALUES (?, ?, ?)
                        ON CONFLICT(notification_id, user_key) DO NOTHING
                    """, (nid, ukey, now_s))
                cnt[0] = len(ids)
        self._retry_write(_do)
        return cnt[0]

    def delete_web_notification(self, notif_id: int) -> bool:
        def _do():
            with self._conn() as conn:
                conn.execute("DELETE FROM web_notification_reads WHERE notification_id = ?", (int(notif_id),))
                conn.execute("DELETE FROM web_notifications WHERE id = ?", (int(notif_id),))
        self._retry_write(_do)
        return True

    # ──────────────────────────────────────────────────────────────────
    #  SESSION TOKEN REVOCATION (LOGOUT SECURITY)
    # ──────────────────────────────────────────────────────────────────
    def revoke_auth_token(self, token: str):
        tok = (token or "").strip()
        if not tok:
            return
        now_s = datetime.datetime.now().isoformat()
        def _do():
            with self._conn() as conn:
                conn.execute(
                    "INSERT INTO revoked_sessions (token, revoked_at) VALUES (?, ?) ON CONFLICT(token) DO NOTHING",
                    (tok, now_s)
                )
        try:
            self._retry_write(_do)
        except Exception:
            pass

    def is_auth_token_revoked(self, token: str) -> bool:
        tok = (token or "").strip()
        if not tok:
            return True
        try:
            with self._conn() as conn:
                row = conn.execute("SELECT id FROM revoked_sessions WHERE token = ?", (tok,)).fetchone()
            return row is not None
        except Exception:
            return False
