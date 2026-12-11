from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from app.library.database import Database
from app.library.scanner import ScanManager


@dataclass
class Library:
    db: Database
    manager: ScanManager
    root: Path
    spectrogram_fn: Callable[[str], bytes]


def build_library(root, db_path, analyze_fn, spectrogram_fn, version=None):
    db = Database(db_path)
    return Library(db, ScanManager(db, analyze_fn, root, version), Path(root), spectrogram_fn)
