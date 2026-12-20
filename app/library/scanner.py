"""Read-only library scanner with incremental, pause/resume checkpoints."""
import errno
import hashlib
from concurrent.futures import ThreadPoolExecutor
import queue
from contextlib import contextmanager
import os
import stat
import threading
import time
from pathlib import Path

from app.library.database import now

ANALYZER_REVISION = 15
_CHECKPOINT_BATCH_SIZE = 24
AUDIO_EXT = {".mp3", ".flac", ".m4a", ".aac", ".ogg", ".opus", ".wav", ".wv", ".ape", ".tta"}
SKIP_PREFIXES = (".", "@", "#")
LOSSLESS_EXT = {".flac", ".alac", ".ape", ".wv", ".tta", ".wav"}
_CONSTANTS = ("MP3_TIERS", "CLIFF_DB", "CLIFF_WINDOW_HZ", "SEARCH_START_HZ", "SUSTAIN_CHECK_HZ",
              "MIN_SUSTAIN_HZ", "MAX_CLIFF_HZ", "MIN_CALIBRATED_CUTOFF_HZ", "CALIBRATED_SAMPLE_RATES",
              "HIGH_BITRATE_BOUNDARY_HZ", "HIGH_BITRATE_BOUNDARY_MARGIN_HZ", "UNKNOWN_MODE_320_MIN_CUTOFF_HZ", "MIN_VALID_SEGMENTS", "DEFAULT_SEGMENT_SECONDS")


class ScanError(ValueError):
    """Invalid scan request."""


class ScanBusy(RuntimeError):
    """A scan is already running."""


def configured_worker_count():
    """Read the bounded worker setting once when a scan is started.

    MP3CHECK_SCAN_WORKERS is an optional deployment-level override; otherwise
    the persistent Settings value is used. Invalid values fail closed to one.
    """
    configured = os.environ.get("MP3CHECK_SCAN_WORKERS")
    try:
        if configured is not None:
            workers = int(configured)
        else:
            from app.settings import read_settings
            workers = int(read_settings().get("max_workers", 1))
        return workers if 1 <= workers <= 4 else 1
    except Exception:
        return 1


def analyzer_version():
    from app import analysis, main
    payload = repr([
        ANALYZER_REVISION, main.N_FFT, main.HOP, main.MAX_SECONDS,
        main.SAMPLE_WINDOW_SECONDS, main.SAMPLE_WINDOW_COUNT,
    ] + [getattr(analysis, n, None) for n in _CONSTANTS])
    return hashlib.sha1(payload.encode()).hexdigest()[:10]


def _raise_walk_error(error):
    # A folder can be removed while os.walk traverses a large NAS library.
    # Ignore disappearance only; permission and I/O errors remain fatal.
    if isinstance(error, FileNotFoundError) or getattr(error, "errno", None) == 2:
        return
    raise error


def iter_audio_files(root):
    """Yield paths incrementally; never materialize the whole library in RAM."""
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False, onerror=_raise_walk_error):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith(SKIP_PREFIXES))
        for name in sorted(filenames):
            path = Path(dirpath) / name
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
        self._operation_lock = threading.Lock()
        self._pause = threading.Event()
        self._cancel = threading.Event()
        self._thread = None
        self._scan_id = None
        self._worker_count = configured_worker_count()
        self._eta_started = time.monotonic()
        self._eta_start_done = 0
        self._performance_names = (
            "inventory", "checkpoint_lookup", "metadata_lookup",
            "audio_analysis", "result_write", "checkpoint_write",
        )
        self._perf = {name: {"calls": 0, "total_ns": 0} for name in self._performance_names}
        self._perf_started_ns = None
        self._perf_finished_ns = None
        self._state = self._fresh("idle")
        saved = self.db.resumable_scan()
        if saved:
            self._scan_id = saved["id"]
            self._state = self._fresh(saved["state"])
            self._state.update(target=saved["target"], total=saved["total"] or 0,
                               done=saved["done"] or 0, analyzed=saved["analyzed"] or 0,
                               skipped=saved["skipped"] or 0, errors=saved["errors"] or 0,
                               removed=saved["removed"] or 0, started_at=saved["started_at"],
                               finished_at=saved["finished_at"], mode=saved.get("mode", "standard"))

    @staticmethod
    def _fresh(state):
        return {"state": state, "target": None, "total": 0, "done": 0, "analyzed": 0, "skipped": 0,
                "errors": 0, "removed": 0, "replayed": 0, "session_analyzed": 0, "session_done": 0, "current": None, "phase": None, "error": None,
                "started_at": None, "finished_at": None}

    def _reset_performance_unlocked(self):
        """Reset metrics while the caller holds self._lock."""
        self._perf = {
            name: {"calls": 0, "total_ns": 0}
            for name in self._performance_names
        }
        self._perf_started_ns = time.perf_counter_ns()
        self._perf_finished_ns = None

    def _measure(self, name, operation, *args, **kwargs):
        """Measure one operation without changing its return or exception semantics."""
        started_ns = time.perf_counter_ns()
        try:
            return operation(*args, **kwargs)
        finally:
            elapsed_ns = time.perf_counter_ns() - started_ns
            with self._lock:
                metric = self._perf[name]
                metric["calls"] += 1
                metric["total_ns"] += elapsed_ns

    def status(self):
        with self._lock:
            state = dict(self._state)
            started_ns = self._perf_started_ns
            now_ns = self._perf_finished_ns
            if now_ns is None and started_ns is not None:
                now_ns = time.perf_counter_ns()
            state["performance"] = {
                name: {
                    "calls": metric["calls"],
                    "total_ms": round(metric["total_ns"] / 1_000_000, 3),
                }
                for name, metric in self._perf.items()
            }
            state["performance"]["wall_clock_ms"] = (
                round(max(0, now_ns - started_ns) / 1_000_000, 3)
                if started_ns is not None and now_ns is not None else 0.0
            )
            session_elapsed = max(0.0, time.monotonic() - self._eta_started)
            # Replay-aware traversal advances the displayed progress, but can
            # be much cheaper than analysis. Use successful analyses for ETA so
            # checkpoint replay cannot make the remaining-work estimate optimistic.
            session_analyzed = max(0, int(state.get("session_analyzed", 0)))
            rate = session_analyzed / session_elapsed if session_elapsed >= 2.0 and session_analyzed else 0.0
            session_done = max(0, int(state.get("session_done", 0)))
            # Session traversal is only an estimate while actively scanning.
            # After a checkpoint failure, display durable progress only.
            completed = (max(0, int(state.get("done", 0)), session_done)
                         if state["state"] == "running" else max(0, int(state.get("done", 0))))
            state["percent"] = round(min(100.0, completed / state["total"] * 100), 1) if state["total"] else 0.0
            state["files_per_second"] = round(rate, 3) if rate > 0 else None
            remaining = max(0, state["total"] - completed)
            if state["state"] == "done" and remaining == 0 and state["total"]:
                state["eta_seconds"] = 0
            elif state["state"] == "running" and remaining and rate > 0.001:
                state["eta_seconds"] = max(1, int(remaining / rate))
            else:
                state["eta_seconds"] = None
            state["phase"] = state.get("phase") if state["state"] == "running" else None
            return state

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

    def _count_files(self, target, mode="standard"):
        count = 0
        for path in iter_audio_files(target):
            if mode == "lossless" and path.suffix.lower() not in LOSSLESS_EXT:
                continue
            count += 1
            if self._pause.is_set() or self._cancel.is_set():
                break
        return count

    def start(self, subpath=None, mode="standard"):
        with self._operation_lock:
            return self._start_locked(subpath, mode)

    def _start_locked(self, subpath=None, mode="standard"):
        if mode not in ("standard", "lossless"):
            raise ScanError("Unknown scan mode")
        target = self._resolve(subpath)
        with self._lock:
            if self._thread and self._thread.is_alive():
                raise ScanBusy("A scan is already running")
            if self.db.resumable_scan():
                raise ScanBusy("A paused or interrupted scan must be resumed first")
            scan_id = self.db.start_scan(str(target), 0, mode)
            self._scan_id = scan_id
            self._pause.clear()
            self._cancel.clear()
            self._state = self._fresh("running")
            self._state.update(target=str(target), total=0, started_at=now(), mode=mode)
            self._reset_performance_unlocked()
            self._eta_started = time.monotonic()
            self._eta_start_done = 0
            self._worker_count = configured_worker_count()
            self._thread = threading.Thread(
                target=self._run, args=(target, scan_id, mode, self._worker_count), daemon=True
            )
            self._thread.start()

    def resume(self):
        with self._operation_lock:
            return self._resume_locked()

    def auto_resume_interrupted(self):
        """Resume a scan abandoned by process/container shutdown, but never a user pause."""
        with self._operation_lock:
            saved = self.db.resumable_scan()
            if not saved or saved.get("state") != "interrupted":
                return False
            # A missing bind mount should not prevent the web application from starting.
            if not self.root.is_dir():
                return False
            try:
                # An empty mount can be a temporarily unavailable NAS share.
                # Do not let a zero-file scan complete and discard durable checkpoints.
                if next(iter_audio_files(self.root), None) is None:
                    return False
            except OSError:
                return False
            self._resume_locked()
            return True

    def _resume_locked(self):
        with self._lock:
            if self._thread and self._thread.is_alive():
                raise ScanBusy("A scan is already running")
            saved = self.db.resumable_scan()
            if not saved:
                raise ScanError("There is no paused or interrupted scan to resume")
            saved_target = Path(saved["target"])
            try:
                relative = saved_target.relative_to(self.root.resolve()) if saved_target != self.root.resolve() else None
            except ValueError as exc:
                raise ScanError("Saved scan target is outside the configured library") from exc
            target = self._resolve(str(relative) if relative is not None else None)
            scan_id = saved["id"]
            self._scan_id = scan_id
            self._pause.clear()
            self._cancel.clear()
            self._state = self._fresh("running")
            self._state.update(target=str(target), total=saved["total"] or 0, done=saved["done"] or 0,
                               analyzed=saved["analyzed"] or 0, skipped=saved["skipped"] or 0,
                               errors=saved["errors"] or 0, removed=saved["removed"] or 0,
                               started_at=saved["started_at"], mode=saved.get("mode", "standard"))
            self._reset_performance_unlocked()
            self._eta_started = time.monotonic()
            self._eta_start_done = int(saved["done"] or 0)
            self.db.resume_scan(scan_id)
            self._thread = threading.Thread(
                target=self._run,
                args=(target, scan_id, saved.get("mode", "standard"), self._worker_count),
                daemon=True,
            )
            self._thread.start()

    @contextmanager
    def retry_operation(self):
        """Reserve the scanner while retrying DB records outside a scan."""
        if not self._operation_lock.acquire(blocking=False):
            raise ScanBusy("A scan or retry operation is already starting")
        try:
            with self._lock:
                if self._state.get("state") == "running" or (self._thread and self._thread.is_alive()):
                    raise ScanBusy("Wait until the current scan has finished before retrying errors")
                if self.db.resumable_scan():
                    raise ScanBusy("Resume or finish the interrupted scan before retrying errors")
            yield
        finally:
            self._operation_lock.release()

    def pause(self):
        if self.status()["state"] == "running":
            self._pause.set()

    def cancel(self):
        self._cancel.set()
        self._pause.clear()

    def join(self, timeout=None):
        if self._thread:
            self._thread.join(timeout)

    def _run(self, target, scan_id, mode="standard", worker_count=1):
        version = self.version or analyzer_version()
        final = "done"
        iterated = 0
        pending_checkpoints = []
        worker_count = max(1, min(4, int(worker_count)))
        executor = ThreadPoolExecutor(
            max_workers=worker_count, thread_name_prefix="mp3check-analysis"
        )
        pending_analyses = {}
        completed_analyses = queue.Queue()
        # Completion counters track checkpointed paths; analyzed counts actual
        # successful save_result calls, even if the later checkpoint fails.
        durable_stats = {
            key: int(self.status().get(key, 0) or 0)
            for key in ("done", "skipped", "errors", "session_done")
        }

        class CheckpointFailure(RuntimeError):
            pass

        checkpoint_failed = False

        def flush_checkpoints(force=False):
            nonlocal checkpoint_failed
            if checkpoint_failed:
                return
            if pending_checkpoints and (force or len(pending_checkpoints) >= _CHECKPOINT_BATCH_SIZE):
                stats = self.status()
                try:
                    self._measure("checkpoint_write", self.db.checkpoint_scan_batch, scan_id, pending_checkpoints, stats)
                    durable_stats.update({key: int(stats.get(key, 0) or 0) for key in durable_stats})
                    pending_checkpoints.clear()
                except Exception as exc:
                    checkpoint_failed = True
                    pending_checkpoints.clear()
                    raise CheckpointFailure(_message(exc)) from exc
                durable_stats.update({key: int(stats.get(key, 0) or 0) for key in durable_stats})
                pending_checkpoints.clear()

        def checkpoint(path):
            if checkpoint_failed:
                return
            pending_checkpoints.append(path)
            flush_checkpoints()

        def finish_analysis(item):
            future, path, key, fd, st, item_version, already = item
            try:
                try:
                    result = future.result()
                    after_fd = os.fstat(fd)
                    after_path = path.lstat()
                    same_file = (after_path.st_dev, after_path.st_ino) == (st.st_dev, st.st_ino)
                    unchanged_fd = (
                        after_fd.st_size == st.st_size
                        and after_fd.st_mtime_ns == st.st_mtime_ns
                    )
                    if not same_file or not unchanged_fd:
                        self._measure("result_write", self.db.save_error,
                            key, st.st_size, st.st_mtime_ns, item_version,
                            "File changed during analysis; retry on next scan.", ANALYZER_REVISION,
                        )
                        self._inc("errors")
                    else:
                        # Only the scan coordinator writes results to SQLite.
                        self._measure(
                            "result_write", self.db.save_result,
                            key, st.st_size, st.st_mtime_ns, item_version, result, ANALYZER_REVISION,
                        )
                        self._inc("analyzed")
                        self._inc("session_analyzed")
                except FileNotFoundError as exc:
                    # A missing analyzer executable also raises FileNotFoundError.
                    # Only prune the indexed track when the input path is actually gone.
                    try:
                        current_stat = path.lstat()
                    except FileNotFoundError:
                        self.db.remove_missing_file(key)
                        if not already:
                            self._inc("skipped")
                            self._inc("done")
                        self._inc("session_done")
                        checkpoint(key)
                        return
                    self._measure("result_write", self.db.save_error,
                        key, current_stat.st_size, current_stat.st_mtime_ns,
                        item_version, _message(exc), ANALYZER_REVISION,
                    )
                    self._inc("errors")
                except Exception as exc:
                    self._measure("result_write", self.db.save_error,
                        key, st.st_size, st.st_mtime_ns, item_version,
                        _message(exc), ANALYZER_REVISION,
                    )
                    self._inc("errors")
                if not already:
                    self._inc("done")
                self._inc("session_done")
                checkpoint(key)
            finally:
                os.close(fd)

        def finish_next_analysis():
            # Futures enqueue themselves from their completion callback. This
            # lets the coordinator commit and checkpoint in completion order,
            # rather than blocking behind the oldest submitted (possibly slow)
            # file and leaving completed worker slots idle.
            future = completed_analyses.get()
            item = pending_analyses.pop(future)
            finish_analysis((future, *item))

        def drain_analyses():
            while pending_analyses:
                finish_next_analysis()

        try:
            # Count in the worker, not in the HTTP request, so the dashboard can
            # immediately expose pause/stop even for very large NAS libraries.
            total = self._measure("inventory", self._count_files, target, mode)
            self._set(total=total)
            self.db.update_scan_total(scan_id, total)
            if self._cancel.is_set():
                final = "cancelled"
            elif self._pause.is_set():
                final = "paused"
            for path in iter_audio_files(target) if final == "done" else ():
                if mode == "lossless" and path.suffix.lower() not in LOSSLESS_EXT:
                    continue
                # Check control signals before opening another file. In-flight
                # analyses are drained before the scan enters a paused/cancelled state.
                if self._cancel.is_set():
                    final = "cancelled"
                    break
                if self._pause.is_set():
                    final = "paused"
                    break
                iterated += 1
                key = str(path)
                already = self._measure("checkpoint_lookup", self.db.is_processed, scan_id, key)
                self._set(
                    current=str(path.relative_to(self.root.resolve()))
                    if self.root.resolve() in path.parents else path.name,
                    phase="Replaying saved checkpoints" if already else "Checking new or changed file",
                )
                if already:
                    self._inc("replayed")
                fd = None
                deferred_analysis = False
                try:
                    try:
                        fd = os.open(
                            path,
                            os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0),
                        )
                    except OSError as exc:
                        try:
                            entry_stat = path.lstat()
                        except FileNotFoundError:
                            self.db.remove_missing_file(key)
                            if not already:
                                self._inc("skipped")
                                self._inc("done")
                            self._inc("session_done")
                            checkpoint(key)
                            continue
                        if exc.errno == errno.ELOOP or not stat.S_ISREG(entry_stat.st_mode):
                            reason = (
                                "Skipped symbolic link; only regular files inside the library can be analyzed."
                                if exc.errno == errno.ELOOP
                                else "Skipped non-regular file; only regular audio files can be analyzed."
                            )
                            self._measure("result_write", self.db.save_error,
                                key, entry_stat.st_size, entry_stat.st_mtime_ns, version, reason, ANALYZER_REVISION,
                            )
                            self._inc("errors")
                            if not already:
                                self._inc("done")
                            self._inc("session_done")
                            checkpoint(key)
                            continue
                        raise

                    st = os.fstat(fd)
                    if not stat.S_ISREG(st.st_mode):
                        self._measure("result_write", self.db.save_error,
                            key, st.st_size, st.st_mtime_ns, version,
                            "Skipped non-regular file; only regular audio files can be analyzed.", ANALYZER_REVISION,
                        )
                        self._inc("errors")
                        if not already:
                            self._inc("done")
                        self._inc("session_done")
                        checkpoint(key)
                        continue
                    prev = self._measure("metadata_lookup", self.db.stamp, key)
                    if mode == "standard" and path.suffix.lower() in LOSSLESS_EXT:
                        unchanged = (prev and prev["size"] == st.st_size and prev["mtime_ns"] == st.st_mtime_ns
                                     and prev["analyzer_version"] == version and prev["error"] is None
                                     and prev["status"] != "not_analyzed")
                        if not unchanged:
                            self._measure("result_write", self.db.save_pending_lossless, key, st.st_size, st.st_mtime_ns, version)
                        if not already:
                            self._inc("skipped")
                    else:
                        unchanged = (prev and prev["size"] == st.st_size and prev["mtime_ns"] == st.st_mtime_ns
                                     and prev["analyzer_version"] == version and prev["error"] is None
                                     and prev["status"] != "not_analyzed")
                    if mode == "standard" and path.suffix.lower() in LOSSLESS_EXT:
                        self._set(phase="Indexing lossless file")
                    elif unchanged:
                        self._set(phase="Reusing unchanged result")
                        self._inc("skipped") if not already else None
                    else:
                        self._set(phase="Analyzing new or changed files")
                        analysis_path = (
                            f"/proc/{os.getpid()}/fd/{fd}"
                            if getattr(self.analyze_fn, "supports_open_fd", False)
                            else key
                        )
                        future = executor.submit(self._measure, "audio_analysis", self.analyze_fn, analysis_path)
                        pending_analyses[future] = (path, key, fd, st, version, already)
                        future.add_done_callback(completed_analyses.put)
                        # The descriptor stays open until the coordinator has
                        # collected the worker result and verified file identity.
                        fd = None
                        deferred_analysis = True
                        if len(pending_analyses) >= worker_count:
                            finish_next_analysis()

                except FileNotFoundError as exc:
                    # Distinguish a vanished input from a missing tool or other
                    # FileNotFoundError raised while the input still exists.
                    try:
                        current_stat = path.lstat()
                    except FileNotFoundError:
                        self.db.remove_missing_file(key)
                        if not already:
                            self._inc("skipped")
                            self._inc("done")
                        self._inc("session_done")
                        checkpoint(key)
                        continue
                    self._measure("result_write", self.db.save_error,
                        key, current_stat.st_size, current_stat.st_mtime_ns,
                        version, _message(exc), ANALYZER_REVISION,
                    )
                    self._inc("errors")
                except OSError as exc:
                    final = "error"
                    self._set(error=f"Could not safely open {key}: {_message(exc)}")
                    self._inc("errors")
                    break
                finally:
                    if fd is not None:
                        os.close(fd)
                if not deferred_analysis:
                    if not already:
                        self._inc("done")
                    self._inc("session_done")
                    checkpoint(key)
                if self._cancel.is_set():
                    final = "cancelled"
                    break
                if self._pause.is_set():
                    final = "paused"
                    break
            # Complete all in-flight analyses before final state transitions.
            drain_analyses()
            if final == "done":
                if self._cancel.is_set():
                    final = "cancelled"
                elif self._pause.is_set():
                    final = "paused"
            if final == "done":
                if target == self.root.resolve() and total > 0 and iterated == 0:
                    final = "error"
                    self._set(error="Library became empty during scanning; refusing to remove indexed records.")
                elif mode == "standard" and (total > 0 or target != self.root.resolve()):
                    # The missing-file reconciliation uses scan_progress as its
                    # authoritative seen set, so persist the final partial batch first.
                    flush_checkpoints(force=True)
                    self._set(removed=self.db.remove_missing_for_scan(scan_id, str(target)))
        except Exception as exc:
            final = "interrupted" if isinstance(exc, CheckpointFailure) else "error"
            if isinstance(exc, CheckpointFailure):
                self._set(**durable_stats)
            self._set(error=_message(exc))
        finally:
            drain_failed = False
            try:
                drain_analyses()
            except Exception as exc:
                # Once a checkpoint has failed, never finalize as terminal error:
                # that would delete scan_progress and make the scan non-resumable.
                final = "interrupted" if checkpoint_failed else "error"
                drain_failed = True
                self._set(error=_message(exc))
            # Wait until no worker can still be reading its descriptor, then
            # close descriptors for any queued items whose coordinator commit failed.
            executor.shutdown(wait=True)
            if drain_failed:
                while pending_analyses:
                    pending = pending_analyses.pop(next(iter(pending_analyses)))
                    try:
                        os.close(pending[2])
                    except OSError:
                        pass
            # Draining in-flight workers may increment counters after a failed
            # checkpoint. Those paths were intentionally not checkpointed.
            if checkpoint_failed:
                self._set(**durable_stats)
            try:
                flush_checkpoints(force=True)
            except Exception as exc:
                checkpoint_error = f"Could not save scan checkpoint: {_message(exc)}"
                existing_error = self.status().get("error")
                combined_error = f"{existing_error}; {checkpoint_error}" if existing_error else checkpoint_error
                self._set(error=combined_error)
                # Never persist uncheckpointed completion counters as durable progress.
                self._set(**durable_stats)
                # A failed cancel checkpoint must remain resumable; a successful
                # cancel remains terminal as before. User pauses remain pauses.
                if final != "paused":
                    final = "interrupted"
            try:
                self.db.finish_scan(scan_id, final, self.status())
            except Exception as exc:
                existing_error = self.status().get("error")
                detail = f"Could not finalize scan: {_message(exc)}"
                self._set(error=f"{existing_error}; {detail}" if existing_error else detail)
                self._set(**durable_stats)
                final = "interrupted"
                try:
                    self.db.interrupt_scan(scan_id, self.status())
                except Exception as recovery_exc:
                    self._set(error=f"{self.status()['error']}; could not persist recovery: {_message(recovery_exc)}")
            self._set(state=final, finished_at=now(), current=None)
            with self._lock:
                self._perf_finished_ns = time.perf_counter_ns()
