"""Modrinth-Anbindung: Mods per Hash erkennen, passende Versionen finden, Jars sicher herunterladen."""
from __future__ import annotations

import hashlib
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .metadata import JarInfo, read_jar

API = "https://api.modrinth.com/v2"
USER_AGENT = "atmodfix/0.1 (lokales Werkzeug für ATLauncher-Instanzen)"
CACHE_DIR = Path(os.environ.get("ATMODFIX_CACHE", Path.home() / ".cache/atmodfix"))
LISTING_TTL = 6 * 3600
MAX_DOWNLOAD = 300 * 1024 * 1024


class SourceError(RuntimeError):
    pass


@dataclass
class Candidate:
    """Eine herunterladbare Version einer Mod."""
    source: str
    project_id: str
    project_title: str
    version_id: str
    version_number: str
    version_type: str
    date: str
    filename: str
    url: str
    sha1: str
    sha512: str
    size: int
    game_versions: list[str] = field(default_factory=list)
    loaders: list[str] = field(default_factory=list)
    _jar: JarInfo | None = field(default=None, repr=False)

    @property
    def page(self) -> str:
        if self.source != "modrinth":
            return f"lokal: {self.url}"
        return f"https://modrinth.com/mod/{self.project_id}/version/{self.version_id}"


class Modrinth:
    def __init__(self, offline: bool = False, log=None):
        self.offline = offline
        self.log = log or (lambda s: None)
        self.requests = 0
        self.downloads = 0
        self._mem: dict[str, Any] = {}
        (CACHE_DIR / "api").mkdir(parents=True, exist_ok=True)
        (CACHE_DIR / "jars").mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------ HTTP
    def _request(self, method: str, path: str, body: object | None = None, ttl: int = LISTING_TTL) -> Any:
        key_src = method + " " + path + " " + (json.dumps(body, sort_keys=True) if body is not None else "")
        key = hashlib.sha1(key_src.encode()).hexdigest()
        if key in self._mem:
            return self._mem[key]
        cfile = CACHE_DIR / "api" / f"{key}.json"
        if cfile.exists() and (self.offline or time.time() - cfile.stat().st_mtime < ttl):
            try:
                data = json.loads(cfile.read_text())
                self._mem[key] = data
                return data
            except ValueError:
                pass
        if self.offline:
            raise SourceError("offline und nicht im Cache: " + path)
        data_bytes = json.dumps(body).encode() if body is not None else None
        headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
        if data_bytes is not None:
            headers["Content-Type"] = "application/json"
        data: Any = None
        for attempt in range(4):
            req = urllib.request.Request(API + path, data=data_bytes, method=method, headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=30) as r:
                    self.requests += 1
                    data = json.loads(r.read().decode("utf-8"))
                break
            except urllib.error.HTTPError as e:
                e.close()
                if e.code == 404:
                    data = None
                    break
                if e.code == 429 and attempt < 3:
                    wait = int(e.headers.get("Retry-After", "5") or 5)
                    self.log(f"Modrinth-Ratenlimit, warte {wait}s …")
                    time.sleep(min(wait, 60))
                    continue
                raise SourceError(f"Modrinth antwortet mit HTTP {e.code} für {path}") from e
            except (urllib.error.URLError, TimeoutError) as e:
                if attempt < 2:
                    time.sleep(2 * (attempt + 1))
                    continue
                raise SourceError(f"Modrinth nicht erreichbar: {e}") from e
        tmp = cfile.with_suffix(".tmp")
        tmp.write_text(json.dumps(data))
        tmp.replace(cfile)
        self._mem[key] = data
        return data

    # ------------------------------------------------------------------ API
    def versions_by_sha1(self, sha1s: list[str]) -> dict[str, dict]:
        out: dict[str, dict] = {}
        sha1s = sorted(set(sha1s))
        for i in range(0, len(sha1s), 100):
            chunk = sha1s[i:i + 100]
            res = self._request("POST", "/version_files", {"hashes": chunk, "algorithm": "sha1"}, ttl=24 * 3600) or {}
            out.update(res)
        return out

    def project(self, id_or_slug: str) -> dict | None:
        if not id_or_slug or "/" in id_or_slug:
            return None
        return self._request("GET", "/project/" + urllib.parse.quote(id_or_slug, safe=""), ttl=24 * 3600)

    def search(self, query: str, loaders: list[str], mc: str, limit: int = 5) -> list[dict]:
        facets = [[f"categories:{l}" for l in loaders], [f"versions:{mc}"], ["project_type:mod"]]
        q = urllib.parse.urlencode({"query": query, "facets": json.dumps(facets), "limit": limit})
        res = self._request("GET", "/search?" + q) or {}
        return res.get("hits", [])

    def candidates(self, project_id: str, loaders: list[str], mc: str) -> list[Candidate]:
        """Alle Versionen eines Projekts für Loader + MC-Version, beste zuerst (Release vor Beta vor Alpha, neu vor alt)."""
        q = urllib.parse.urlencode({"loaders": json.dumps(loaders), "game_versions": json.dumps([mc])})
        versions = self._request("GET", f"/project/{urllib.parse.quote(project_id, safe='')}/version?{q}") or []
        proj = self.project(project_id) or {}
        title = proj.get("title") or project_id
        out = []
        for v in versions:
            files = v.get("files") or []
            f = next((x for x in files if x.get("primary")), None) or (files[0] if files else None)
            if not f or not str(f.get("filename", "")).endswith(".jar"):
                continue
            out.append(Candidate("modrinth", v["project_id"], title, v["id"], v.get("version_number", ""),
                                 v.get("version_type", "release"), v.get("date_published", ""), f["filename"], f["url"],
                                 f["hashes"].get("sha1", ""), f["hashes"].get("sha512", ""), int(f.get("size") or 0),
                                 v.get("game_versions", []), v.get("loaders", [])))
        rank = {"release": 0, "beta": 1, "alpha": 2}
        out.sort(key=lambda c: c.date, reverse=True)
        out.sort(key=lambda c: rank.get(c.version_type, 3))
        return out

    def dependency_projects(self, version: dict) -> list[str]:
        return [d["project_id"] for d in version.get("dependencies", []) or []
                if d.get("dependency_type") == "required" and d.get("project_id")]

    # ------------------------------------------------------------------ Download
    def fetch(self, c: Candidate) -> JarInfo:
        if c._jar is not None:
            return c._jar
        if not c.sha512 or len(c.sha512) != 128:
            raise SourceError(f"{c.filename}: Modrinth liefert keinen SHA-512 – Download verweigert")
        if c.size > MAX_DOWNLOAD:
            raise SourceError(f"{c.filename} ist mit {c.size} Bytes unplausibel groß")
        if "/" in c.filename or "\\" in c.filename or c.filename in ("", ".", ".."):
            raise SourceError(f"ungültiger Dateiname von Modrinth: {c.filename!r}")
        target_dir = CACHE_DIR / "jars" / c.sha512[:32]
        target = target_dir / c.filename
        if not target.exists():
            if self.offline:
                raise SourceError(f"offline: {c.filename} nicht im Cache")
            parsed = urllib.parse.urlparse(c.url)
            if parsed.scheme != "https":
                raise SourceError(f"unsichere Download-URL: {c.url}")
            target_dir.mkdir(parents=True, exist_ok=True)
            self.log(f"  lade {c.filename} ({c.size // 1024} KiB) …")
            req = urllib.request.Request(c.url, headers={"User-Agent": USER_AGENT})
            h512 = hashlib.sha512()
            tmp = target.with_name(target.name + ".part")
            total = 0
            try:
                with urllib.request.urlopen(req, timeout=60) as r, open(tmp, "wb") as out:
                    while True:
                        chunk = r.read(1 << 16)
                        if not chunk:
                            break
                        total += len(chunk)
                        if total > MAX_DOWNLOAD or (c.size and total > c.size):
                            raise SourceError(f"{c.filename}: mehr Daten als angekündigt – abgebrochen")
                        h512.update(chunk)
                        out.write(chunk)
            except (urllib.error.URLError, TimeoutError) as e:
                tmp.unlink(missing_ok=True)
                raise SourceError(f"Download von {c.filename} fehlgeschlagen: {e}") from e
            except SourceError:
                tmp.unlink(missing_ok=True)
                raise
            if h512.hexdigest() != c.sha512:
                tmp.unlink(missing_ok=True)
                raise SourceError(f"{c.filename}: SHA-512 stimmt nicht – Datei verworfen")
            tmp.replace(target)
            self.downloads += 1
        jar = read_jar(target)
        if jar.sha512 != c.sha512:
            target.unlink(missing_ok=True)
            raise SourceError(f"{c.filename}: Cache-Datei beschädigt – gelöscht, bitte erneut versuchen")
        c._jar = jar
        return jar
