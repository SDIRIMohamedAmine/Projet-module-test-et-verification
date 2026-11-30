"""Read a bounded selection of public GitHub source files without executing them."""
import re
from urllib.parse import quote, urlsplit

import requests

from .code_source import CodeSource, SourceError, rank_paths


class RepositoryError(SourceError):
    pass


def public_repository(url):
    """Return the canonical URL for a public-repository candidate."""
    try:
        parts = urlsplit(url.strip())
    except ValueError as exc:
        raise RepositoryError("URL GitHub invalide.") from exc
    match = re.fullmatch(r"/([A-Za-z0-9-]{1,39})/([A-Za-z0-9_.-]{1,100})/?", parts.path)
    if parts.scheme != "https" or parts.netloc.lower() != "github.com" or not match or parts.query or parts.fragment:
        raise RepositoryError("Utilisez une URL de dépôt GitHub du type https://github.com/organisation/projet.")
    owner, repo = match.groups()
    repo = repo.removesuffix(".git")
    if repo in {"", ".", ".."}:
        raise RepositoryError("Nom de dépôt GitHub invalide.")
    return f"https://github.com/{owner}/{repo}"


def _get(url):
    try:
        response = requests.get(url, timeout=(4, 8), allow_redirects=False)
    except requests.RequestException as exc:
        raise RepositoryError("GitHub est inaccessible pour le moment.") from exc
    if response.status_code == 404:
        raise RepositoryError("Dépôt public, révision ou fichier GitHub introuvable.")
    if response.status_code in {403, 429}:
        raise RepositoryError("GitHub a limité les requêtes. Réessayez plus tard.")
    if response.status_code != 200:
        raise RepositoryError(f"Lecture GitHub impossible (HTTP {response.status_code}).")
    return response


def _json(url):
    try:
        return _get(url).json()
    except requests.exceptions.JSONDecodeError as exc:
        raise RepositoryError("GitHub a retourné une réponse illisible.") from exc


def index_public_source(url, objective="", revision=None):
    url = public_repository(url)
    slug = url.removeprefix("https://github.com/")
    api = f"https://api.github.com/repos/{slug}"
    if revision is None:
        metadata = _json(api)
        if metadata.get("private") is not False or not metadata.get("default_branch"):
            raise RepositoryError("Seuls les dépôts GitHub publics sont pris en charge.")
        branch = quote(metadata["default_branch"], safe="")
        commit = _json(f"{api}/commits/{branch}")
        revision = commit.get("sha")
    else:
        if not isinstance(revision, str) or not re.fullmatch(r"[0-9a-f]{40}", revision):
            raise RepositoryError("Révision GitHub invalide.")
        commit = _json(f"{api}/commits/{revision}")
    if not isinstance(revision, str) or not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise RepositoryError("Révision GitHub invalide.")
    tree_sha = (commit.get("commit") or {}).get("tree", {}).get("sha")
    if not isinstance(tree_sha, str) or not re.fullmatch(r"[0-9a-f]{40}", tree_sha):
        raise RepositoryError("Arbre GitHub introuvable pour la révision.")

    tree = _json(f"{api}/git/trees/{tree_sha}?recursive=1").get("tree", [])
    paths = rank_paths(
        (
            (entry.get("path", ""), entry.get("size", 0))
            for entry in tree
            if entry.get("type") == "blob" and entry.get("mode") != "120000"
        ),
        objective,
    )
    if not paths:
        raise RepositoryError("Aucun fichier source lisible trouvé dans le dépôt public.")
    return {"url": url, "revision": revision}, paths


class GitHubSource(CodeSource):
    kind = "github"
    map_file_limit = 40  # chaque fichier de la carte coûte une requête HTTP

    def __init__(self, url, objective="", revision=None):
        metadata, paths = index_public_source(url, objective, revision)
        super().__init__(paths)
        self.url, self.revision = metadata["url"], metadata["revision"]

    def metadata(self):
        return {"kind": "github", "url": self.url, "revision": self.revision}

    def _load(self, path):
        slug = self.url.removeprefix("https://github.com/")
        return _get(f"https://raw.githubusercontent.com/{slug}/{self.revision}/{quote(path, safe='/')}").text
