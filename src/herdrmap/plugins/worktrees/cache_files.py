from __future__ import annotations

import json
import tempfile
from pathlib import Path

from herdrmap.utils.logging import initialise_logger

logger = initialise_logger(__name__)


def write_json_atomically(path: Path, document: object) -> None:
    # Writes a unique temporary file next to `path` and renames it over `path`, so a reader
    # (or another herdrmap writing at the same time) never sees half a file. A failure only
    # logs, and the temporary file is removed.
    temporary: Path | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", dir=path.parent, prefix=f".{path.name}.", delete=False
        ) as handle:
            temporary = Path(handle.name)
            handle.write(json.dumps(document))
        temporary.replace(path)
    except OSError as e:
        logger.warning(f"cache {path} could not be written: {e}")
        if temporary is not None:
            temporary.unlink(missing_ok=True)
