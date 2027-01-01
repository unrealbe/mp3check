"""SQLite storage for library scan results.

Keep the database file on a local volume (not NFS/SMB): SQLite locking is
unreliable on network filesystems.
"""
import json
import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS files(
  id INTEGER PRIMARY KEY,
  path TEXT UNIQUE NOT NULL,
  size INTEGER NOT NULL,
  mtime_ns INTEGER NOT NULL,
  analyzer_version TEXT,
  analyzer_revision INTEGER,
  compatibility_override INTEGER NOT NULL DEFAULT 0,
  analyzed_at TEXT,
  status TEXT,
  reported_kbps INTEGER,
  estimated_kbps INTEGER,
  spectral_profile_kbps INTEGER,
  spectral_profile_confidence TEXT,
  cutoff_hz INTEGER,
  codec TEXT,
  vbr INTEGER,
  sample_rate INTEGER,
  duration REAL,
  error TEXT,
  result_json TEXT
);
CREATE INDEX IF NOT EXISTS idx_files_status ON files(status);
CREATE TABLE IF NOT EXISTS schema_migrations(name TEXT PRIMARY KEY, applied_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS reviews(path TEXT PRIMARY KEY,size INTEGER NOT NULL,mtime_ns INTEGER NOT NULL,accepted_at TEXT NOT NULL,decision TEXT NOT NULL DEFAULT 'reviewed');
CREATE TABLE IF NOT EXISTS scans(
  id INTEGER PRIMARY KEY,
  target TEXT, state TEXT, started_at TEXT, finished_at TEXT,
  total INTEGER, analyzed INTEGER, skipped INTEGER, errors INTEGER, removed INTEGER,
  done INTEGER NOT NULL DEFAULT 0, mode TEXT NOT NULL DEFAULT 'standard'
);
CREATE TABLE IF NOT EXISTS scan_progress(
  scan_id INTEGER NOT NULL REFERENCES scans(id) ON DELETE CASCADE,
  path TEXT NOT NULL,
  PRIMARY KEY(scan_id, path)
);
CREATE TABLE IF NOT EXISTS reanalysis_runs(
  id INTEGER PRIMARY KEY, state TEXT NOT NULL, version TEXT NOT NULL, target TEXT,
  reconcile_missing INTEGER NOT NULL DEFAULT 0,
  total INTEGER NOT NULL DEFAULT 0, done INTEGER NOT NULL DEFAULT 0,
  analyzed INTEGER NOT NULL DEFAULT 0, skipped INTEGER NOT NULL DEFAULT 0,
  errors INTEGER NOT NULL DEFAULT 0, started_at TEXT, finished_at TEXT
);
CREATE TABLE IF NOT EXISTS reanalysis_items(
  run_id INTEGER NOT NULL REFERENCES reanalysis_runs(id) ON DELETE CASCADE,
  file_id INTEGER NOT NULL, path TEXT NOT NULL, size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL,
  processed INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(run_id, file_id)
);
CREATE INDEX IF NOT EXISTS idx_reanalysis_items_pending ON reanalysis_items(run_id, processed, file_id);
"""

SORTS = {
    "path": "path COLLATE NOCASE",
    "status": "status",
    "reported_kbps": "reported_kbps",
    "estimated_kbps": "COALESCE(spectral_profile_kbps, estimated_kbps)",
    "cutoff_hz": "cutoff_hz",
    "analyzed_at": "analyzed_at",
    "duration": "duration",
    "suspicion": "CASE status WHEN 'likely_transcoded' THEN 0 WHEN 'inconclusive' THEN 1 WHEN 'error' THEN 2 ELSE 3 END",
}
COLUMNS = ("id, path, size, status, reported_kbps, estimated_kbps, spectral_profile_kbps, spectral_profile_confidence, cutoff_hz, codec, vbr, "
           "sample_rate, duration, analyzed_at, error, analyzer_version, analyzer_revision, compatibility_override, CASE WHEN EXISTS (SELECT 1 FROM reviews r WHERE r.path=files.path AND r.size=files.size AND r.mtime_ns=files.mtime_ns) THEN 1 ELSE 0 END AS accepted, (SELECT r.decision FROM reviews r WHERE r.path=files.path AND r.size=files.size AND r.mtime_ns=files.mtime_ns) AS review_decision")


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _folder_path_bounds(folder):
    """Return an indexable half-open path range for a folder and its descendants."""
    prefix = folder.rstrip("/") + "/"
    # '/' is ASCII 47, so '0' is the next character. Every descendant path
    # beginning with prefix sorts below this upper bound using SQLite BINARY order.
    return prefix, prefix[:-1] + "0"


class Database:
    def __init__(self, path):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        with self._lock:
            if str(path) != ":memory:":
                self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA busy_timeout=5000")
            self._conn.executescript(SCHEMA)
            review_columns = {r[1] for r in self._conn.execute('PRAGMA table_info(reviews)')}
            if 'decision' not in review_columns:
                self._conn.execute("ALTER TABLE reviews ADD COLUMN decision TEXT NOT NULL DEFAULT 'reviewed'")
            file_columns = {r[1] for r in self._conn.execute('PRAGMA table_info(files)')}
            if 'spectral_profile_kbps' not in file_columns:
                self._conn.execute("ALTER TABLE files ADD COLUMN spectral_profile_kbps INTEGER")
            if 'spectral_profile_confidence' not in file_columns:
                self._conn.execute("ALTER TABLE files ADD COLUMN spectral_profile_confidence TEXT")
                self._conn.execute(
                    "UPDATE files SET spectral_profile_confidence='unknown' "
                    "WHERE spectral_profile_kbps IS NOT NULL"
                )
            if 'analyzer_revision' not in file_columns:
                self._conn.execute("ALTER TABLE files ADD COLUMN analyzer_revision INTEGER")
            if 'compatibility_override' not in file_columns:
                self._conn.execute("ALTER TABLE files ADD COLUMN compatibility_override INTEGER NOT NULL DEFAULT 0")
            # Earlier builds may have stored the spectral reference in result_json
            # before the dedicated column was populated. Run this compatibility
            # backfill once; a migration marker avoids rescanning JSON on every
            # container restart. Fetch in bounded batches to cap memory use.
            migration_name = "backfill_spectral_profile_kbps_v1"
            migration = self._conn.execute(
                "SELECT 1 FROM schema_migrations WHERE name=?", (migration_name,)
            ).fetchone()
            if migration is None:
                cursor = self._conn.execute(
                    "SELECT id, result_json FROM files "
                    "WHERE spectral_profile_kbps IS NULL AND result_json LIKE '%spectral_profile_kbps%'"
                )
                while True:
                    batch = cursor.fetchmany(250)
                    if not batch:
                        break
                    for row in batch:
                        try:
                            stored_result = json.loads(row["result_json"])
                        except (TypeError, ValueError):
                            continue
                        profile = (
                            stored_result.get("spectral_profile_kbps")
                            if isinstance(stored_result, dict) else None
                        )
                        if isinstance(profile, int) and not isinstance(profile, bool) and 0 < profile < 2**63:
                            self._conn.execute(
                                "UPDATE files SET spectral_profile_kbps=? "
                                "WHERE id=? AND spectral_profile_kbps IS NULL",
                                (profile, row["id"]),
                            )
                self._conn.execute(
                    "INSERT INTO schema_migrations(name, applied_at) VALUES(?, ?)",
                    (migration_name, now()),
                )
            reanalysis_columns = {r[1] for r in self._conn.execute('PRAGMA table_info(reanalysis_runs)')}
            if 'reconcile_missing' not in reanalysis_columns:
                # Existing queued runs may have been single-file reanalyses; default
                # them to no scope-wide cleanup rather than risk deleting unrelated rows.
                self._conn.execute(
                    'ALTER TABLE reanalysis_runs ADD COLUMN reconcile_missing INTEGER NOT NULL DEFAULT 0'
                )
            columns = {r[1] for r in self._conn.execute('PRAGMA table_info(scans)')}
            if 'done' not in columns:
                self._conn.execute('ALTER TABLE scans ADD COLUMN done INTEGER NOT NULL DEFAULT 0')
            if 'mode' not in columns:
                self._conn.execute("ALTER TABLE scans ADD COLUMN mode TEXT NOT NULL DEFAULT 'standard'")
            # A process restart can leave a scan marked as running forever.
            self._conn.execute(
                "UPDATE scans SET state='interrupted', finished_at=? WHERE state='running'",
                (now(),),
            )
            self._conn.execute(
                "UPDATE reanalysis_runs SET state='interrupted', finished_at=? WHERE state='running'",
                (now(),),
            )
            self._conn.commit()

    def _all(self, sql, args=()):
        with self._lock:
            return self._conn.execute(sql, args).fetchall()

    def _run(self, sql, args=()):
        with self._lock:
            try:
                cur = self._conn.execute(sql, args)
                self._conn.commit()
                return cur
            except Exception:
                # A failed SQLite write must not poison the shared connection
                # for subsequent checkpoint/finalization transactions.
                if self._conn.in_transaction:
                    self._conn.rollback()
                raise

    def outdated_count(self, version, target=None, revision=None):
        where = [
            "(status IS NULL OR status != 'not_analyzed')",
            "(analyzer_version IS NULL OR analyzer_version != ? OR analyzer_revision IS NULL)",
        ]
        args = [version]
        if revision is not None:
            where[-1] = "(analyzer_version IS NULL OR analyzer_version != ? OR analyzer_revision IS NULL OR analyzer_revision != ?)"
            args.append(revision)
        if target:
            prefix = target.rstrip("/") + "/"
            where.append("(path=? OR substr(path,1,?)=?)")
            args.extend((target, len(prefix), prefix))
        return self._all(
            "SELECT COUNT(*) AS n FROM files WHERE " + " AND ".join(where), args
        )[0]["n"]

    def outdated_files(self, version, target=None, limit=None, revision=None):
        where = [
            "(status IS NULL OR status != 'not_analyzed')",
            "(analyzer_version IS NULL OR analyzer_version != ? OR analyzer_revision IS NULL)",
        ]
        args = [version]
        if revision is not None:
            where[-1] = "(analyzer_version IS NULL OR analyzer_version != ? OR analyzer_revision IS NULL OR analyzer_revision != ?)"
            args.append(revision)
        if target:
            prefix = target.rstrip("/") + "/"
            where.append("(path=? OR substr(path,1,?)=?)")
            args.extend((target, len(prefix), prefix))
        sql = "SELECT id,path,size,mtime_ns FROM files WHERE " + " AND ".join(where) + " ORDER BY path COLLATE NOCASE"
        if limit is not None:
            sql += " LIMIT ?"
            args.append(limit)
        return self._all(sql, args)

    def indexed_paths_under(self, target):
        """Return file and review paths in a folder scope, including orphan reviews."""
        prefix = target.rstrip("/") + "/"
        return [row["path"] for row in self._all(
            "SELECT path FROM files WHERE path=? OR substr(path,1,?)=? "
            "UNION SELECT path FROM reviews WHERE path=? OR substr(path,1,?)=?",
            (target, len(prefix), prefix, target, len(prefix), prefix),
        )]

    def start_reanalysis(self, version, target, rows, reconcile_missing=False):
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                # Revalidate the snapshot while holding the write reservation.
                # A concurrent database change may have removed or changed a row after
                # the caller selected it but before this queue was created.
                eligible = []
                for row in rows:
                    current = self._conn.execute(
                        "SELECT id,path,size,mtime_ns FROM files "
                        "WHERE id=? AND path=? AND size=? AND mtime_ns=? ",
                        (row["id"], row["path"], row["size"], row["mtime_ns"]),
                    ).fetchone()
                    if current:
                        eligible.append(current)
                if not eligible and not reconcile_missing:
                    raise ValueError("No eligible outdated files remain for reanalysis")
                cur = self._conn.execute(
                    "INSERT INTO reanalysis_runs(state,version,target,reconcile_missing,total,started_at) "
                    "VALUES('running',?,?,?,?,?)",
                    (version, target, int(bool(reconcile_missing)), len(eligible), now()),
                )
                run_id = cur.lastrowid
                self._conn.executemany(
                    "INSERT INTO reanalysis_items(run_id,file_id,path,size,mtime_ns) VALUES(?,?,?,?,?)",
                    [(run_id, r["id"], r["path"], r["size"], r["mtime_ns"]) for r in eligible],
                )
                self._conn.commit()
                return run_id
            except Exception:
                self._conn.rollback()
                raise

    def reanalysis_run(self, run_id=None):
        if run_id is None:
            rows = self._all("SELECT * FROM reanalysis_runs ORDER BY id DESC LIMIT 1")
        else:
            rows = self._all("SELECT * FROM reanalysis_runs WHERE id=?", (run_id,))
        return dict(rows[0]) if rows else None

    def latest_active_reanalysis(self):
        rows = self._all("SELECT * FROM reanalysis_runs WHERE state IN ('running','paused','interrupted') ORDER BY id DESC LIMIT 1")
        return dict(rows[0]) if rows else None

    def reanalysis_pending(self, run_id, limit=1):
        return self._all(
            "SELECT * FROM reanalysis_items WHERE run_id=? AND processed=0 ORDER BY file_id LIMIT ?",
            (run_id, limit),
        )

    def finish_reanalysis_item(self, run_id, file_id, outcome):
        if outcome not in ("success", "skipped", "error"):
            raise ValueError("Unknown reanalysis item outcome")
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute("UPDATE reanalysis_items SET processed=1 WHERE run_id=? AND file_id=?", (run_id,file_id))
                self._conn.execute(
                    "UPDATE reanalysis_runs SET done=done+1, analyzed=analyzed+?, skipped=skipped+?, errors=errors+? WHERE id=?",
                    (int(outcome == "success"), int(outcome == "skipped"), int(outcome == "error"), run_id),
                )
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    def finish_reanalysis(self, run_id, state):
        self._run("UPDATE reanalysis_runs SET state=?,finished_at=? WHERE id=?", (state,now(),run_id))
        # Keep a small history for diagnostics without retaining one row per
        # library file forever. Active runs are never eligible for pruning.
        with self._lock:
            old = self._conn.execute(
                "SELECT id FROM reanalysis_runs WHERE state IN ('done','stopped') ORDER BY id DESC LIMIT -1 OFFSET 10"
            ).fetchall()
            ids = [row["id"] for row in old]
            if ids:
                marks = ",".join("?" for _ in ids)
                self._conn.execute(f"DELETE FROM reanalysis_items WHERE run_id IN ({marks})", ids)
                self._conn.execute(f"DELETE FROM reanalysis_runs WHERE id IN ({marks})", ids)
                self._conn.commit()

    def resume_reanalysis(self, run_id):
        self._run("UPDATE reanalysis_runs SET state='running',finished_at=NULL WHERE id=?", (run_id,))

    def stamp(self, path):
        rows = self._all("SELECT size, mtime_ns, analyzer_version, error, status FROM files WHERE path=?", (path,))
        return rows[0] if rows else None

    def _upsert(self, path, size, mtime_ns, version, **cols):
        values = {"path": path, "size": size, "mtime_ns": mtime_ns, "analyzer_version": version, "analyzer_revision": None,
                  "analyzed_at": now(), "status": None, "reported_kbps": None, "estimated_kbps": None,
                  "spectral_profile_kbps": None, "spectral_profile_confidence": None, "cutoff_hz": None, "codec": None, "vbr": None, "sample_rate": None, "duration": None,
                  "error": None, "result_json": None, "compatibility_override": 0, **cols}
        names = list(values)
        updates = ", ".join(f"{n}=excluded.{n}" for n in names if n != "path")
        self._run(
            f"INSERT INTO files({', '.join(names)}) VALUES({', '.join('?' * len(names))}) "
            f"ON CONFLICT(path) DO UPDATE SET {updates}",
            [values[n] for n in names],
        )

    def save_result(self, path, size, mtime_ns, version, result, analyzer_revision=None):
        vbr = result.get("vbr")
        self._upsert(
            path, size, mtime_ns, version, analyzer_revision=analyzer_revision,
            status=result.get("status"), reported_kbps=result.get("claimed_kbps"),
            estimated_kbps=result.get("estimated_kbps"),
            spectral_profile_kbps=result.get("spectral_profile_kbps"),
            spectral_profile_confidence=result.get("spectral_profile_confidence"),
            cutoff_hz=result.get("cutoff_hz"),
            codec=result.get("codec"), vbr=None if vbr is None else int(bool(vbr)),
            sample_rate=result.get("sample_rate"), duration=result.get("duration"),
            result_json=json.dumps(result, default=str),
        )

    def save_error(self, path, size, mtime_ns, version, message, analyzer_revision=None):
        self._upsert(path, size, mtime_ns, version, analyzer_revision=analyzer_revision,
                     status="error", error=str(message)[:2000])

    def save_pending_lossless(self, path, size, mtime_ns, version):
        self._upsert(path, size, mtime_ns, version, status="not_analyzed",
                     codec=Path(path).suffix.lower().lstrip("."), error=None)

    def accept_file(self, file_id, decision):
        if decision not in ("indeed_transcode", "not_a_transcode"): return False
        # Re-check VBR mode and insert the decision under one write transaction.
        # A concurrent reanalysis must not turn a previously-CBR row into a
        # reviewed VBR row between validation and persistence.
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    "SELECT path,size,mtime_ns,status,codec,vbr,compatibility_override FROM files WHERE id=?",
                    (file_id,),
                ).fetchone()
                if (
                    not row
                    or bool(row["compatibility_override"])
                    or row["status"] not in ("likely_transcoded", "inconclusive")
                    or str(row["codec"] or "").lower() in ("flac","alac","ape","wavpack","wv","tta","wav")
                    or str(row["codec"] or "").lower().startswith("pcm_")
                    or (str(row["codec"] or "").lower() == "mp3" and row["vbr"] is not None and bool(row["vbr"]))
                ):
                    self._conn.rollback()
                    return False
                self._conn.execute(
                    "INSERT INTO reviews(path,size,mtime_ns,accepted_at,decision) VALUES(?,?,?,?,?) "
                    "ON CONFLICT(path) DO UPDATE SET size=excluded.size,mtime_ns=excluded.mtime_ns,accepted_at=excluded.accepted_at,decision=excluded.decision",
                    (row["path"],row["size"],row["mtime_ns"],now(),decision),
                )
                self._conn.commit()
                return True
            except Exception:
                self._conn.rollback()
                raise

    def reset_review(self, file_id):
        rows = self._all("SELECT path FROM files WHERE id=?", (file_id,))
        if not rows: return False
        self._run("DELETE FROM reviews WHERE path=?", (rows[0]["path"],))
        return True

    def accept_folder(self, folder, decision):
        if decision not in ("indeed_transcode", "not_a_transcode"): return 0
        prefix, upper = _folder_path_bounds(folder)
        # Select eligible rows and persist decisions atomically with respect to
        # concurrent reanalysis updates to codec/VBR metadata.
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                rows = self._conn.execute(
                    "SELECT path,size,mtime_ns FROM files WHERE path >= ? AND path < ? "
                    "AND status IN ('likely_transcoded','inconclusive') "
                    "AND lower(coalesce(codec,'')) NOT IN ('flac','alac','ape','wavpack','wv','tta','wav') "
                    "AND lower(coalesce(codec,'')) NOT LIKE 'pcm_%' "
                    "AND NOT (lower(coalesce(codec,''))='mp3' AND coalesce(vbr,0)=1) "
                    "AND COALESCE(compatibility_override,0)=0",
                    (prefix,upper),
                ).fetchall()
                accepted_at = now()
                self._conn.executemany(
                    "INSERT INTO reviews(path,size,mtime_ns,accepted_at,decision) VALUES(?,?,?,?,?) "
                    "ON CONFLICT(path) DO UPDATE SET size=excluded.size,mtime_ns=excluded.mtime_ns,accepted_at=excluded.accepted_at,decision=excluded.decision",
                    [(x["path"],x["size"],x["mtime_ns"],accepted_at,decision) for x in rows],
                )
                self._conn.commit()
                return len(rows)
            except Exception:
                self._conn.rollback()
                raise

    def accept_folder_transcodes(self, folder):
        """Mark all unreviewed possible-transcode files in this folder tree as confirmed transcodes."""
        prefix, upper = _folder_path_bounds(folder)
        # Keep selection and writes in one immediate transaction. This prevents a
        # concurrent manual decision from being overwritten by the bulk action.
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                rows = self._conn.execute(
                    "SELECT files.path,files.size,files.mtime_ns FROM files "
                    "LEFT JOIN reviews ON reviews.path=files.path "
                    "AND reviews.size=files.size AND reviews.mtime_ns=files.mtime_ns "
                    "WHERE files.path >= ? AND files.path < ? "
                    "AND files.status IN ('likely_transcoded','inconclusive') AND lower(coalesce(files.codec,'')) NOT IN ('flac','alac','ape','wavpack','wv','tta','wav') AND lower(coalesce(files.codec,'')) NOT LIKE 'pcm_%' AND NOT (lower(coalesce(files.codec,''))='mp3' AND coalesce(files.vbr,0)=1) AND COALESCE(files.compatibility_override,0)=0 AND COALESCE(json_extract(CASE WHEN json_valid(files.result_json) THEN files.result_json ELSE '{}' END, '$.bulk_confirmation_eligible'), 1)=1 AND reviews.path IS NULL",
                    (prefix, upper),
                ).fetchall()
                accepted_at = now()
                self._conn.executemany(
                    "INSERT INTO reviews(path,size,mtime_ns,accepted_at,decision) VALUES(?,?,?,?,?) "
                    "ON CONFLICT(path) DO UPDATE SET size=excluded.size,mtime_ns=excluded.mtime_ns,"
                    "accepted_at=excluded.accepted_at,decision=excluded.decision "
                    "WHERE reviews.size != excluded.size OR reviews.mtime_ns != excluded.mtime_ns",
                    [(x["path"], x["size"], x["mtime_ns"], accepted_at, "indeed_transcode") for x in rows],
                )
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
        return len(rows)

    def count_folder_review_candidates(self, folder, direct_only=False):
        """Count current unreviewed possible-transcode files in a folder scope."""
        prefix, upper = _folder_path_bounds(folder)
        direct_clause = " AND instr(substr(files.path, ?), '/') = 0" if direct_only else ""
        args = [prefix, upper]
        if direct_only:
            args.append(len(prefix) + 1)
        rows = self._all(
            "SELECT COUNT(*) AS n FROM files LEFT JOIN reviews "
            "ON reviews.path=files.path AND reviews.size=files.size "
            "AND reviews.mtime_ns=files.mtime_ns "
            "WHERE files.path >= ? AND files.path < ? "
            "AND files.status IN ('likely_transcoded','inconclusive') "
            "AND lower(coalesce(files.codec,'')) NOT IN ('flac','alac','ape','wavpack','wv','tta','wav') "
            "AND lower(coalesce(files.codec,'')) NOT LIKE 'pcm_%' "
            "AND NOT (lower(coalesce(files.codec,''))='mp3' AND coalesce(files.vbr,0)=1) "
            "AND COALESCE(files.compatibility_override,0)=0 "
            "AND COALESCE(json_extract(CASE WHEN json_valid(files.result_json) THEN files.result_json ELSE '{}' END, '$.bulk_confirmation_eligible'), 1)=1 "
            "AND reviews.path IS NULL" + direct_clause,
            args,
        )
        return int(rows[0]["n"])

    def review_folder_unreviewed(self, folder, decision, direct_only=False,
                                  return_batch=False, expected_count=None):
        """Apply a bulk decision to current unreviewed candidates atomically.

        If expected_count is supplied, reject the action unless the candidate
        set still has that exact size inside the write transaction.
        With return_batch=True the result is (count, batch), where batch is the
        accepted_at stamp written to every row, so the decision can be undone.
        """
        if decision not in ("indeed_transcode", "not_a_transcode"):
            return (0, None) if return_batch else 0
        prefix, upper = _folder_path_bounds(folder)
        statuses = ("likely_transcoded", "inconclusive")
        placeholders = ",".join("?" for _ in statuses)
        direct_clause = " AND instr(substr(files.path, ?), '/') = 0" if direct_only else ""
        query_args = (prefix, upper, *statuses, *((len(prefix) + 1,) if direct_only else ()))
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                rows = self._conn.execute(
                    "SELECT files.path,files.size,files.mtime_ns FROM files "
                    "LEFT JOIN reviews ON reviews.path=files.path "
                    "AND reviews.size=files.size AND reviews.mtime_ns=files.mtime_ns "
                    f"WHERE files.path >= ? AND files.path < ? AND files.status IN ({placeholders}) "
                    "AND lower(coalesce(files.codec,'')) NOT IN ('flac','alac','ape','wavpack','wv','tta','wav') "
                    "AND lower(coalesce(files.codec,'')) NOT LIKE 'pcm_%' "
                    "AND NOT (lower(coalesce(files.codec,''))='mp3' AND coalesce(files.vbr,0)=1) "
                    "AND COALESCE(files.compatibility_override,0)=0 "
                    "AND COALESCE(json_extract(CASE WHEN json_valid(files.result_json) THEN files.result_json ELSE '{}' END, '$.bulk_confirmation_eligible'), 1)=1 "
                    f"AND reviews.path IS NULL{direct_clause}",
                    query_args,
                ).fetchall()
                if expected_count is not None and len(rows) != expected_count:
                    raise ValueError(
                        f"Review candidates changed: preview showed {expected_count}, "
                        f"but {len(rows)} are currently eligible. Refresh and confirm again."
                    )
                # Keep the timestamp sortable while making the batch identifier unique.
                accepted_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ") + "-" + uuid.uuid4().hex
                self._conn.executemany(
                    "INSERT INTO reviews(path,size,mtime_ns,accepted_at,decision) VALUES(?,?,?,?,?) "
                    "ON CONFLICT(path) DO UPDATE SET size=excluded.size,mtime_ns=excluded.mtime_ns,"
                    "accepted_at=excluded.accepted_at,decision=excluded.decision "
                    "WHERE reviews.size != excluded.size OR reviews.mtime_ns != excluded.mtime_ns",
                    [(x["path"], x["size"], x["mtime_ns"], accepted_at, decision) for x in rows],
                )
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
        if return_batch:
            return len(rows), (accepted_at if rows else None)
        return len(rows)

    def undo_folder_review(self, folder, decision, batch, direct_only=False):
        """Remove the decisions written by one bulk review (see review_folder_unreviewed).

        Only rows with the same decision and the same accepted_at stamp inside
        the same folder scope are removed, so reviews made at other moments are
        never touched. Returns the number of reviews removed.
        """
        if decision not in ("indeed_transcode", "not_a_transcode") or not batch:
            return 0
        prefix, upper = _folder_path_bounds(folder)
        direct_clause = " AND instr(substr(path, ?), '/') = 0" if direct_only else ""
        args = (prefix, upper, decision, batch, *((len(prefix) + 1,) if direct_only else ()))
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                cursor = self._conn.execute(
                    "DELETE FROM reviews WHERE path >= ? AND path < ? "
                    "AND decision = ? AND accepted_at = ?" + direct_clause,
                    args,
                )
                self._conn.commit()
                return cursor.rowcount
            except Exception:
                self._conn.rollback()
                raise

    def albums_needing_review(self, root, include_details=True):
        """Return unresolved album summaries, optionally including track details."""
        root_prefix = root.rstrip("/") + "/"
        root_upper = root.rstrip("/") + "0"
        candidates = self._all(
            "SELECT files.path FROM files LEFT JOIN reviews "
            "ON reviews.path=files.path AND reviews.size=files.size "
            "AND reviews.mtime_ns=files.mtime_ns "
            "WHERE files.path >= ? AND files.path < ? "
            "AND files.status IN ('likely_transcoded','inconclusive') "
            "AND lower(coalesce(files.codec,'')) NOT IN ('flac','alac','ape','wavpack','wv','tta','wav') "
            "AND lower(coalesce(files.codec,'')) NOT LIKE 'pcm_%' "
            "AND NOT (lower(coalesce(files.codec,''))='mp3' AND coalesce(files.vbr,0)=1) "
            "AND COALESCE(files.compatibility_override,0)=0 "
            "AND reviews.path IS NULL ORDER BY files.path COLLATE NOCASE",
            (root_prefix, root_upper),
        )
        albums = {}
        for row in candidates:
            parent = str(Path(row["path"]).parent)
            albums.setdefault(parent, {"path": parent, "name": Path(parent).name})
        if not albums:
            return []

        # Batch the VALUES CTE to stay below SQLite's parameter limit.
        paths = list(albums)
        for offset in range(0, len(paths), 200):
            batch = paths[offset:offset + 200]
            values = ",".join("(?,?,?)" for _ in batch)
            args = []
            for album_path in batch:
                lower = album_path.rstrip("/") + "/"
                upper = album_path.rstrip("/") + "0"
                args.extend((album_path, lower, upper))
            rows = self._all(
                "WITH albums(path, lower_bound, upper_bound) AS (VALUES " + values + ") "
                "SELECT albums.path AS album_path, files.status, "
                "reviews.decision AS review_decision, COUNT(*) AS n, "
                "SUM(CASE WHEN reviews.path IS NULL "
                "AND files.status IN ('likely_transcoded','inconclusive') "
                "AND COALESCE(json_extract(CASE WHEN json_valid(files.result_json) THEN files.result_json ELSE '{}' END, '$.bulk_confirmation_eligible'), 1)=1 "
                "THEN 1 ELSE 0 END) AS bulk_review_n "
                "FROM albums JOIN files ON files.path >= albums.lower_bound "
                "AND files.path < albums.upper_bound "
                "AND instr(substr(files.path, length(albums.lower_bound) + 1), '/') = 0 "
                "LEFT JOIN reviews ON reviews.path=files.path "
                "AND reviews.size=files.size AND reviews.mtime_ns=files.mtime_ns "
                "WHERE lower(coalesce(files.codec,'')) NOT IN ('flac','alac','ape','wavpack','wv','tta','wav') "
                "AND lower(coalesce(files.codec,'')) NOT LIKE 'pcm_%' "
                "AND NOT (lower(coalesce(files.codec,''))='mp3' AND coalesce(files.vbr,0)=1) "
                "AND COALESCE(files.compatibility_override,0)=0 "
                "GROUP BY albums.path, files.status, review_decision",
                args,
            )
            for row in rows:
                item = albums[row["album_path"]]
                for key in ("tracks", "total_tracks", "likely_transcoded",
                            "inconclusive", "consistent", "reviewed",
                            "validated_not_transcode", "confirmed_transcodes",
                            "automatic_likely_transcoded", "error", "not_analyzed",
                            "analyzed_tracks", "bulk_review_tracks"):
                    item.setdefault(key, 0)
                count = row["n"]
                item["total_tracks"] += count
                item["bulk_review_tracks"] += row["bulk_review_n"] or 0
                status = row["status"] or "unknown"
                if status in ("likely_transcoded", "inconclusive", "consistent"):
                    item["analyzed_tracks"] += count
                if status == "error":
                    item["error"] += count
                elif status == "not_analyzed":
                    item["not_analyzed"] += count
                automatic_candidate = (
                    status == "likely_transcoded" and row["review_decision"] is None
                )
                if automatic_candidate:
                    item["automatic_likely_transcoded"] += count
                if row["review_decision"] is not None:
                    item["reviewed"] += count
                    if row["review_decision"] == "not_a_transcode":
                        item["validated_not_transcode"] += count
                    elif row["review_decision"] == "indeed_transcode":
                        item["confirmed_transcodes"] += count
                elif status == "consistent":
                    item["consistent"] += count
                elif status in ("likely_transcoded", "inconclusive"):
                    item["tracks"] += count
                    item[status] += count

        queued = []
        for item in albums.values():
            if not item.get("tracks"):
                continue
            total = item.get("total_tracks", 0)
            item["flagged_percent"] = round(100 * item["tracks"] / total, 1) if total else 0.0
            item["analysis_coverage_percent"] = round(100 * item["analyzed_tracks"] / total, 1) if total else 0.0
            item["suspicious_tracks"] = []
            item["replacement_tracks"] = []
            item["validated_tracks"] = []
            item["confirmed_tracks"] = []
            queued.append(item)

        if include_details:
            # Attach direct-child track detail for the album cards. Keep the query
            # batched so large libraries do not create one SQL round-trip per album.
            for offset in range(0, len(queued), 200):
                batch = queued[offset:offset + 200]
                values = ",".join("(?,?,?)" for _ in batch)
                args = []
                for album in batch:
                    lower = album["path"].rstrip("/") + "/"
                    upper = album["path"].rstrip("/") + "0"
                    args.extend((album["path"], lower, upper))
                details = self._all(
                    "WITH albums(path, lower_bound, upper_bound) AS (VALUES " + values + ") "
                    "SELECT albums.path AS album_path, files.path, files.status, "
                    "files.reported_kbps, files.spectral_profile_kbps, "
                    "reviews.decision AS review_decision "
                    "FROM albums JOIN files ON files.path >= albums.lower_bound "
                    "AND files.path < albums.upper_bound "
                    "AND instr(substr(files.path, length(albums.lower_bound) + 1), '/') = 0 "
                    "LEFT JOIN reviews ON reviews.path=files.path "
                    "AND reviews.size=files.size AND reviews.mtime_ns=files.mtime_ns "
                    "WHERE lower(coalesce(files.codec,'')) NOT IN ('flac','alac','ape','wavpack','wv','tta','wav') "
                    "AND lower(coalesce(files.codec,'')) NOT LIKE 'pcm_%' "
                    "AND NOT (lower(coalesce(files.codec,''))='mp3' AND coalesce(files.vbr,0)=1) "
                    "AND COALESCE(files.compatibility_override,0)=0 "
                    "ORDER BY albums.path, files.path COLLATE NOCASE",
                    args,
                )
                by_path = {album["path"]: album for album in batch}
                for row in details:
                    album = by_path[row["album_path"]]
                    track = {
                        "path": row["path"],
                        "name": Path(row["path"]).name,
                        "status": row["status"],
                        "reported_kbps": row["reported_kbps"],
                        "spectral_profile_kbps": row["spectral_profile_kbps"],
                    }
                    if row["review_decision"] == "not_a_transcode":
                        album["validated_tracks"].append(track)
                    elif row["review_decision"] == "indeed_transcode":
                        album["confirmed_tracks"].append(track)
                    elif row["status"] in ("likely_transcoded", "inconclusive"):
                        album["suspicious_tracks"].append(track)
                        if row["status"] == "likely_transcoded" and row["review_decision"] is None:
                            # Keep independent dicts: the API normalizes paths in both lists.
                            # Legacy-reviewed tracks remain visible in suspicious_tracks,
                            # but must not be presented as unresolved replacement candidates.
                            album["replacement_tracks"].append(dict(track))

        return sorted(
            queued,
            key=lambda item: (
                -(item["tracks"] / item["total_tracks"] if item["total_tracks"] else 0),
                -item["likely_transcoded"], -item["inconclusive"],
                item["name"].casefold(),
            ),
        )

    def remove_missing(self, seen, under):
        """Delete rows below under whose files were not seen in a completed scan."""
        prefix = under.rstrip("/") + "/"
        rows = self._all(
            "SELECT id, path FROM files WHERE path = ? OR substr(path, 1, ?) = ?",
            (under, len(prefix), prefix),
        )
        gone = [r["id"] for r in rows if r["path"] not in seen]
        for i in range(0, len(gone), 500):
            chunk = gone[i:i + 500]
            self._run(f"DELETE FROM files WHERE id IN ({','.join('?' * len(chunk))})", chunk)
        return len(gone)

    def get(self, file_id):
        rows = self._all("SELECT files.*, files.id, CASE WHEN EXISTS (SELECT 1 FROM reviews r WHERE r.path=files.path AND r.size=files.size AND r.mtime_ns=files.mtime_ns) THEN 1 ELSE 0 END AS accepted, (SELECT r.decision FROM reviews r WHERE r.path=files.path AND r.size=files.size AND r.mtime_ns=files.mtime_ns) AS review_decision FROM files WHERE id=?", (file_id,))
        return rows[0] if rows else None

    def counts(self):
        rows = self._all(
            "SELECT files.status, "
            "CASE WHEN reviews.decision='indeed_transcode' THEN 'confirmed_transcode' "
            "WHEN reviews.decision='not_a_transcode' THEN 'reviewed_false_positive' "
            "ELSE COALESCE(files.status, 'unknown') END AS bucket, COUNT(*) AS n "
            "FROM files LEFT JOIN reviews ON reviews.path=files.path "
            "AND reviews.size=files.size AND reviews.mtime_ns=files.mtime_ns "
            "GROUP BY bucket"
        )
        return {row["bucket"]: row["n"] for row in rows}

    def list_files(self, status=None, q=None, sort="path", order="asc", limit=100, offset=0, with_result=False, prefix=None, exclude_review_queue=False, review_decision=None, transcodes_only=False):
        where, args = [], []
        if exclude_review_queue and not review_decision and not transcodes_only:
            where.append("""NOT (status IN ('likely_transcoded', 'inconclusive')
                AND lower(coalesce(codec, '')) NOT IN ('flac','alac','ape','wavpack','wv','tta','wav')
                AND lower(coalesce(codec, '')) NOT LIKE 'pcm_%'
                AND NOT (lower(coalesce(codec, '')) = 'mp3' AND coalesce(vbr, 0) = 1)
                AND COALESCE(compatibility_override, 0)=0
                AND NOT EXISTS (SELECT 1 FROM reviews WHERE reviews.path=files.path
                    AND reviews.size=files.size AND reviews.mtime_ns=files.mtime_ns))""")
        if transcodes_only:
            # Show unresolved automatic likely-transcodes plus explicit user
            # confirmations. A current false-positive decision suppresses the
            # automatic suspicion; stale decisions do not apply to changed files.
            where.append("""(
                (files.status = 'likely_transcoded'
                    AND COALESCE(files.compatibility_override, 0)=0
                    AND NOT EXISTS (
                        SELECT 1 FROM reviews r
                        WHERE r.path=files.path AND r.size=files.size
                        AND r.mtime_ns=files.mtime_ns
                    ))
                OR EXISTS (
                    SELECT 1 FROM reviews r
                    WHERE r.path=files.path AND r.size=files.size
                    AND r.mtime_ns=files.mtime_ns AND r.decision='indeed_transcode'
                )
            )""")
        if status:
            where.append("status = ?")
            args.append(status)
        if review_decision in ("indeed_transcode", "not_a_transcode", "reviewed"):
            where.append(
                "EXISTS (SELECT 1 FROM reviews r WHERE r.path=files.path "
                "AND r.size=files.size AND r.mtime_ns=files.mtime_ns AND r.decision=?)"
            )
            args.append(review_decision)
        elif review_decision == "unreviewed":
            where.append(
                "NOT EXISTS (SELECT 1 FROM reviews r WHERE r.path=files.path "
                "AND r.size=files.size AND r.mtime_ns=files.mtime_ns)"
            )
        if prefix is not None:
            where.append("path >= ? AND path < ? AND instr(substr(path, ?), '/') = 0")
            args.extend((prefix, prefix + "\uffff", len(prefix) + 1))
        if q:
            where.append("path LIKE ? ESCAPE '\\'")
            args.append("%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%")
        clause = (" WHERE " + " AND ".join(where)) if where else ""
        key = SORTS.get(sort, SORTS["path"])
        direction = "DESC" if str(order).lower() == "desc" else "ASC"
        total = self._all(f"SELECT COUNT(*) AS n FROM files{clause}", args)[0]["n"]
        limit_sql = " LIMIT ? OFFSET ?" if limit is not None else ""
        extra = [limit, offset] if limit is not None else []
        columns = COLUMNS + ", result_json" if with_result else COLUMNS
        rows = self._all(f"SELECT {columns} FROM files{clause} ORDER BY {key} {direction}, id{limit_sql}", args + extra)
        return rows, total


    def list_error_batch(self, after_id=0, limit=500):
        """Return the next stable batch of errors, ordered by immutable file id."""
        total = self._all("SELECT COUNT(*) AS n FROM files WHERE status='error' AND id>?", (after_id,))[0]["n"]
        rows = self._all(
            f"SELECT {COLUMNS} FROM files WHERE status='error' AND id>? ORDER BY id ASC LIMIT ?",
            (after_id, limit),
        )
        return rows, total

    def list_verified_transcodes(self, limit=50, offset=0):
        where = " FROM files JOIN reviews ON reviews.path=files.path AND reviews.size=files.size AND reviews.mtime_ns=files.mtime_ns WHERE reviews.decision='indeed_transcode'"
        total = self._all("SELECT COUNT(*) AS n" + where)[0]["n"]
        rows = self._all(
            "SELECT files.id, files.path, files.size, files.status, files.reported_kbps, files.estimated_kbps, files.spectral_profile_kbps, files.spectral_profile_confidence, "
            "files.cutoff_hz, files.codec, files.vbr, files.sample_rate, files.duration, files.analyzed_at, files.analyzer_version, files.analyzer_revision, "
            "files.error, files.compatibility_override, 1 AS accepted, reviews.decision AS review_decision" + where
            + " ORDER BY reviews.accepted_at DESC, files.path COLLATE NOCASE LIMIT ? OFFSET ?",
            (limit, offset),
        )
        return rows, total

    def folder_children(self, prefix, current_version=None, current_revision=None):
        """Aggregate indexed descendants and distinguish pending suspects from confirmed transcodes."""
        rows = self._all(
            "SELECT substr(f.path, length(?) + 1, instr(substr(f.path, length(?) + 1), '/') - 1) AS name, "
            "f.status, f.analyzer_version, f.analyzer_revision, f.compatibility_override, "
            "CASE WHEN r.path IS NOT NULL THEN r.decision ELSE NULL END AS review_decision, "
            "COUNT(*) AS n FROM files f LEFT JOIN reviews r "
            "ON r.path=f.path AND r.size=f.size AND r.mtime_ns=f.mtime_ns "
            "WHERE f.path >= ? AND f.path < ? "
            "AND instr(substr(f.path, length(?) + 1), '/') > 0 "
            "GROUP BY name, f.status, f.analyzer_version, f.analyzer_revision, f.compatibility_override, "
            "review_decision",
            (prefix, prefix, prefix, prefix[:-1] + "0", prefix),
        )
        folders = {}
        for row in rows:
            item = folders.setdefault(row["name"], {
                "name": row["name"], "total": 0, "likely_transcoded": 0,
                "suspect": 0, "confirmed_transcodes": 0, "inconclusive": 0,
                "automatic_likely_transcoded": 0, "automatic_inconclusive": 0,
                "reviewed_false_positives": 0, "reviewed_other": 0,
                "assessment_inconclusive": 0, "consistent": 0, "error": 0, "unknown": 0, "outdated_suspect": 0,
            })
            status = row["status"] or "unknown"
            key = status if status in ("likely_transcoded", "inconclusive", "consistent", "error") else "unknown"
            item["total"] += row["n"]
            if status == "inconclusive":
                # Preserve the folder assessment signal even when a user has reviewed the track.
                item["assessment_inconclusive"] += row["n"]
            if status == "likely_transcoded":
                item["automatic_likely_transcoded"] += row["n"]
            elif status == "inconclusive":
                item["automatic_inconclusive"] += row["n"]
            # These status totals are informational. The review buckets below
            # remain mutually exclusive and count only unresolved rows.
            if key not in ("likely_transcoded", "inconclusive"):
                item[key] += row["n"]
            if row["review_decision"] == "indeed_transcode":
                item["confirmed_transcodes"] += row["n"]
            elif row["review_decision"] == "not_a_transcode":
                item["reviewed_false_positives"] += row["n"]
            elif row["review_decision"] == "reviewed":
                item["reviewed_other"] += row["n"]
            elif row["review_decision"] is None and not bool(row["compatibility_override"]):
                if status == "likely_transcoded":
                    item["likely_transcoded"] += row["n"]
                    item["suspect"] += row["n"]
                elif status == "inconclusive":
                    item["inconclusive"] += row["n"]
            if (status in ("likely_transcoded", "inconclusive")
                    and row["review_decision"] is None and current_version
                    and (row["analyzer_version"] != current_version
                         or row["analyzer_revision"] is None
                         or (current_revision is not None and row["analyzer_revision"] != current_revision))):
                item["outdated_suspect"] += row["n"]
        return sorted(folders.values(), key=lambda item: item["name"].casefold())

    def remove_missing_file(self, path):
        """Remove a file that disappeared during this scan, including its stale review."""
        with self._lock:
            self._conn.execute("DELETE FROM reviews WHERE path=?", (path,))
            cur = self._conn.execute("DELETE FROM files WHERE path=?", (path,))
            self._conn.commit()
            return cur.rowcount

    def remove_missing_paths(self, paths):
        """Atomically remove indexed paths confirmed absent by a completed inventory."""
        unique_paths = list(dict.fromkeys(paths))
        if not unique_paths:
            return 0
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.executemany(
                    "DELETE FROM reviews WHERE path=?",
                    [(path,) for path in unique_paths],
                )
                cur = self._conn.executemany(
                    "DELETE FROM files WHERE path=?",
                    [(path,) for path in unique_paths],
                )
                removed = cur.rowcount
                self._conn.commit()
                return removed
            except Exception:
                self._conn.rollback()
                raise

    def remove_missing_for_scan(self, scan_id, under):
        """Remove files and their reviews when absent from a successfully completed scan."""
        prefix = under.rstrip('/') + '/'
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                missing = (
                    "(path=? OR substr(path,1,?)=?) "
                    "AND NOT EXISTS (SELECT 1 FROM scan_progress p "
                    "WHERE p.scan_id=? AND p.path=reviews.path)"
                )
                args = (under, len(prefix), prefix, scan_id)
                self._conn.execute("DELETE FROM reviews WHERE " + missing, args)
                cur = self._conn.execute(
                    "DELETE FROM files WHERE (path=? OR substr(path,1,?)=?) "
                    "AND NOT EXISTS (SELECT 1 FROM scan_progress p WHERE p.scan_id=? AND p.path=files.path)",
                    args,
                )
                self._conn.commit()
                return cur.rowcount
            except Exception:
                self._conn.rollback()
                raise

    def start_scan(self, target, total, mode="standard"):
        return self._run("INSERT INTO scans(target, state, started_at, total, mode) VALUES(?, 'running', ?, ?, ?)",
                         (target, now(), total, mode)).lastrowid

    def update_scan_total(self, scan_id, total):
        self._run("UPDATE scans SET total=? WHERE id=?", (total, scan_id))

    def resumable_scan(self):
        rows = self._all("SELECT * FROM scans WHERE state IN ('paused','interrupted') ORDER BY id DESC LIMIT 1")
        return dict(rows[0]) if rows else None

    def resume_scan(self, scan_id):
        self._run("UPDATE scans SET state='running', finished_at=NULL WHERE id=?", (scan_id,))

    def progress_count(self, scan_id):
        return self._all('SELECT COUNT(*) AS n FROM scan_progress WHERE scan_id=?', (scan_id,))[0]['n']

    def is_processed(self, scan_id, path):
        return bool(self._all('SELECT 1 FROM scan_progress WHERE scan_id=? AND path=?', (scan_id, path)))

    def checkpoint_scan(self, scan_id, path, stats):
        """Persist one processed path (kept for callers that need an immediate checkpoint)."""
        self.checkpoint_scan_batch(scan_id, [path], stats)

    def checkpoint_scan_batch(self, scan_id, paths, stats):
        """Persist a bounded group of processed paths and scan counters in one commit."""
        if not paths:
            return
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.executemany(
                    'INSERT OR IGNORE INTO scan_progress(scan_id,path) VALUES(?,?)',
                    [(scan_id, path) for path in paths],
                )
                self._conn.execute('UPDATE scans SET done=?, analyzed=?, skipped=?, errors=? WHERE id=?',
                                   (stats.get('done', 0), stats.get('analyzed', 0), stats.get('skipped', 0),
                                    stats.get('errors', 0), scan_id))
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    def finish_scan(self, scan_id, state, stats):
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute("UPDATE scans SET state=?, finished_at=?, total=?, done=?, analyzed=?, skipped=?, errors=?, removed=? WHERE id=?",
                                   (state, now(), stats.get('total'), stats.get('done'), stats.get('analyzed'),
                                    stats.get('skipped'), stats.get('errors'), stats.get('removed'), scan_id))
                if state in ('done', 'cancelled', 'error'):
                    self._conn.execute('DELETE FROM scan_progress WHERE scan_id=?', (scan_id,))
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    def interrupt_scan(self, scan_id, stats):
        """Best-effort recovery after a failed finalization, retaining checkpoints."""
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute(
                    "UPDATE scans SET state='interrupted', finished_at=?, done=?, analyzed=?, skipped=?, errors=?, removed=? WHERE id=?",
                    (now(), stats['done'], stats['analyzed'], stats['skipped'], stats['errors'], stats.get('removed', 0), scan_id),
                )
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    def last_scan(self):
        rows = self._all("SELECT * FROM scans ORDER BY id DESC LIMIT 1")
        return dict(rows[0]) if rows else None
