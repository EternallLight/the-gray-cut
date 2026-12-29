import os
import sys
from collections.abc import Iterable, Mapping
from pathlib import Path
from unicodedata import normalize

from .models import Asset


_DARWIN_PC_CASE_SENSITIVE = 11


def _same_vacant_path(out: Path, source: Path) -> bool:
    if (sys.platform != "darwin"
            or normalize("NFD", str(out)).casefold() != normalize("NFD", str(source)).casefold()
            or source.exists()):
        return False
    for parent, source_parent in zip(out.parents, source.parents):
        if parent.is_dir() and source_parent.is_dir():
            return parent.samefile(source_parent) and os.pathconf(parent, _DARWIN_PC_CASE_SENSITIVE) == 0
    return False


def validate_export_paths(paths: Iterable[str | Path], assets: Mapping[str, Asset]) -> None:
    for path in paths:
        out = Path(path).resolve()
        exists = out.exists()
        for asset in assets.values():
            source = Path(asset.path).resolve()
            if (out == source or (exists and source.exists() and out.samefile(source))
                    or (not exists and _same_vacant_path(out, source))):
                raise ValueError("Export path must differ from every source file")
