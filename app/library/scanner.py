"""Read-only library scanner with incremental re-analysis and a background job."""
import hashlib
import os
import threading
from pathlib import Path

from app.library.database import now

ANALYZER_REVISION = 1
AUDIO_EXT = {".mp3", ".flac", ".m4a", ".aac", ".ogg", ".opus", ".wav", ".wv", ".ape", ".tta"}
SKIP_PREFIXES = (".", "@", "#")
_CONSTANTS = ("MP3_TIERS", "CLIFF_DB", "CLIFF_WINDOW_HZ", "SEARCH_START_HZ", "SUSTAIN_CHECK_HZ",
              "MIN_SUSTAIN_HZ", "MAX_CLIFF_HZ", "MIN_CALIBRATED_CUTOFF_HZ", "CALIBRATED_SAMPLE_RATES")


class ScanError(ValueError):
    """Invalid scan request."""


class ScanBusy(RuntimeError):
    """A scan is already running."""


def analyzer_version():
    from app import analysis, main
    payload = repr([ANALYZER_REVISION, main.N_FFT, main.HOP, main.MAX_SECONDS]
                   + [getattr(analysis, n, None) for n in _CONSTANTS])
    return hashlib.sha1(payload.encode()).hexdigest()[:10]


def _raise_walk_error(error):
    raise error


def iter_audio_files(root):
    # A partial traversal must fail the scan: pruning after an unreadable subtree
    # could otherwise erase valid records from the index.
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False, onerror=_raise_walk_error):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith(SKIP_PREFIXES))
        for name in sorted(filenames):
            path = Path(dirpath) / name
            # Do not follow file symlinks: a link inside the library could point outside it.
            if path.is_symlink():
                continue
            if not name.startswith(".") and path.suffix.lower() in AUDIO_EXT:
                yield path


def _message(exc):
    return str(getattr(exc, "detail", None) or exc) or type(exc).__name__


class ScanManager:
    def __init__(self, db, analyze_fn, root, version=None):
        self.db, self.analyze_fn, self.root, self.version = db, analyze_fn, Path(root), version
        self._lock = threading.Lock()
        self._cancel = threading.Event()
        self._thread = None
        self._state = self._fresh("idle")

    @staticmethod
    def _fresh(state):
        return {"state": state, "target": None, "total": 0, "done": 0, "analyzed": 0, "skipped": 0,
                "errors": 0, "removed": 0, "current": None, "error": None, "started_at": None, "finished_at": None}

    def status(self):
        with self._lock:
            return dict(self._state)

    def _set(self, **kw):
        with self._lock:
            self._state.update(kw)

    def _inc(self, key):
        with self._lock:
            self._state[key] += 1

    def _resolve(self, subpath):
        if not self.root.is_dir():
            raise ScanError(f"Library folder not found: {self.root}")
        root = self.root.resolve()
        target = (root / subpath).resolve() if subpath else root
        if target != root and root not in target.parents:
            raise ScanError("Path is outside the library")
        if not target.is_dir():
            raise ScanError("Folder not found in the library")
        return target

    def start(self, subpath=None):
        with self._lock:
            if self._thread and self._thread.is_alive():
                raise ScanBusy("A scan is already running")
            target = self._resolve(subpath)
            self._cancel.clear()
            self._state = self._fresh("running")
            self._state.update(target=str(target), started_at=now())
            self._thread = threading.Thread(target=self._run, args=(target,), daemon=True)
            self._thread.start()

    def cancel(self):
        self._cancel.set()

    def join(self, timeout=None):
        if self._thread:
            self._thread.join(timeout)

    def _run(self, target):
        version = self.version or analyzer_version()
        scan_id = None
        seen, final = set(), "done"
        try:
            scan_id = self.db.start_scan(str(target))
            files = list(iter_audio_files(target))
            self._set(total=len(files))
            for path in files:
                if self._cancel.is_set():
                    final = "cancelled"
                    break
                key = str(path)
                self._set(current=str(path.relative_to(self.root.resolve())) if self.root.resolve() in path.parents else path.name)
                try:
                    st = path.stat()
                    seen.add(key)
                    prev = self.db.stamp(key)
                    if (prev and prev["size"] == st.st_size and prev["mtime_ns"] == st.st_mtime_ns
                            and prev["analyzer_version"] == version and prev["error"] is None):
                        self._inc("skipped")
                    else:
                        try:
                            result = self.analyze_fn(key)
                            # Do not associate an analysis with a file version that changed mid-run.
                            after = path.stat()
                            if (after.st_size, after.st_mtime_ns) != (st.st_size, st.st_mtime_ns):
                                self.db.save_error(key, st.st_size, st.st_mtime_ns, version,
                                                   "File changed during analysis; retry on next scan.")
                                self._inc("errors")
                            else:
                                self.db.save_result(key, st.st_size, st.st_mtime_ns, version, result)
                                self._inc("analyzed")
                        except Exception as exc:
                            self.db.save_error(key, st.st_size, st.st_mtime_ns, version, _message(exc))
                            self._inc("errors")
                except OSError as exc:
                    # Do not prune rows if a discovered file could not be inspected.
                    final = "error"
                    self._set(error=f"Could not stat {key}: {_message(exc)}")
                    self._inc("errors")
                    break
                self._inc("done")
            # A cancellation during the final file still makes this scan incomplete.
            if final == "done" and self._cancel.is_set():
                final = "cancelled"
            # An empty root may be an unmounted NAS share; never prune it automatically.
            # Empty subfolders are safe to reconcile because the parent library was resolved.
            if final == "done" and (files or target != self.root.resolve()):
                self._set(removed=self.db.remove_missing(seen, str(target)))
        except Exception as exc:
            final = "error"
            self._set(error=_message(exc))
        finally:
            if scan_id is not None:
                self.db.finish_scan(scan_id, final, self.status())
            self._set(state=final, finished_at=now(), current=None)
