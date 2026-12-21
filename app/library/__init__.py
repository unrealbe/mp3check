from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from app.library.database import Database
from app.library.scanner import ScanManager, analyzer_version
from app.library.reanalysis import ReanalysisManager


@dataclass
class Library:
    db: Database
    manager: ScanManager
    reanalysis: ReanalysisManager
    root: Path
    spectrogram_fn: Callable[[str], bytes]


def build_library(root, db_path, analyze_fn, spectrogram_fn, version=None):
    db = Database(db_path)
    manager = ScanManager(db, analyze_fn, root, version)
    reanalysis = ReanalysisManager(db, manager, root, analyze_fn, lambda: manager.version or analyzer_version())
    return Library(db, manager, reanalysis, Path(root), spectrogram_fn)
