"""Persistent, manually controlled reanalysis queue for stale library records."""
import os
import stat
import threading
from pathlib import Path
from datetime import datetime, timezone

from app.library.scanner import ANALYZER_REVISION, ScanBusy, ScanError, iter_audio_files


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class ReanalysisManager:
    def __init__(self, db, scanner, root, analyze_fn, version_fn):
        self.db, self.scanner, self.root = db, scanner, Path(root)
        self.analyze_fn, self.version_fn = analyze_fn, version_fn
        self._lock = threading.RLock()
        self._pause = threading.Event()
        self._cancel = threading.Event()
        self._thread = None
        self._run_id = None
        self._state = self.db.latest_active_reanalysis()
        if self._state:
            self._run_id = self._state["id"]
        else:
            latest = self.db.reanalysis_run()
            if latest:
                self._run_id = latest["id"]

    def status(self):
        with self._lock:
            saved = self.db.reanalysis_run(self._run_id) if self._run_id else None
            if not saved:
                return {"state":"idle","total":0,"done":0,"analyzed":0,"errors":0,
                        "target":None,"started_at":None,"finished_at":None}
            return {k:saved.get(k) for k in (
                "id","state","total","done","analyzed","skipped","errors",
                "target","started_at","finished_at"
            )}

    def _reserve(self):
        if not self.scanner._operation_lock.acquire(blocking=False):
            raise ScanBusy("A library scan or another maintenance task is starting")
        try:
            with self.scanner._lock:
                busy = (self.scanner._state.get("state") == "running"
                        or (self.scanner._thread and self.scanner._thread.is_alive())
                        or self.scanner.db.resumable_scan())
            if busy:
                raise ScanBusy("Finish or resume the library scan before reanalysing files")
        except Exception:
            self.scanner._operation_lock.release()
            raise

    def start(self, target=None, file_id=None):
        self._reserve()
        try:
            if self.db.latest_active_reanalysis():
                raise ScanBusy("Resume or stop the existing manual reanalysis queue first")
            root = self.root.resolve()
            folder = (root / target).resolve() if target else root
            if folder != root and root not in folder.parents:
                raise ScanError("Folder is outside the configured library")
            if not folder.is_dir():
                raise ScanError("Folder does not exist in the library")
            version = self.version_fn()
            if file_id is not None:
                row = self.db.get(file_id)
                if not row:
                    raise ScanError("Unknown file id")
                if (row["status"] == "not_analyzed"
                        or (row["analyzer_version"] == version
                            and row["analyzer_revision"] == ANALYZER_REVISION)):
                    raise ScanError("File does not have an outdated analysis")
                candidate = Path(row["path"])
                try:
                    resolved = candidate.resolve(strict=True)
                except (OSError, RuntimeError) as exc:
                    raise ScanError("File no longer exists or cannot be accessed") from exc
                if candidate.is_symlink() or root not in resolved.parents or not resolved.is_file():
                    raise ScanError("File is outside the configured library or is not a regular file")
                rows = [row]
            else:
                rows = self.db.outdated_files(version, str(folder), revision=ANALYZER_REVISION)
            if not rows and file_id is not None:
                raise ScanError("No outdated analyses found for this file")
            run_id = self.db.start_reanalysis(
                version, str(folder), rows, reconcile_missing=file_id is None
            )
            with self._lock:
                self._run_id = run_id
                self._pause.clear()
                self._cancel.clear()
                self._thread = threading.Thread(target=self._run, args=(run_id,), daemon=True)
                self._thread.start()
            return self.status()
        except Exception:
            self.scanner._operation_lock.release()
            raise

    def resume(self):
        self._reserve()
        try:
            saved = self.db.latest_active_reanalysis()
            if not saved or saved["state"] not in ("paused","interrupted"):
                raise ScanError("There is no paused or interrupted reanalysis queue")
            self._run_id = saved["id"]
            self.db.resume_reanalysis(self._run_id)
            self._pause.clear()
            self._cancel.clear()
            self._thread = threading.Thread(target=self._run, args=(self._run_id,), daemon=True)
            self._thread.start()
            return self.status()
        except Exception:
            self.scanner._operation_lock.release()
            raise

    def auto_resume(self):
        saved = self.db.latest_active_reanalysis()
        if not saved or saved["state"] != "interrupted" or not self.root.is_dir():
            return False
        try:
            if next(iter_audio_files(self.root), None) is None:
                return False
            self.resume()
            return True
        except (ScanBusy, ScanError, OSError):
            return False

    def pause(self):
        if self.status()["state"] == "running":
            self._pause.set()
        return self.status()

    def cancel(self):
        self._cancel.set()
        self._pause.clear()
        with self._lock:
            saved = self.db.reanalysis_run(self._run_id) if self._run_id else None
            if (saved and saved["state"] in ("paused", "interrupted")
                    and not (self._thread and self._thread.is_alive())):
                self.db.finish_reanalysis(self._run_id, "stopped")
        return self.status()

    def _prune_missing(self, target):
        """Remove stale indexed paths after a complete, successful reanalysis pass."""
        # Match the full-scan safeguard: an empty or unavailable music mount
        # must never be interpreted as proof that the entire library vanished.
        if next(iter_audio_files(self.root), None) is None:
            raise ScanError("Library is empty or unavailable; refusing to remove indexed records.")
        missing = []
        scope = Path(target)
        for raw_path in self.db.indexed_paths_under(target):
            candidate = Path(raw_path)
            # The scanner does not descend into symlink directories. Check every
            # component from the candidate up to the selected scope, not only the
            # final component (lstat on a child follows symlinked ancestors).
            current = candidate
            while True:
                try:
                    info = current.lstat()
                except FileNotFoundError:
                    missing.append(raw_path)
                    break
                if stat.S_ISLNK(info.st_mode):
                    missing.append(raw_path)
                    break
                if current == scope:
                    break
                if scope not in current.parents:
                    raise ScanError("Indexed path is outside the selected reanalysis scope.")
                current = current.parent
        return self.db.remove_missing_paths(missing)

    def _run(self, run_id):
        final = "done"
        try:
            while True:
                if self._cancel.is_set():
                    final = "stopped"
                    break
                if self._pause.is_set():
                    final = "paused"
                    break
                batch = self.db.reanalysis_pending(run_id, 1)
                if not batch:
                    break
                item = batch[0]
                path = Path(item["path"])
                outcome = "error"
                try:
                    root = self.root.resolve()
                    resolved = path.resolve(strict=True)
                    if path.is_symlink() or root not in resolved.parents:
                        raise FileNotFoundError("File is no longer available inside the library")
                    # Open the resolved file without following a final-component
                    # symlink, then analyse through this stable descriptor path.
                    fd = os.open(resolved, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
                    try:
                        before = os.fstat(fd)
                        if not stat.S_ISREG(before.st_mode):
                            raise FileNotFoundError("Library entry is not a regular file")
                        if (before.st_size, before.st_mtime_ns) != (item["size"], item["mtime_ns"]):
                            outcome = "skipped"
                            self.db.finish_reanalysis_item(run_id, item["file_id"], outcome)
                            continue
                        descriptor_path = f"/proc/{os.getpid()}/fd/{fd}"
                        result = self.analyze_fn(descriptor_path)
                        after = os.fstat(fd)
                        try:
                            path_after = os.stat(resolved, follow_symlinks=False)
                        except OSError:
                            outcome = "skipped"
                            self.db.finish_reanalysis_item(run_id, item["file_id"], outcome)
                            continue
                        if (
                            (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)
                            != (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)
                            or (path_after.st_dev, path_after.st_ino, path_after.st_size, path_after.st_mtime_ns)
                            != (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)
                            or not stat.S_ISREG(path_after.st_mode)
                        ):
                            outcome = "skipped"
                            self.db.finish_reanalysis_item(run_id, item["file_id"], outcome)
                            continue
                        result["filename"] = Path(item["path"]).name
                        self.db.save_result(str(resolved), before.st_size, before.st_mtime_ns,
                                            self.version_fn(), result, ANALYZER_REVISION)
                        outcome = "success"
                    finally:
                        os.close(fd)
                except FileNotFoundError:
                    outcome = "skipped"
                except Exception:
                    # Keep the previous analysis record intact. A failed manual
                    # refresh must remain outdated and be eligible for retry.
                    outcome = "error"
                self.db.finish_reanalysis_item(run_id, item["file_id"], outcome)
            if final == "done" and self._cancel.is_set():
                final = "stopped"
            elif final == "done" and self._pause.is_set():
                final = "paused"
            saved_run = self.db.reanalysis_run(run_id)
            # A run can finish its queue with per-file failures. It is not a
            # successful inventory pass, so never use it as evidence to prune.
            if (final == "done" and not saved_run.get("errors")
                    and saved_run.get("reconcile_missing")):
                self._prune_missing(saved_run["target"])
        except Exception:
            final = "interrupted"
            raise
        finally:
            try:
                self.db.finish_reanalysis(run_id, final)
            finally:
                self.scanner._operation_lock.release()
