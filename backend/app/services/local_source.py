"""Lecture bornée du code d'une application depuis un dossier local, sans l'exécuter.

Seuls les dossiers situés sous une racine déclarée dans LOCAL_SOURCE_ROOTS sont
acceptés : l'API étant ouverte en CORS, une page web tierce ne doit pas pouvoir
faire lire un dossier arbitraire de la machine.
"""
import os
from pathlib import Path

from .code_source import EXCLUDED_PARTS, MAX_FILE_BYTES, CodeSource, SourceError, rank_paths

MAX_SCANNED_FILES = 20_000


class LocalSourceError(SourceError):
    pass


def allowed_roots(setting) -> list[Path]:
    roots = []
    for item in (setting or "").split(os.pathsep):
        item = item.strip().strip('"')
        if item:
            try:
                roots.append(Path(item).expanduser().resolve(strict=True))
            except OSError:
                continue
    return roots


def local_directory(path, roots) -> str:
    """Valide un dossier de code local et retourne son chemin absolu résolu."""
    if not isinstance(path, str) or not path.strip():
        raise LocalSourceError("Chemin de dossier local invalide.")
    if not roots:
        raise LocalSourceError(
            "Lecture locale désactivée : déclarez le dossier parent autorisé dans LOCAL_SOURCE_ROOTS "
            "(backend/.env), puis redémarrez Flask."
        )
    candidate = Path(path.strip().strip('"')).expanduser()
    if not candidate.is_absolute():
        raise LocalSourceError("Indiquez le chemin absolu du dossier, par exemple D:\\sites\\boutique.")
    try:
        resolved = candidate.resolve(strict=True)
    except OSError as exc:
        raise LocalSourceError("Dossier local introuvable.") from exc
    if not resolved.is_dir():
        raise LocalSourceError("Le chemin indiqué n’est pas un dossier.")
    if not any(resolved == root or resolved.is_relative_to(root) for root in roots):
        raise LocalSourceError("Ce dossier n’est pas sous une racine autorisée par LOCAL_SOURCE_ROOTS.")
    return str(resolved)


def _scan(root: Path):
    scanned = 0
    for current, dirs, files in os.walk(root, followlinks=False):
        dirs[:] = [
            name for name in dirs
            if not name.startswith(".") and name.lower() not in EXCLUDED_PARTS
            and not os.path.islink(os.path.join(current, name))
        ]
        for name in files:
            full = os.path.join(current, name)
            scanned += 1
            if scanned > MAX_SCANNED_FILES:
                return
            if os.path.islink(full):
                continue
            try:
                size = os.path.getsize(full)
            except OSError:
                continue
            yield Path(full).relative_to(root).as_posix(), size


class LocalSource(CodeSource):
    kind = "local"
    map_file_limit = 150  # lecture disque : la carte peut couvrir davantage de fichiers

    def __init__(self, path, objective="", roots=()):
        self.root = Path(local_directory(path, roots))
        paths = rank_paths(_scan(self.root), objective)
        if not paths:
            raise LocalSourceError("Aucun fichier source lisible trouvé dans le dossier local.")
        super().__init__(paths)

    def metadata(self):
        return {"kind": "local", "path": str(self.root)}

    def _load(self, path):
        full = (self.root / path).resolve()
        if not full.is_relative_to(self.root) or not full.is_file():
            raise LocalSourceError(f"Fichier local inaccessible : {path}")
        if full.stat().st_size > MAX_FILE_BYTES:
            raise LocalSourceError(f"Fichier local trop volumineux : {path}")
        return full.read_text(encoding="utf-8", errors="replace")
