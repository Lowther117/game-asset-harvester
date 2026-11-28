"""Backend registry: what each extraction tool is, how to get it, how to drive it.

The point of this file is that every supported tool is described declaratively,
so adding a sixth one is a dict entry rather than a new code path.

Nothing here redistributes anyone's binary. Each backend is downloaded from its
own official source, either at build time (build-exe.bat calls `fetch-backends`)
or on first run. The built exe then carries the copies you downloaded yourself.
"""
from __future__ import annotations

import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Sequence

from . import paths

# Some of these sites (gildor.org, aluigi.altervista.org) refuse a non-browser
# agent or a request with no referer, which reads as a 404 rather than a block
USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")
GITHUB_API = "https://api.github.com/repos/{repo}/releases/latest"
CACHE_TTL = 24 * 3600


# --------------------------------------------------------------------------
# Backend definitions
# --------------------------------------------------------------------------

@dataclass
class Backend:
    key: str
    name: str
    engines: tuple[str, ...]           # engine keys this backend can service
    summary: str
    homepage: str
    licence: str
    # acquisition: either a GitHub repo + ranked asset patterns, or a scrape spec
    github_repo: str | None = None
    asset_patterns: tuple[str, ...] = ()      # ranked regexes, best first
    direct_url: str | None = None
    scrape_page: str | None = None
    scrape_link: str | None = None            # regex matched against hrefs
    fallback_urls: tuple[str, ...] = ()       # tried in order if the primary method fails
    exe_patterns: tuple[str, ...] = ()        # ranked regexes for the executable
    needs_dotnet: bool = False
    notes: str = ""
    builtin: bool = False                     # part of the app itself: nothing to download
    driver: str = ""                          # run from Python (harvester.native), not one argv
    manual_zip: str = ""                      # regex for a zip the user downloaded by hand

    @property
    def install_dir(self) -> Path:
        return paths.backends_dir() / self.key

    def find_exe(self) -> Path | None:
        """Locate this backend's executable in the writable dir or a baked-in copy."""
        if self.builtin:
            return None
        roots = [self.install_dir] + [d / self.key for d in paths.bundled_backends_dirs()]
        seen: set[Path] = set()
        for root in roots:
            if not root.is_dir() or root in seen:
                continue
            seen.add(root)
            hit = _match_exe(root, self.exe_patterns)
            if hit:
                return hit
        return None

    def installed(self) -> bool:
        return self.builtin or self.find_exe() is not None


def _match_exe(root: Path, patterns: Sequence[str]) -> Path | None:
    try:
        # suffix first: only .exe / extensionless names can match below, so the
        # hundreds of DLLs beside a .NET backend are not each stat()ed
        candidates = [p for p in root.rglob("*")
                      if p.suffix.lower() in (".exe", "") and p.is_file()]
    except OSError:
        return None
    exe_like = [
        p for p in candidates
        if p.suffix.lower() in (".exe", "") and not p.name.lower().endswith(
            (".dll", ".json", ".txt", ".md", ".pdb", ".config", ".xml"))
    ]
    for pattern in patterns:
        rx = re.compile(pattern, re.I)
        for p in exe_like:
            if rx.search(p.name):
                return p
    return None


REGISTRY: dict[str, Backend] = {}


def _register(b: Backend) -> Backend:
    REGISTRY[b.key] = b
    return b


_register(Backend(
    key="cue4parse",
    name="CUE4Parse.CLI",
    engines=("ue4", "ue5"),
    summary="Unreal Engine 4/5 bulk export. Same parser FModel is built on, "
            "but scriptable: meshes to glTF/PSK, textures to PNG, AES keys and .usmap mappings.",
    homepage="https://github.com/joric/CUE4Parse.CLI",
    licence="Apache-2.0 (CUE4Parse)",
    github_repo="joric/CUE4Parse.CLI",
    asset_patterns=(
        r"win.*x64.*(self|sc|standalone)",
        r"win.*(x64|64).*\.zip$",
        r"win.*\.zip$",
        r"\.zip$",
    ),
    exe_patterns=(r"^CUE4Parse\.CLI\.exe$", r"cue4parse.*\.exe$", r"\.exe$"),
    needs_dotnet=True,
    notes="FModel itself has no command line, so this is what replaces it for batch work.",
))

_register(Backend(
    key="umodel",
    name="UE Viewer (umodel)",
    engines=("ue1", "ue2", "ue3", "ue4"),
    summary="Gildor's viewer/exporter. Still the best option for UE1-UE4 era games, "
            "especially older ones CUE4Parse does not cover. No UE5 support.",
    homepage="https://www.gildor.org/en/projects/umodel",
    licence="Free for personal use, see gildor.org",
    scrape_page="https://www.gildor.org/en/projects/umodel",
    scrape_link=r"umodel[_-]win(32|64).*\.zip|umodel.*\.zip",
    exe_patterns=(r"^umodel_64\.exe$", r"^umodel\.exe$", r"umodel.*\.exe$", r"\.exe$"),
    notes="Last Windows build 2023. UE5 packages will be rejected - use CUE4Parse for those.",
))

_register(Backend(
    key="assetstudio",
    name="AssetStudioModCLI",
    engines=("unity",),
    summary="Unity assets, bundles and level files. Textures to PNG/TGA, meshes to OBJ "
            "(FBX only via its separate animator mode), MonoBehaviour dumps, "
            "name/container/regex filters.",
    homepage="https://github.com/aelurum/AssetStudioMod",
    licence="MIT",
    github_repo="aelurum/AssetStudioMod",
    asset_patterns=(
        r"CLI.*net8.*win.*(x64|64)",
        r"CLI.*win.*(x64|64)",
        r"CLI.*net8",
        r"CLI",
    ),
    exe_patterns=(r"^AssetStudioModCLI\.exe$", r"AssetStudio.*CLI.*\.exe$", r"\.exe$"),
    needs_dotnet=True,
))

_register(Backend(
    key="gdre",
    name="Godot RE Tools",
    engines=("godot",),
    summary="Godot .pck/.exe/.apk extraction and full project recovery, including "
            "decompiling .gdc scripts back to GDScript.",
    homepage="https://github.com/GDRETools/gdsdecomp",
    licence="MIT",
    github_repo="GDRETools/gdsdecomp",
    asset_patterns=(
        r"windows.*(x86_64|x64|64)",
        r"win.*(x86_64|x64|64)",
        r"windows",
        r"\.zip$",
    ),
    # the .console.exe wrapper is the one that prints to a pipe; prefer it
    exe_patterns=(r"^gdre_tools\.console\.exe$", r"^gdre[_-]?tools.*\.exe$",
                  r"gdre.*\.exe$", r"\.exe$"),
))

_register(Backend(
    key="quickbms",
    name="QuickBMS",
    engines=("generic",),
    summary="The long tail. Script-driven extraction for a few thousand one-off game "
            "formats - Source VPK, id pk3/pk4, bespoke archives. Needs a .bms script per game.",
    homepage="https://aluigi.altervista.org/quickbms.htm",
    licence="GPL-2.0",
    direct_url="https://aluigi.altervista.org/papers/quickbms.zip",
    # the site 403s some clients outright; the downloader also retries through
    # Windows' own curl and PowerShell, then looks for a zip in Downloads
    fallback_urls=("http://aluigi.altervista.org/papers/quickbms.zip",),
    manual_zip=r"^quickbms.*\.zip$",
    exe_patterns=(r"^quickbms_4gb_files\.exe$", r"^quickbms\.exe$", r"quickbms.*\.exe$", r"\.exe$"),
    notes="Scripts are a separate download from the same site; point the app at a .bms file. "
          "If the automatic download is refused, download quickbms.zip in your browser and "
          "press Get missing again - the app picks it up from your Downloads folder.",
))

_register(Backend(
    key="vgmstream",
    name="vgmstream",
    engines=("audio",),
    summary="Sound banks to .wav: FMOD .fsb/.bank, Wwise .bnk/.wem, XACT .xwb, CRI .acb/.awb "
            "and a few hundred console formats. Every sound in a bank comes out, named.",
    homepage="https://vgmstream.org",
    licence="ISC (vgmstream); bundled codecs carry their own",
    github_repo="vgmstream/vgmstream",
    asset_patterns=(r"win64\.zip$", r"win.*64.*\.zip$", r"win\.zip$"),
    exe_patterns=(r"^vgmstream-cli\.exe$", r"^vgmstream-cli$", r"vgmstream.*cli.*\.exe$"),
    driver="vgmstream",
))

_register(Backend(
    key="loose",
    name="Loose file collector",
    engines=("loose",),
    summary="Built into the app. Some games ship unpacked: textures, sounds and models are "
            "ordinary files in the game folder. This copies them into the output folder, "
            "keeping the folder layout, so they sit beside everything else you extracted.",
    homepage="https://github.com/Lowther117/game-asset-harvester",
    licence="MIT-0 (part of this app)",
    builtin=True,
    driver="loose",
    notes="Files are copied, never converted. NetImmerse/Gamebryo .nif models need the "
          "NifTools add-on to open in Blender. Videos are left where they are.",
))

_register(Backend(
    key="smb",
    name="Stranger's Wrath reader",
    engines=("strangers",),
    summary="Built into the app. Reads Oddworld: Stranger's Wrath (PC / HD) .smb bundles: "
            "textures to .dds, geometry to .obj + .mtl with the textures wired up, "
            "Granny animations kept as .gr2.",
    homepage="https://github.com/Lowther117/game-asset-harvester",
    licence="MIT-0 (part of this app)",
    builtin=True,
    driver="smb",
    notes="Format worked out from the game files, with zocker-160/SMBtool's old Blender "
          "importer as the starting map. Normal maps in this game are object-space, so "
          "they look rainbow-coloured - that is correct, not a decoding fault.",
))


ENGINE_LABELS = {
    "ue5": "Unreal Engine 5",
    "ue4": "Unreal Engine 4",
    "ue3": "Unreal Engine 3",
    "ue2": "Unreal Engine 2",
    "ue1": "Unreal Engine 1",
    "unity": "Unity",
    "godot": "Godot",
    "strangers": "Oddworld: Stranger's Wrath",
    "loose": "Loose files (already unpacked)",
    "audio": "Sound banks (FMOD / Wwise / XACT / CRI)",
    "generic": "Generic / other archive",
}

# Which backend wins when more than one can service an engine
ENGINE_PREFERENCE = {
    "ue5": ("cue4parse",),
    "ue4": ("cue4parse", "umodel"),
    "ue3": ("umodel",),
    "ue2": ("umodel",),
    "ue1": ("umodel",),
    "unity": ("assetstudio",),
    "godot": ("gdre",),
    "strangers": ("smb",),
    "loose": ("loose",),
    "audio": ("vgmstream",),
    "generic": ("quickbms",),
}


def backend_for_engine(engine: str, prefer: str | None = None) -> Backend | None:
    order = ENGINE_PREFERENCE.get(engine, ())
    if prefer and prefer in order:
        return REGISTRY.get(prefer)
    for key in order:
        b = REGISTRY.get(key)
        if b and b.installed():
            return b
    return REGISTRY.get(order[0]) if order else None


# --------------------------------------------------------------------------
# Acquisition
# --------------------------------------------------------------------------

def _load_cache() -> dict:
    try:
        return json.loads(paths.cache_path().read_text("utf-8"))
    except Exception:
        return {}


def _save_cache(data: dict) -> None:
    try:
        paths.cache_path().write_text(json.dumps(data, indent=2), "utf-8")
    except Exception:
        pass


def _http_get(url: str, timeout: int = 60, referer: str = "") -> bytes:
    headers = {"User-Agent": USER_AGENT, "Accept": "*/*"}
    if referer:
        headers["Referer"] = referer
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def candidate_urls(b: Backend, log: Callable[[str], None] = print) -> list[str]:
    """Every URL worth trying for this backend, best first.

    A scraped link can 404 (rotating download ids, hotlink protection), so the
    fetcher works through the list rather than giving up on the first answer.
    """
    urls: list[str] = []
    if b.direct_url:
        urls.append(b.direct_url)
    if b.scrape_page and b.scrape_link:
        try:
            html = _http_get(b.scrape_page).decode("utf-8", "replace")
            rx = re.compile(b.scrape_link, re.I)
            for href in re.findall(r'href=["\']([^"\']+)["\']', html, re.I):
                if rx.search(href):
                    full = href if href.startswith("http") else \
                        urllib.parse.urljoin(b.scrape_page, href)
                    if full not in urls:
                        urls.append(full)
        except Exception as exc:  # noqa: BLE001
            log(f"  could not read {b.scrape_page}: {exc}")
    urls += [u for u in b.fallback_urls if u not in urls]
    return urls


def resolve_download(b: Backend, log: Callable[[str], None] = print) -> tuple[str, str]:
    """Return (url, version) for the best download of this backend."""
    if b.direct_url:
        return b.direct_url, "latest"

    cache = _load_cache()
    entry = cache.get(b.key)
    if entry and time.time() - entry.get("at", 0) < CACHE_TTL:
        return entry["url"], entry.get("version", "?")

    if b.github_repo:
        log(f"  querying GitHub releases for {b.github_repo}")
        data = json.loads(_http_get(GITHUB_API.format(repo=b.github_repo)).decode("utf-8"))
        version = data.get("tag_name") or data.get("name") or "?"
        assets = [a for a in data.get("assets", []) if a.get("browser_download_url")]
        if not assets:
            raise RuntimeError(f"{b.name}: release {version} has no downloadable assets")
        url = _rank_assets(assets, b.asset_patterns)
        cache[b.key] = {"url": url, "version": version, "at": time.time()}
        _save_cache(cache)
        return url, version

    if b.scrape_page and b.scrape_link:
        log(f"  looking for a download link on {b.scrape_page}")
        try:
            html = _http_get(b.scrape_page).decode("utf-8", "replace")
        except Exception as exc:  # noqa: BLE001
            if b.fallback_urls:
                log(f"  page unreachable ({exc}), trying known direct URLs")
                return _first_reachable(b.fallback_urls, b), "fallback"
            raise
        hrefs = re.findall(r'href=["\']([^"\']+)["\']', html, re.I)
        rx = re.compile(b.scrape_link, re.I)
        for href in hrefs:
            if rx.search(href):
                url = urllib.parse.urljoin(b.scrape_page, href) if not href.startswith("http") else href
                cache[b.key] = {"url": url, "version": "latest", "at": time.time()}
                _save_cache(cache)
                return url, "latest"
        if b.fallback_urls:
            log("  no matching link on the page, trying known direct URLs")
            return _first_reachable(b.fallback_urls, b), "fallback"
        raise RuntimeError(f"{b.name}: no link matching /{b.scrape_link}/ on {b.scrape_page}")

    if b.fallback_urls:
        return _first_reachable(b.fallback_urls, b), "fallback"
    raise RuntimeError(f"{b.name}: no download method defined")


def _manual_install_message(b: Backend, detail: str) -> str:
    tail = (" Or just download the zip in your browser and press Get missing again - the app "
            "finds it in your Downloads folder." if b.manual_zip else "")
    return (f"{b.name}: could not be downloaded automatically ({detail}). "
            f"Download it yourself from {b.homepage} and unzip it into "
            f"{b.install_dir} - the app looks there before anything baked into the exe.{tail}")


def _first_reachable(urls: Sequence[str], b: Backend) -> str:
    last = ""
    for url in urls:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT}, method="HEAD")
            with urllib.request.urlopen(req, timeout=30):
                return url
        except Exception as exc:  # noqa: BLE001
            last = f"{url}: {exc}"
    raise RuntimeError(
        f"{b.name}: no download worked. Download it yourself from {b.homepage} and unzip "
        f"into the backends folder as '{b.key}'. Last error - {last}")


def _rank_assets(assets: list[dict], patterns: Sequence[str]) -> str:
    for pattern in patterns:
        rx = re.compile(pattern, re.I)
        for a in assets:
            if rx.search(a["name"]):
                return a["browser_download_url"]
    return assets[0]["browser_download_url"]


def list_assets(b: Backend) -> list[str]:
    """What the backend's latest release actually offers.

    The asset-name patterns in this file are ranked guesses. When one picks the
    wrong file, this is how you see the real names - then pass the right one with
    `fetch-backends <key> --asset <regex>`.
    """
    if not b.github_repo:
        return [b.direct_url or f"(scraped from {b.scrape_page})"]
    data = json.loads(_http_get(GITHUB_API.format(repo=b.github_repo)).decode("utf-8"))
    tag = data.get("tag_name", "?")
    return [f"{tag}: {a['name']}" for a in data.get("assets", [])]


def _os_download(url: str, referer: str, log: Callable[[str], None]) -> bytes:
    """Fetch through Windows' own curl.exe, then PowerShell.

    Some hosts (aluigi.altervista.org is the known one) refuse Python's HTTP
    client outright - a 403 whatever headers it sends - but serve the same file
    to curl or a browser. Both ship with Windows 10 and later.
    """
    if os.name != "nt":
        return b""
    import tempfile
    tmp = Path(tempfile.mkdtemp(prefix="gah-dl-"))
    out = tmp / "download.bin"
    root = os.environ.get("SystemRoot", r"C:\Windows")
    attempts = []
    curl = Path(root) / "System32" / "curl.exe"
    if curl.is_file():
        attempts.append(("curl", [str(curl), "-L", "--fail", "-sS", "-A", USER_AGENT,
                                  "-e", referer or url, "-o", str(out), url]))
    ps = (f"$ProgressPreference='SilentlyContinue'; "
          f"Invoke-WebRequest -UseBasicParsing -Uri '{url}' -OutFile '{out}' "
          f"-UserAgent '{USER_AGENT}' -Headers @{{Referer='{referer or url}'}}")
    attempts.append(("PowerShell", ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
                                    "-Command", ps]))
    try:
        for label, argv in attempts:
            try:
                out.unlink(missing_ok=True)
                r = subprocess.run(argv, capture_output=True, text=True, timeout=600,
                                   stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW)
            except Exception as exc:  # noqa: BLE001
                log(f"    {label}: {exc}")
                continue
            if r.returncode == 0 and out.is_file() and out.stat().st_size > 0:
                log(f"    {label} got it")
                return out.read_bytes()
            err = ((r.stderr or r.stdout or "").strip().splitlines() or ["no output"])[-1]
            log(f"    {label}: {err[:200]}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return b""


def manual_zips(b: Backend) -> list[Path]:
    """Zips matching this backend that the user downloaded by hand, newest first."""
    if not b.manual_zip:
        return []
    rx = re.compile(b.manual_zip, re.I)
    found: list[Path] = []
    for folder in {paths.downloads_dir(), paths.app_dir()}:
        try:
            found += [p for p in folder.iterdir() if p.is_file() and rx.search(p.name)]
        except OSError:
            continue
    return sorted(found, key=lambda p: p.stat().st_mtime, reverse=True)


def install_from_zip(b: Backend, zip_path: Path, log: Callable[[str], None] = print) -> Path:
    """Install a backend from a zip already on disk (downloaded in a browser)."""
    zip_path = Path(zip_path)
    blob = zip_path.read_bytes()
    if not zipfile.is_zipfile(io.BytesIO(blob)):
        raise RuntimeError(f"{zip_path} is not a zip file")
    log(f"{b.name}: installing from {zip_path}")
    return _unpack(b, blob, zip_path.name, "manual", str(zip_path), log)


def install_backend(b: Backend, log: Callable[[str], None] = print, force: bool = False,
                    asset: str | None = None) -> Path:
    """Download and unpack a backend. Returns the path to its executable."""
    if b.builtin:
        log(f"{b.name}: built into the app, nothing to download")
        return paths.app_dir()
    if not force:
        existing = b.find_exe()
        if existing:
            log(f"{b.name}: already present ({existing.name})")
            return existing

    log(f"{b.name}: fetching")
    problems: list[str] = []
    urls: list[str] = []
    version = "latest"
    try:
        if asset and b.github_repo:
            data = json.loads(_http_get(GITHUB_API.format(repo=b.github_repo)).decode("utf-8"))
            version = data.get("tag_name", "?")
            picked = [a for a in data.get("assets", []) if a.get("browser_download_url")
                      and re.search(asset, a.get("name", ""), re.I)]
            if not picked:      # never fall back to "the first asset" when one was asked for
                raise RuntimeError(f"{b.name}: no asset in release {version} matches /{asset}/ - "
                                   f"run fetch-backends {b.key} --list to see the real names")
            urls = [picked[0]["browser_download_url"]]
        elif b.github_repo:
            url, version = resolve_download(b, log)
            urls = [url]
        else:
            urls = candidate_urls(b, log)
    except Exception as exc:  # noqa: BLE001 - a by-hand zip may still save the day
        if not manual_zips(b):
            raise
        problems.append(str(exc))

    blob = b""
    used = ""
    referer = b.scrape_page or b.homepage
    for url in urls:
        try:
            log(f"  trying {url}")
            blob = _http_get(url, timeout=300, referer=referer)
            used = url
            break
        except Exception as exc:  # noqa: BLE001
            problems.append(f"{url} -> {exc}")
            log(f"    {exc}")
            blob = _os_download(url, referer, log)
            if blob:
                used = url
                break
    if blob and (used.lower().endswith(".zip") or blob[:2] == b"PK") \
            and not zipfile.is_zipfile(io.BytesIO(blob)):
        problems.append(f"{used} did not return a zip file - blocked, or the download was cut short")
        blob = b""
    if not blob:
        for z in manual_zips(b):
            log(f"  using the copy you downloaded: {z}")
            try:
                return install_from_zip(b, z, log)
            except Exception as exc:  # noqa: BLE001
                problems.append(f"{z} -> {exc}")
        if not urls and not problems:
            raise RuntimeError(_manual_install_message(b, "no download link could be found"))
        raise RuntimeError(_manual_install_message(b, "; ".join(problems)))
    log(f"  {version} <- {used}")
    log(f"  {len(blob) / 1048576:.1f} MB downloaded")
    return _unpack(b, blob, used.rsplit("/", 1)[-1], version, used, log)


def _unpack(b: Backend, blob: bytes, filename: str, version: str, source: str,
            log: Callable[[str], None]) -> Path:
    name = filename.lower()
    if (name.endswith(".zip") or blob[:2] == b"PK") and not zipfile.is_zipfile(io.BytesIO(blob)):
        raise RuntimeError(_manual_install_message(
            b, f"{source} is not a zip file - blocked, or the download was cut short"))

    # checked above BEFORE wiping the old copy: a block page or a cut-off
    # download must not cost a working install
    dest = b.install_dir
    if dest.exists():
        shutil.rmtree(dest, ignore_errors=True)
    dest.mkdir(parents=True, exist_ok=True)

    if name.endswith(".zip") or blob[:2] == b"PK":
        with zipfile.ZipFile(io.BytesIO(blob)) as zf:
            zf.extractall(dest)
    elif name.endswith((".tar.gz", ".tgz", ".tar.xz", ".tar.bz2")):
        with tarfile.open(fileobj=io.BytesIO(blob)) as tf:
            try:
                tf.extractall(dest, filter="data")   # 3.12+ (and backports)
            except TypeError:
                tf.extractall(dest)
    else:
        (dest / filename).write_bytes(blob)

    # a single top-level folder is the common shape - leave it, find_exe recurses
    for p in dest.rglob("*"):
        if p.is_file() and p.suffix.lower() in ("", ".exe", ".sh", ".command"):
            try:
                p.chmod(p.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
            except OSError:
                pass

    exe = b.find_exe()
    if not exe:
        raise RuntimeError(
            f"{b.name}: unpacked to {dest} but no executable matched "
            f"{b.exe_patterns}. Look in that folder and check the release layout."
        )
    log(f"  installed: {exe}")
    (dest / "VERSION.txt").write_text(f"{version}\n{source}\n", "utf-8")
    return exe


def installed_version(b: Backend) -> str:
    if b.builtin:
        from . import __version__
        return f"built in ({__version__})"
    for root in [b.install_dir] + [d / b.key for d in paths.bundled_backends_dirs()]:
        f = root / "VERSION.txt"
        if f.is_file():
            try:
                return f.read_text("utf-8").splitlines()[0].strip()
            except Exception:
                pass
    return "?" if b.installed() else "-"


def fetch_all(log: Callable[[str], None] = print, only: Iterable[str] | None = None,
              force: bool = False, asset: str | None = None) -> dict[str, str]:
    """Install every backend. Returns {key: 'ok' | error message}."""
    results: dict[str, str] = {}
    keys = list(only) if only else list(REGISTRY)
    for key in keys:
        b = REGISTRY.get(key)
        if not b:
            results[key] = "unknown backend"
            continue
        try:
            install_backend(b, log, force=force, asset=asset)
            results[key] = "ok"
        except Exception as exc:  # noqa: BLE001 - report, never abort the batch
            log(f"{b.name}: FAILED - {exc}")
            results[key] = str(exc)
    return results


# a windowed build has no console: without this every probe flashes one up
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


def dotnet_present() -> bool:
    exe = shutil.which("dotnet")
    if not exe:
        return False
    try:
        out = subprocess.run([exe, "--list-runtimes"], capture_output=True, text=True, timeout=20,
                             stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW)
        return "Microsoft.NETCore.App" in (out.stdout or "")
    except Exception:
        return False


def probe_help(b: Backend, timeout: int = 30) -> str:
    """Ask the installed backend what it actually accepts. Flags drift between versions."""
    if b.builtin:
        return f"{b.name} is part of the app - no command line.\n\n{b.summary}\n\n{b.notes}"
    exe = b.find_exe()
    if not exe:
        return f"{b.name} is not installed."
    for flag in (["--help"], ["-h"], []):
        try:
            out = subprocess.run([str(exe)] + flag, capture_output=True, text=True,
                                 timeout=timeout, cwd=str(exe.parent),
                                 stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW)
            text = (out.stdout or "") + (out.stderr or "")
            if text.strip():
                return text.strip()
        except Exception as exc:  # noqa: BLE001
            return f"Could not run {exe.name}: {exc}"
    return f"{exe.name} produced no help output."
