"""Validacao basica de arquivos e escrita atomica para a coleta continua."""
from __future__ import annotations

import os
import re
from contextlib import contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile

from diarios_oficiais.config import PROJECT_ROOT


def pdf_valido(path: Path) -> bool:
    """Rejeita HTML e transferencias sem marcador de fim; nao valida toda a estrutura."""
    try:
        with path.open("rb") as arquivo:
            if arquivo.read(5) != b"%PDF-":
                return False
            arquivo.seek(max(0, path.stat().st_size - 65536))
            return b"%%EOF" in arquivo.read()
    except OSError:
        return False


def texto_markdown_valido(texto: str) -> bool:
    if texto.lstrip("\ufeff \r\n\t").startswith("version https://git-lfs.github.com/spec/v1"):
        return False
    texto = re.sub(r"<!--.*?-->", "", texto, flags=re.S)
    texto = re.sub(r"(?im)^\s*#+\s*p[aá]gina\s+\d+\s*$", "", texto)
    return bool(re.search(r"\w", texto))


def markdown_valido(path: Path, marcador: str | None = None) -> bool:
    try:
        texto = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return False
    return texto_markdown_valido(texto) and (marcador is None or marcador in texto)


def gravar_markdown_atomico(path: Path, texto: str) -> None:
    if not texto_markdown_valido(texto):
        raise RuntimeError(f"Markdown sem conteudo util: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    temporario = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n",
                                dir=path.parent, prefix=path.name + ".", suffix=".part",
                                delete=False) as arquivo:
            temporario = Path(arquivo.name)
            arquivo.write(texto)
        os.replace(temporario, path)
    finally:
        if temporario is not None:
            temporario.unlink(missing_ok=True)


@contextmanager
def instancia_unica(nome: str):
    """Impede duas instancias do mesmo worker no mesmo checkout."""
    path = PROJECT_ROOT / ".cache" / f"{nome}.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as arquivo:
        if path.stat().st_size == 0:
            arquivo.write(b"\0")
            arquivo.flush()
        arquivo.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(arquivo.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(arquivo.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise RuntimeError(f"Outra instancia de {nome} ja esta em execucao") from exc
        yield
