"""Lecture bornée du code source d'une application cible, sans jamais l'exécuter.

Fournit le classement des fichiers, la lecture de plages masquées et une « carte »
statique (routes, champs, boutons, messages) commune aux dépôts GitHub et aux
dossiers locaux.
"""
import re
from pathlib import PurePosixPath

MAX_FILE_BYTES = 100_000
SOURCE_EXTENSIONS = {
    ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".vue", ".svelte", ".astro", ".html", ".htm",
    ".json", ".py", ".rb", ".php", ".erb", ".jinja", ".jinja2", ".j2", ".twig", ".hbs", ".ejs",
    ".cshtml", ".razor",
}
EXCLUDED_PARTS = {
    "node_modules", "vendor", "dist", "build", "coverage", "fixtures", "migrations", "test", "tests",
    "__tests__", "__pycache__", "venv", "site-packages", "target", "out",
}
SENSITIVE = re.compile(
    r"""(?:secret|password|passwd|token|api[_-]?key|private[_-]?key|credential)[\w-]*["']?\s*[:=]\s*["'`]|"""
    r"gh[pousr]_[A-Za-z0-9]{20,}|gsk_[A-Za-z0-9]{20,}|sk-[A-Za-z0-9_-]{20,}|BEGIN .{0,20}PRIVATE KEY", re.I,
)
SOURCE_SYMBOL = re.compile(
    r"\b(?:function|class)\s+([A-Za-z_$][\w$]*)|"
    r"\b(?:const|let)\s+([A-Za-z_$][\w$]*)\s*=\s*(?:async\s+)?(?:\([^)]*\)|\w+)\s*=>"
)
STOP_WORDS = {"avec", "pour", "dans", "puis", "ouvre", "vérifie", "vérifier", "page", "cette", "les", "des"}


class SourceError(ValueError):
    pass


def objective_words(objective):
    return set(re.findall(r"[a-z0-9]{4,}", (objective or "").lower())) - STOP_WORDS


def source_rank(path, words):
    """Rang de pertinence d'un fichier, ou None s'il ne doit jamais être lu."""
    item = PurePosixPath(path)
    parts = {part.lower() for part in item.parts}
    suffix = item.suffix.lower()
    if (
        suffix not in SOURCE_EXTENSIONS
        or EXCLUDED_PARTS & parts
        or any(part.startswith(".") for part in item.parts)
        or re.search(r"secret|credential|lock|\.min\.|\.d\.ts$|(?:^|[.-])env(?:[.-]|$)", item.name, re.I)
        or re.search(r"\.(?:test|spec|stories)\.", item.name, re.I)
    ):
        return None
    lower = path.lower()
    locale = bool(parts & {"i18n", "locales", "translations", "lang"})
    if suffix == ".json" and not locale:
        return None
    rank = 8 * sum(word in lower for word in words)
    if re.search(r"(^|/)(app|main|server|routes?|router|urls|index|views|page|layout)\.[a-z0-9]+$", lower):
        rank += 7
    if parts & {"pages", "components", "views", "templates", "routes", "app", "screens", "controllers"}:
        rank += 4
    if re.search(r"login|auth|signin|register|signup|cart|checkout|profile|account|admin|form", lower):
        rank += 3
    if locale:
        rank += 5 if item.stem.lower() in {"fr", "en"} else 1
    return rank


def rank_paths(entries, objective):
    """entries: itérable de (chemin posix, taille). Retourne les chemins classés."""
    words = objective_words(objective)
    ranked = []
    for path, size in entries:
        if not 0 < size <= MAX_FILE_BYTES:
            continue
        rank = source_rank(path, words)
        if rank is not None:
            ranked.append((-rank, path.count("/"), path))
    return [path for _, _, path in sorted(ranked)]


class CodeSource:
    """Source de code lisible. Les sous-classes fournissent paths, _load() et metadata()."""

    kind = ""
    map_file_limit = 40

    def __init__(self, paths):
        self.paths = paths
        self.allowed = set(paths)
        self._cache = {}

    def metadata(self) -> dict:
        raise NotImplementedError

    def _load(self, path) -> str:
        raise NotImplementedError

    def lines(self, path):
        if path not in self.allowed:
            raise SourceError(f"Fichier non autorisé : {path}")
        if path not in self._cache:
            self._cache[path] = self._load(path).splitlines()
        return self._cache[path]


def _masked(line):
    return "[masqué]" if SENSITIVE.search(line) else line[:500]


def read_chunk(source, path, start, budget, max_lines=200):
    """Lit une plage de lignes masquées à partir de start, dans la limite de budget octets."""
    lines = source.lines(path)
    code = []
    for number, line in enumerate(lines[start - 1:start - 1 + max_lines], start):
        item = f"{number}: {_masked(line)}"
        size = len(item.encode("utf-8")) + 1
        if size > budget:
            break
        code.append(item)
        budget -= size
    if not code:
        return None
    outline = []
    if start == 1:
        for number, line in enumerate(lines, 1):
            match = SOURCE_SYMBOL.search(line)
            if match and not SENSITIVE.search(line):
                outline.append({"line": number, "name": match[1] or match[2]})
                if len(outline) == 15:
                    break
    return {"path": path, "start": start, "end": start + len(code) - 1,
            "total_lines": len(lines), "outline": outline, "code": "\n".join(code)}


# --- Carte statique du code -------------------------------------------------

_ATTR = re.compile(r"""([:@]?[A-Za-z][\w:-]*)\s*=\s*(?:"([^"]*)"|'([^']*)'|\{\s*["'`]([^"'`]*)["'`]\s*\})""")
_KEPT_ATTRS = ("type", "name", "id", "placeholder", "aria-label", "data-testid", "data-test", "role",
               "action", "method", "value", "for", "href")
_TEXT = r"([^<>{}\n]{2,80}?)"
_MAP_PATTERNS = [
    ("route", re.compile(r"""@\w+\.(?:route|get|post|put|patch|delete)\(\s*["']([^"']+)["']([^)\n]*)""")),
    ("route", re.compile(r"""\b(?:app|router|server|api)\.(get|post|put|patch|delete|all)\(\s*["'`](/[^"'`]*)""")),
    ("route", re.compile(r"""\bpath\s*[:=]\s*\{?\s*["'`](/?[\w\-/:.*\[\]]*)["'`]""")),
    ("route", re.compile(r"""\b(?:re_)?path\(\s*r?["']([^"']*)["']""")),
    ("route", re.compile(r"""Route::(get|post|put|patch|delete|any)\(\s*["']([^"']+)""")),
    ("lien", re.compile(r"""\b(?:href|to)\s*=\s*\{?\s*["'`](/[^"'`\s{}]*)""")),
    ("navigation", re.compile(
        r"""\b(?:navigate|redirect|push|replace|url_for|location\.(?:href|assign))\s*(?:\(|=)\s*["'`]([^"'`\n]{1,120})""")),
    ("champ", re.compile(r"""<(input|textarea|select)\b([^>]*)>""", re.S)),
    ("bouton", re.compile(r"""<(?:button|Button)\b([^>]*)>\s*""" + _TEXT + r"""\s*<""", re.S)),
    ("formulaire", re.compile(r"""<form\b([^>]*)>""", re.S)),
    ("libellé", re.compile(r"""<label\b[^>]*>\s*""" + _TEXT + r"""\s*<""", re.S)),
    ("titre", re.compile(r"""<(h[1-3]|title)\b[^>]*>\s*""" + _TEXT + r"""\s*<""", re.S)),
    ("testid", re.compile(r"""data-test(?:id)?\s*=\s*["']([^"']+)""")),
    ("message", re.compile(
        r"""\b(?:flash|toast(?:\.\w+)?|alert|setError|setMessage|setNotice|message\.\w+|notify|abort)\(\s*(?:\d+\s*,\s*)?["'`]([^"'`\n]{3,120})""")),
]

_PRIORITY = {kind: index for index, kind in enumerate(
    ("route", "champ", "bouton", "formulaire", "message", "testid", "libellé", "titre", "navigation", "lien")
)}


def _attrs(blob):
    found = {}
    for match in _ATTR.finditer(blob or ""):
        name = match[1].lstrip(":@").lower()
        value = next((group for group in match.groups()[1:] if group is not None), "")
        if name in _KEPT_ATTRS and value and name not in found:
            found[name] = value[:80]
    return " ".join(f'{key}="{value}"' for key, value in found.items())


def _describe(kind, match):
    groups = match.groups()
    if kind == "route":
        if match.re.pattern.startswith("@"):
            methods = re.search(r"methods\s*=\s*\[([^\]]*)\]", groups[1] or "")
            verb = match.group(0).split(".", 1)[1].split("(", 1)[0]
            verb = ("/".join(re.findall(r"\w+", methods[1])) if methods else
                    "GET" if verb == "route" else verb).upper()
            return f"{verb} {groups[0]}"
        if len(groups) == 2:
            return f"{groups[0].upper()} {groups[1]}"
        return groups[0]
    if kind == "champ":
        return f"<{groups[0]} {_attrs(groups[1])}>".replace(" >", ">")
    if kind == "bouton":
        attrs = _attrs(groups[0])
        return f"«{groups[1].strip()}»" + (f" {attrs}" if attrs else "")
    if kind == "formulaire":
        return _attrs(groups[0]) or "<form>"
    if kind == "titre":
        return f"{groups[0]} «{groups[1].strip()}»"
    if kind in {"libellé", "message"}:
        return f"«{groups[0].strip()}»"
    return groups[0]


def _file_routes(path):
    """Routes implicites des frameworks à routage par fichiers (Next.js, Nuxt, SvelteKit…)."""
    match = (
        re.search(r"(?:^|/)app/(.*?)/?page\.(?:tsx|jsx|ts|js)$", path)
        or re.search(r"(?:^|/)routes/(.*?)/?\+page\.svelte$", path)
        or re.search(r"(?:^|/)pages/(.+?)\.(?:tsx|jsx|ts|js|vue|astro)$", path)
    )
    if not match or re.search(r"(?:^|/)_|(?:^|/)api/", match[1]):
        return None
    route = "/" + re.sub(r"(?:^|/)index$", "", match[1])
    return re.sub(r"\([^/)]*\)/?", "", route).rstrip("/") or "/"


def file_map(path, text, limit=30):
    entries, seen = [], set()
    route = _file_routes(path)
    if route:
        entries.append((0, 1, f"L1 route (fichier) {route}"))
        seen.add(("route", route))
    for kind, pattern in _MAP_PATTERNS:
        for match in pattern.finditer(text):
            if SENSITIVE.search(match.group(0)):
                continue
            try:
                description = _describe(kind, match)
            except (IndexError, AttributeError):
                continue
            description = re.sub(r"\s+", " ", description).strip()
            if not description or (kind, description) in seen:
                continue
            seen.add((kind, description))
            line = text.count("\n", 0, match.start()) + 1
            entries.append((_PRIORITY[kind], line, f"L{line} {kind} {description}"))
    kept = sorted(entries)[:limit]
    return [description for _, _, description in sorted(kept, key=lambda entry: entry[1])]


def build_code_map(source, budget, file_limit=None):
    """Carte statique des fichiers les mieux classés, dans la limite de budget octets."""
    result, used = [], 0
    for path in source.paths[: file_limit or source.map_file_limit]:
        try:
            text = "\n".join(source.lines(path))
        except SourceError:
            continue
        entries = file_map(path, text)
        kept = []
        for entry in entries:
            size = len(entry.encode("utf-8")) + 4
            if used + size > budget:
                break
            kept.append(entry)
            used += size
        if kept:
            used += len(path.encode("utf-8")) + 10
            result.append({"path": path, "entries": kept})
        if used >= budget:
            break
    return result
