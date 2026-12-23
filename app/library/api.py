"""HTTP API for the library scanner (read-only with respect to the music files)."""
import csv
import io
import json
import re
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, HTTPException, Query, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from app.library.scanner import ANALYZER_REVISION, ScanBusy, ScanError, analyzer_version

EXPORT_FIELDS = ["path", "status", "reported_bitrate_kbps", "estimated_source_bitrate_kbps", "spectral_profile_kbps", "spectral_profile_confidence", "cutoff_hz",
                 "codec", "vbr", "sample_rate", "duration_s", "analyzed_at", "explanation", "error"]


class ScanRequest(BaseModel):
    path: str | None = None


class AlbumAcceptRequest(BaseModel):
    path: str
    decision: Literal["indeed_transcode", "not_a_transcode"]


class FolderTranscodesRequest(BaseModel):
    path: str


class FolderReviewRequest(BaseModel):
    path: str
    decision: Literal["indeed_transcode", "not_a_transcode"]
    direct_only: bool = False
    expected_count: int | None = Field(default=None, ge=0)


class FolderReviewUndoRequest(BaseModel):
    path: str
    decision: Literal["indeed_transcode", "not_a_transcode"]
    batch: str = Field(min_length=1, max_length=64)
    direct_only: bool = False


class ReviewDecisionRequest(BaseModel):
    decision: Literal["indeed_transcode", "not_a_transcode"]




def parse_eac_log(content: str):
    """Extract conservative, human-readable rip evidence from an EAC extraction log."""
    tracks = []
    current = None
    for line in content.splitlines():
        match = re.match(r"^\s*Track\s+(\d+)\s*$", line, re.IGNORECASE)
        if match:
            if current:
                tracks.append(current)
            current = {
                "track": int(match.group(1)),
                "accurate_rip": None,
                "accuraterip_confidence": None,
                "accuraterip_lookup": "not_reported",
                "copy_ok": False,
                "track_quality": None,
                "test_crc": None,
                "copy_crc": None,
                "crc_match": None,
            }
            continue
        if current is None:
            continue
        accurate = re.search(r"Accurately ripped\s*\(confidence\s+(\d+)\)", line, re.IGNORECASE)
        if accurate:
            current["accurate_rip"] = True
            current["accuraterip_confidence"] = int(accurate.group(1))
            current["accuraterip_lookup"] = "matched"
        unverified = re.search(r"Cannot be verified as accurate\s*\(confidence\s+(\d+)\)", line, re.IGNORECASE)
        if unverified:
            current["accurate_rip"] = False
            current["accuraterip_confidence"] = int(unverified.group(1))
            current["accuraterip_lookup"] = "not_verified"
        elif "not fully ripped for AccurateRip lookup" in line:
            current["accuraterip_lookup"] = "not_fully_looked_up"
        elif re.search(r"(?:not found|not present) in AccurateRip database", line, re.IGNORECASE):
            current["accurate_rip"] = False
            current["accuraterip_lookup"] = "not_found"
        if re.search(r"\bCopy OK\b", line, re.IGNORECASE):
            current["copy_ok"] = True
        quality = re.search(r"Track quality\s+(100(?:\.0)?|[0-9]{1,2}(?:\.[0-9]{1,2})?)\s*%", line, re.IGNORECASE)
        if quality:
            current["track_quality"] = float(quality.group(1))
        test_crc = re.search(r"Test CRC\s+([0-9A-F]{8})", line, re.IGNORECASE)
        if test_crc:
            current["test_crc"] = test_crc.group(1).upper()
        crc = re.search(r"Copy CRC\s+([0-9A-F]{8})", line, re.IGNORECASE)
        if crc:
            current["copy_crc"] = crc.group(1).upper()
        if current["test_crc"] and current["copy_crc"]:
            current["crc_match"] = current["test_crc"] == current["copy_crc"]
    if current:
        tracks.append(current)
    summary = {
        "track_count": len(tracks),
        "accurately_ripped": sum(x["accurate_rip"] is True for x in tracks),
        "not_fully_looked_up": sum(x["accuraterip_lookup"] == "not_fully_looked_up" for x in tracks),
        "not_verified": sum(x["accuraterip_lookup"] == "not_verified" for x in tracks),
        "not_found": sum(x["accuraterip_lookup"] == "not_found" for x in tracks),
        "copy_ok": sum(x["copy_ok"] for x in tracks),
        "track_quality_100": sum(x["track_quality"] == 100.0 for x in tracks),
        "matching_test_copy_crc": sum(x["crc_match"] is True for x in tracks),
        "no_errors_reported": "No errors occurred" in content,
        "tracks": tracks,
    }
    summary["interpretation"] = (
        "AccurateRip matches verify only the tracks with a reported confidence value. "
        "Tracks not fully looked up are unverified, not failed. Copy OK and track quality are EAC extraction results, "
        "not proof that the audio was never transcoded before the CD rip."
    )
    return summary

def _item(lib, row):
    p = Path(row["path"])
    try:
        rel = str(p.relative_to(lib.root.resolve()))
    except ValueError:
        rel = str(p)
    return {
        "id": row["id"], "path": rel, "status": row["status"],
        "reported_bitrate_kbps": row["reported_kbps"], "estimated_source_bitrate_kbps": row["estimated_kbps"],
        "spectral_profile_kbps": row["spectral_profile_kbps"],
        "spectral_profile_confidence": row["spectral_profile_confidence"],
        "cutoff_hz": row["cutoff_hz"], "codec": row["codec"],
        "vbr": None if row["vbr"] is None else bool(row["vbr"]),
        "sample_rate": row["sample_rate"], "duration_s": row["duration"],
        "analyzed_at": row["analyzed_at"], "error": row["error"], "review_accepted": bool(row["accepted"]), "review_decision": row["review_decision"], "analyzer_revision": row["analyzer_revision"], "compatibility_override": bool(row["compatibility_override"]), "automatic_low_bitrate_transcode": (
            str(row["codec"] or "").lower() == "mp3"
            and row["reported_kbps"] is not None
            and 0 < int(row["reported_kbps"]) < 320
            and row["status"] in ("consistent", "likely_transcoded", "inconclusive")
            and not bool(row["accepted"])
            and not bool(row["compatibility_override"])
        ), "outdated": row["status"] != "not_analyzed" and (row["analyzer_version"] is None or row["analyzer_version"] != (lib.manager.version or analyzer_version()) or row["analyzer_revision"] is None or row["analyzer_revision"] != ANALYZER_REVISION),
    }


def make_router(get_library):
    router = APIRouter(prefix="/api/library", tags=["library"])

    @router.get("")
    def overview():
        lib = get_library()
        return {"root": str(lib.root), "root_exists": lib.root.is_dir(), "counts": lib.db.counts(),
                "scan": lib.manager.status(), "last_scan": lib.db.last_scan()}

    @router.get("/reanalysis")
    def reanalysis_status(path: str | None = None):
        lib = get_library()
        version = lib.manager.version or analyzer_version()
        folder = None
        if path:
            try:
                folder = lib.manager._resolve(path)
            except (ScanError, OSError, ValueError) as exc:
                raise HTTPException(400, str(exc))
        return {"outdated": lib.db.outdated_count(version, revision=ANALYZER_REVISION),
                "folder_outdated": lib.db.outdated_count(version, str(folder), ANALYZER_REVISION) if folder else 0,
                "queue": lib.reanalysis.status()}

    @router.post("/reanalysis", status_code=202)
    def start_reanalysis(body: ScanRequest | None = None):
        lib = get_library()
        try:
            queue = lib.reanalysis.start(body.path if body else None)
        except ScanBusy as exc:
            raise HTTPException(409, str(exc))
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        return {"queue": queue, "outdated": lib.db.outdated_count(lib.manager.version or analyzer_version(), revision=ANALYZER_REVISION)}

    @router.post("/reanalysis/files/{file_id}", status_code=202)
    def reanalyse_file(file_id: int):
        if file_id < 1 or file_id > 9223372036854775807:
            raise HTTPException(404, "Unknown file id")
        lib = get_library()
        row = lib.db.get(file_id)
        if not row:
            raise HTTPException(404, "Unknown file id")
        version = lib.manager.version or analyzer_version()
        if (row["status"] == "not_analyzed" or (
                row["analyzer_version"] == version
                and row["analyzer_revision"] == ANALYZER_REVISION
        )):
            raise HTTPException(409, "File does not have an outdated analysis")
        try:
            queue = lib.reanalysis.start(file_id=file_id)
        except ScanBusy as exc:
            raise HTTPException(409, str(exc))
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        return {"queue": queue}

    @router.post("/reanalysis/pause")
    def pause_reanalysis():
        return get_library().reanalysis.pause()

    @router.post("/reanalysis/resume", status_code=202)
    def resume_reanalysis():
        try:
            return get_library().reanalysis.resume()
        except ScanBusy as exc:
            raise HTTPException(409, str(exc))
        except ValueError as exc:
            raise HTTPException(400, str(exc))

    @router.post("/reanalysis/stop")
    def stop_reanalysis():
        return get_library().reanalysis.cancel()

    @router.post("/scan", status_code=202)
    def start_scan(body: ScanRequest | None = None):
        try:
            get_library().manager.start(body.path if body else None)
        except ScanBusy as exc:
            raise HTTPException(409, str(exc))
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        return get_library().manager.status()

    @router.post("/scan/lossless", status_code=202)
    def start_lossless_scan(body: ScanRequest | None = None):
        try:
            get_library().manager.start(body.path if body else None, mode="lossless")
        except ScanBusy as exc:
            raise HTTPException(409, str(exc))
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        return get_library().manager.status()

    @router.post("/scan/pause")
    def pause_scan():
        get_library().manager.pause()
        return get_library().manager.status()

    @router.post("/scan/resume", status_code=202)
    def resume_scan():
        try:
            get_library().manager.resume()
        except ScanBusy as exc:
            raise HTTPException(409, str(exc))
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        return get_library().manager.status()

    @router.get("/scan")
    def scan_status():
        return get_library().manager.status()

    @router.get("/scan/errors")
    def scan_errors(limit: int = Query(100, ge=1, le=500), offset: int = Query(0, ge=0)):
        lib = get_library()
        rows, total = lib.db.list_files(status="error", sort="path", order="asc", limit=limit, offset=offset)
        return {"total": total, "limit": limit, "offset": offset, "items": [_item(lib, row) for row in rows]}


    def retry_one(file_id):
        lib = get_library()
        row = lib.db.get(file_id)
        if not row or row["status"] != "error":
            raise HTTPException(404, "No scan error found for this file")
        candidate = Path(row["path"])
        root = lib.root.resolve()
        try:
            resolved = candidate.resolve(strict=True)
            stat = resolved.stat()
        except (OSError, RuntimeError):
            raise HTTPException(404, "File no longer exists or cannot be accessed")
        if candidate.is_symlink() or root not in resolved.parents or not resolved.is_file():
            raise HTTPException(400, "File is outside the library or is not a regular file")
        try:
            result = lib.manager.analyze_fn(str(resolved))
            after = resolved.stat()
            if (after.st_size, after.st_mtime_ns) != (stat.st_size, stat.st_mtime_ns):
                raise RuntimeError("File changed during retry; no result was saved")
            lib.db.save_result(str(resolved), stat.st_size, stat.st_mtime_ns,
                               lib.manager.version or __import__("app.library.scanner", fromlist=["analyzer_version"]).analyzer_version(),
                               result, ANALYZER_REVISION)
            return {"id": file_id, "path": str(resolved.relative_to(root)), "success": True, "error": None}
        except Exception as exc:
            detail = getattr(exc, "detail", None)
            if isinstance(detail, str):
                message = detail[:2000]
            else:
                raw = str(exc)
                message = raw[:2000] if raw.startswith(("FFmpeg", "FFprobe", "Could not", "File changed during retry")) else f"Retry failed ({type(exc).__name__})"
            lib.db.save_error(str(resolved), stat.st_size, stat.st_mtime_ns,
                              lib.manager.version or analyzer_version(), message, ANALYZER_REVISION)
            # Keep detailed diagnostics in the server-side scan-error record.
            # Do not echo exception text in the retry response.
            return {"id": file_id, "path": str(resolved.relative_to(root)), "success": False,
                    "error": "Retry failed; see Scan errors for diagnostic details."}

    @router.post("/files/{file_id}/retry")
    def retry_file(file_id: int):
        lib = get_library()
        if file_id < 1 or file_id > 9223372036854775807:
            raise HTTPException(404, "Unknown file id")
        try:
            with lib.manager.retry_operation():
                return retry_one(file_id)
        except ScanBusy as exc:
            raise HTTPException(409, str(exc)) from None

    @router.post("/scan/retry-errors")
    def retry_all_errors(limit: int = Query(500, ge=1, le=500), after_id: int = Query(0, ge=0)):
        lib = get_library()
        try:
            with lib.manager.retry_operation():
                rows, remaining = lib.db.list_error_batch(after_id=after_id, limit=limit)
                results = []
                for row in rows:
                    try:
                        results.append(retry_one(row["id"]))
                    except HTTPException:
                        results.append({"id": row["id"], "path": _item(lib, row)["path"],
                                        "success": False,
                                        "error": "Retry failed; see Scan errors for diagnostic details."})
                next_after_id = rows[-1]["id"] if len(rows) == limit else None
                return {"attempted": len(results), "succeeded": sum(x["success"] for x in results),
                        "failed": sum(not x["success"] for x in results), "remaining": remaining,
                        "next_after_id": next_after_id, "limit": limit, "results": results}
        except ScanBusy as exc:
            raise HTTPException(409, str(exc)) from None

    @router.post("/scan/cancel")
    def cancel_scan():
        get_library().manager.cancel()
        return get_library().manager.status()

    @router.get("/folders")
    def folders(path: str = ""):
        lib = get_library()
        try:
            target = lib.manager._resolve(path)
        except (ValueError, OSError) as exc:
            raise HTTPException(400, str(exc))
        root = lib.root.resolve()
        relative = "" if target == root else target.relative_to(root).as_posix()
        prefix = str(target).rstrip("/") + "/"
        live_state = lib.manager.status().get("state", "idle")
        last_scan = lib.db.last_scan()
        scan_state = live_state if live_state in ("running", "paused", "interrupted") else (
            last_scan.get("state") if last_scan else live_state
        )
        target_relative = None
        if last_scan and last_scan.get("state") == "done" and last_scan.get("target"):
            try:
                target_path = Path(last_scan["target"]).resolve()
                target_relative = "" if target_path == root else target_path.relative_to(root).as_posix()
            except (OSError, ValueError):
                target_relative = None
        items = lib.db.folder_children(prefix, lib.manager.version or analyzer_version(), ANALYZER_REVISION)
        for item in items:
            item["path"] = "/".join(part for part in (relative, item["name"]) if part)
            covered = target_relative == "" or (
                target_relative is not None and
                (item["path"] == target_relative or item["path"].startswith(target_relative + "/"))
            )
            if item["suspect"] or item["confirmed_transcodes"]:
                item["assessment"] = "red"
            elif scan_state in ("running", "paused", "interrupted"):
                item["assessment"] = "orange"
            elif item.get("assessment_inconclusive", item["inconclusive"]) or item["error"] or item["unknown"] or not covered:
                item["assessment"] = "orange"
            elif scan_state == "done" and item["total"] and item["consistent"] == item["total"]:
                item["assessment"] = "green"
            else:
                item["assessment"] = "grey"
        return {"path": relative, "scan_state": scan_state, "items": items}

    @router.get("/albums")
    def albums(summary_only: bool = False):
        lib = get_library()
        items = []
        for album in lib.db.albums_needing_review(
            str(lib.root.resolve()), include_details=not summary_only
        ):
            try:
                album["path"] = Path(album["path"]).relative_to(lib.root.resolve()).as_posix()
                for key in ("suspicious_tracks", "validated_tracks", "confirmed_tracks"):
                    for track in album.get(key, []):
                        track["path"] = Path(track["path"]).relative_to(lib.root.resolve()).as_posix()
            except ValueError:
                continue
            items.append(album)
        return {"items": items, "total": len(items)}


    @router.get("/folders/eac-logs")
    def folder_eac_logs(path: str = Query(default="")):
        lib = get_library()
        try:
            target = lib.manager._resolve(path)
        except (ValueError, OSError) as exc:
            raise HTTPException(400, str(exc))
        if not target.is_dir():
            raise HTTPException(400, "Choose a folder inside the music library")
        logs = []
        for candidate in sorted(target.iterdir(), key=lambda p: p.name.casefold()):
            if not candidate.is_file() or candidate.suffix.lower() != ".log" or candidate.is_symlink():
                continue
            try:
                with candidate.open("rb") as stream:
                    raw = stream.read(2 * 1024 * 1024 + 1)
                if len(raw) > 2 * 1024 * 1024:
                    continue
                try:
                    content = raw.decode("utf-8-sig")
                except UnicodeDecodeError:
                    content = raw.decode("cp1252", errors="replace")
            except OSError:
                continue
            parsed = parse_eac_log(content)
            parsed["filename"] = candidate.name
            logs.append(parsed)
        return {"path": path, "logs": logs, "total": len(logs)}

    @router.post("/folders/accept-transcodes")
    def accept_folder_transcodes(body: FolderTranscodesRequest):
        lib = get_library()
        try:
            target = lib.manager._resolve(body.path)
        except (ValueError, OSError) as exc:
            raise HTTPException(400, str(exc))
        if not target.is_dir():
            raise HTTPException(400, "Choose a folder inside the music library")
        return {"accepted": lib.db.accept_folder_transcodes(str(target))}

    @router.get("/folders/review-preview")
    def folder_review_preview(path: str, direct_only: bool = False):
        lib = get_library()
        try:
            target = lib.manager._resolve(path)
        except (ValueError, OSError) as exc:
            raise HTTPException(400, str(exc))
        if target == lib.root.resolve() or not target.is_dir():
            raise HTTPException(400, "Choose a subfolder inside the music library")
        return {"path": path, "direct_only": direct_only,
                "count": lib.db.count_folder_review_candidates(str(target), direct_only=direct_only)}

    @router.post("/folders/review")
    def review_folder(body: FolderReviewRequest):
        lib = get_library()
        try:
            target = lib.manager._resolve(body.path)
        except (ValueError, OSError) as exc:
            raise HTTPException(400, str(exc))
        if target == lib.root.resolve() or not target.is_dir():
            raise HTTPException(400, "Choose a subfolder inside the music library; bulk review of the entire library is disabled")
        try:
            accepted, batch = lib.db.review_folder_unreviewed(
                str(target), body.decision, direct_only=body.direct_only,
                return_batch=True, expected_count=body.expected_count)
        except ValueError as exc:
            raise HTTPException(409, str(exc))
        return {"accepted": accepted, "decision": body.decision, "batch": batch}

    @router.post("/folders/review/undo")
    def undo_folder_review(body: FolderReviewUndoRequest):
        lib = get_library()
        try:
            target = lib.manager._resolve(body.path)
        except (ValueError, OSError) as exc:
            raise HTTPException(400, str(exc))
        if target == lib.root.resolve() or not target.is_dir():
            raise HTTPException(400, "Choose a subfolder inside the music library")
        return {"restored": lib.db.undo_folder_review(
            str(target), body.decision, body.batch, direct_only=body.direct_only)}

    @router.post("/albums/accept")
    def accept_album(body: AlbumAcceptRequest):
        lib = get_library()
        try: target = lib.manager._resolve(body.path)
        except (ValueError, OSError) as exc: raise HTTPException(400, str(exc))
        if target == lib.root.resolve() or not target.is_dir(): raise HTTPException(400, "Choose an album folder inside the music library")
        accepted, _batch = lib.db.review_folder_unreviewed(
            str(target), body.decision, direct_only=True, return_batch=True
        )
        return {"accepted": accepted, "decision": body.decision}

    @router.post("/files/{file_id}/accept")
    def accept_file(file_id: int, body: ReviewDecisionRequest):
        if file_id < 1 or file_id > 9223372036854775807: raise HTTPException(404, "Unknown file id")
        if not get_library().db.accept_file(file_id, body.decision): raise HTTPException(409, "Only likely-transcoded or inconclusive files can be reviewed")
        return {"accepted": True, "decision": body.decision}

    @router.delete("/files/{file_id}/review")
    def reset_file_review(file_id: int):
        if file_id < 1 or file_id > 9223372036854775807 or not get_library().db.reset_review(file_id): raise HTTPException(404, "Unknown file id")
        return {"accepted": False}
    @router.get("/reviews/transcodes")
    def verified_transcodes(limit: int = Query(50, ge=1, le=10000), offset: int = Query(0, ge=0)):
        lib = get_library()
        rows, total = lib.db.list_verified_transcodes(limit, offset)
        return {"total": total, "limit": limit, "offset": offset, "items": [_item(lib, row) for row in rows]}

    @router.get("/files")
    def files(status: str | None = None, q: str | None = None, path: str | None = None, review_decision: Literal["indeed_transcode", "not_a_transcode", "reviewed", "unreviewed"] | None = None, sort: Literal["path", "status", "reported_kbps", "estimated_kbps", "cutoff_hz", "analyzed_at", "duration", "suspicion"] = "path", order: Literal["asc", "desc"] = "asc",
              limit: int = Query(100, ge=1, le=1000), offset: int = Query(0, ge=0), exclude_review_queue: bool = False, transcodes_only: bool = False):
        lib = get_library()
        prefix = None
        # An empty path represents the library root, not a literal folder prefix.
        # Treat whitespace-only values the same way so clients can safely send path="".
        if path is not None and path.strip():
            try:
                # Preserve the original subpath: leading/trailing whitespace can
                # be part of a valid directory name.
                target = lib.manager._resolve(path)
            except (ValueError, OSError) as exc:
                raise HTTPException(400, str(exc))
            # Every path spelling that resolves to the library root (including
            # "." and absolute-root forms) means no file prefix filter.
            if target != lib.root.resolve():
                prefix = str(target).rstrip("/") + "/"
        rows, total = lib.db.list_files(status, q, sort, order, limit, offset, prefix=prefix, exclude_review_queue=exclude_review_queue, review_decision=review_decision, transcodes_only=transcodes_only)
        return {"total": total, "limit": limit, "offset": offset, "items": [_item(lib, r) for r in rows]}

    @router.get("/files/{file_id}")
    def file_detail(file_id: int):
        if file_id < 1 or file_id > 9223372036854775807:
            raise HTTPException(404, "Unknown file id")
        lib = get_library()
        row = lib.db.get(file_id)
        if not row:
            raise HTTPException(404, "Unknown file id")
        result = json.loads(row["result_json"]) if row["result_json"] else None
        return {**_item(lib, row), "result": result}

    @router.get("/files/{file_id}/spectrogram.png")
    def spectrogram(file_id: int):
        if file_id < 1 or file_id > 9223372036854775807:
            raise HTTPException(404, "Unknown file id")
        lib = get_library()
        row = lib.db.get(file_id)
        if not row:
            raise HTTPException(404, "Unknown file id")
        candidate = Path(row["path"])
        root = lib.root.resolve()
        try:
            resolved = candidate.resolve(strict=True)
        except (OSError, RuntimeError):
            raise HTTPException(404, "File no longer exists")
        if candidate.is_symlink() or root not in resolved.parents or not resolved.is_file():
            raise HTTPException(404, "File is outside the library or no longer available")
        return Response(lib.spectrogram_fn(str(resolved)), media_type="image/png")

    def _export_rows(status, q, sort, order):
        lib = get_library()
        offset = 0
        while True:
            rows, _ = lib.db.list_files(status, q, sort, order, 500, offset, with_result=True)
            if not rows:
                break
            for r in rows:
                item = _item(lib, r)
                detail = json.loads(r["result_json"]) if r["result_json"] else {}
                yield {**{k: item.get(k) for k in EXPORT_FIELDS if k != "explanation"},
                       "explanation": detail.get("explanation"), "findings": detail.get("findings")}
            offset += len(rows)

    Sort = Literal["path", "status", "reported_kbps", "estimated_kbps", "cutoff_hz", "analyzed_at", "duration", "suspicion"]
    Order = Literal["asc", "desc"]

    @router.get("/export.json")
    def export_json(status: str | None = None, q: str | None = None, sort: Sort = "path", order: Order = "asc"):
        def generate():
            yield "["
            first = True
            for row in _export_rows(status, q, sort, order):
                if not first:
                    yield ","
                yield json.dumps(row, ensure_ascii=False)
                first = False
            yield "]"
        return StreamingResponse(generate(), media_type="application/json",
                                 headers={"Content-Disposition": "attachment; filename=mp3check-library.json"})

    @router.get("/export.csv")
    def export_csv(status: str | None = None, q: str | None = None, sort: Sort = "path", order: Order = "asc"):
        def generate():
            buf = io.StringIO()
            writer = csv.DictWriter(buf, fieldnames=EXPORT_FIELDS, extrasaction="ignore")
            writer.writeheader()
            yield buf.getvalue()
            buf.seek(0)
            buf.truncate(0)
            for row in _export_rows(status, q, sort, order):
                # Prevent spreadsheet formula execution from filesystem-controlled text.
                safe = {
                    key: ("'" + value if isinstance(value, str)
                          and value.lstrip(" \t\r\n")[:1] in ("=", "+", "-", "@") else value)
                    for key, value in row.items()
                }
                writer.writerow(safe)
                yield buf.getvalue()
                buf.seek(0)
                buf.truncate(0)
        return StreamingResponse(generate(), media_type="text/csv",
                                 headers={"Content-Disposition": "attachment; filename=mp3check-library.csv"})

    return router
