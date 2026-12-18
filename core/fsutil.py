"""Utilitários de arquivo seguros para o estado local (fila, "visto", etc.)."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path


def atomic_write_text(path: Path | str, text: str, encoding: str = "utf-8") -> None:
    """Grava ``text`` em ``path`` sem deixar o arquivo pela metade.

    Escreve em um arquivo temporário na MESMA pasta e troca por ``os.replace``
    (atômico). Uma queda no meio da gravação mantém o arquivo antigo íntegro,
    em vez de truncar a fila/estado.
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=target.name + ".", suffix=".tmp", dir=target.parent)
    try:
        with os.fdopen(fd, "w", encoding=encoding, newline="") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, target)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise
