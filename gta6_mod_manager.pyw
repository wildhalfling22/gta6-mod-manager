#!/usr/bin/env python3
"""GTA 6 Mod Manager - finds, installs and updates mods hosted on GitHub.

Runs on Windows and Linux. From source it needs Python 3.9+ with Tk and nothing else.
It never runs anything it downloads, apart from its own updates. It only copies files.

Optional: add a GitHub token (in Settings, or as GITHUB_TOKEN) to raise the limit
from 60 checks an hour to 5,000.
"""
import difflib
import fnmatch
import getpass
import gzip
import hashlib
import html
import io
import json
import logging
import lzma
import os
import platform
import queue
import re
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
import zipfile
import zlib
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

APP = "GTA 6 Mod Manager"
VERSION = "0.30.0"
HOME_REPO = "wildhalfling22/gta6-mod-manager"     # where the app's own releases are
API = "https://api.github.com"
LOG = logging.getLogger("gta6-mod-manager")
WINDOWS = os.name == "nt"
MAX_UNPACKED = 20 * 1024 ** 3
SCAN_RELEASES = 10                  # how many versions back a scan compares
SCAN_WORKERS = 8                    # mods identified at the same time
SCAN_FILE_LIMIT = 150 * 1024 ** 2   # skip bigger downloads while scanning
SCAN_TOTAL_LIMIT = 600 * 1024 ** 2

FROZEN = getattr(sys, "frozen", False)      # running as the .exe or the Linux program

# The folder keeps its original name so lists made with earlier versions still work.
if WINDOWS:
    DATA = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "GTA6ModUpdater"
else:
    DATA = Path.home() / ".local/share/gta6-mod-updater"

# The file people open. Inside an AppImage that's the .AppImage, not the program unpacked from it.
PROGRAM = Path(sys.executable if FROZEN else __file__).resolve()
IN_APPIMAGE = bool(FROZEN and os.environ.get("APPIMAGE") and os.environ.get("APPDIR")
                   and Path(os.environ["APPDIR"]).resolve() in PROGRAM.parents)
if IN_APPIMAGE:
    PROGRAM = Path(os.environ["APPIMAGE"]).resolve()

# To carry everything on a USB stick, make this folder next to the program.
if (_beside := PROGRAM.parent / "GTA6ModManager-data").is_dir():
    DATA = _beside

if FROZEN and not WINDOWS:
    # The Linux program brings its own libraries. Use the system's certificates, and don't
    # push our libraries onto the browser or file manager when we open one.
    for _ca in ("/etc/ssl/certs/ca-certificates.crt", "/etc/pki/tls/certs/ca-bundle.crt",
                "/etc/ssl/ca-bundle.pem", "/etc/ssl/cert.pem"):
        if "SSL_CERT_FILE" not in os.environ and os.path.isfile(_ca):
            os.environ["SSL_CERT_FILE"] = _ca
    if os.path.isfile("/etc/fonts/fonts.conf"):
        os.environ.setdefault("FONTCONFIG_FILE", "/etc/fonts/fonts.conf")


def outside_env():
    """The environment for starting the system's own programs, without our libraries in it."""
    env = dict(os.environ)
    if FROZEN:
        before = env.pop("LD_LIBRARY_PATH_ORIG", "")
        env.pop("LD_LIBRARY_PATH", None)
        if before:
            env["LD_LIBRARY_PATH"] = before
    return env


def open_outside(target):
    """Open a web page or folder with the system's own program."""
    if WINDOWS:
        os.startfile(target)
        return
    try:
        subprocess.Popen(["xdg-open", str(target)], env=outside_env(), start_new_session=True,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        webbrowser.open(str(target) if "://" in str(target) else Path(target).as_uri())

CONFIG_EXT = {".ini", ".cfg", ".toml", ".conf", ".json", ".yaml", ".yml"}
SCRIPT_EXT = {".luau", ".lua"}
PLUGIN_EXT = {".asi"} if WINDOWS else {".asi", ".so"}
RUNNABLE_EXT = {".exe", ".bat", ".cmd", ".ps1", ".sh", ".msi", ".vbs", ".py"}
KNOWN_DIRS = {"plugins", "scripts", "mods"}
# Windows only loads these from beside the game's .exe, so they never go in plugins.
PROXY_DLLS = {"dinput8", "dinput", "dsound", "dxgi", "d3d11", "d3d12", "d3d9", "version", "winmm",
              "winhttp", "wininet", "xinput1_1", "xinput1_2", "xinput1_3", "xinput1_4",
              "xinput9_1_0", "bink2w64", "vorbisfile", "msacm32", "msvfw32"}
DEV_DIRS = {"src", "source", "docs", "doc", "tools", "tests", "test",
            "examples", "include", "sdk", "build"}
DOC_RE = re.compile(r"^(readme|licen[cs]es?|changelog|changes|credits|notice|authors|copying|"
                    r"install|third.?party)(?![a-z])", re.I)
DOC_EXT = {"", ".txt", ".md", ".pdf", ".rtf", ".html", ".rst", ".url"}
OFF = ".disabled"

LAYOUTS = {
    "auto": "Automatic (sort files by type, ask about the rest)",
    "asis": "Copy everything into the root folder",
    "folder": "Copy everything into one folder",
    "download": "Only download, I'll install it myself",
}


class AppError(Exception):
    """A problem worth showing to the user as-is."""


class TryLater(AppError):
    """GitHub can't be reached or won't answer right now, which says nothing about the mod."""


class NeedsAssetChoice(AppError):
    def __init__(self, assets):
        super().__init__("This release has several downloads. Pick one with Install / Update.")
        self.assets = assets


# --------------------------------------------------------------- GitHub ----

def parse_repo(text):
    text = text.strip()
    text = re.sub(r"^(https?://)?(www\.)?github\.com/", "", text, flags=re.I)
    text = re.split(r"[?#]", text)[0]
    parts = [p for p in text.split("/") if p]
    if len(parts) >= 2:
        owner, name = parts[0], re.sub(r"\.git$", "", parts[1])
        if (re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]*", owner)
                and re.fullmatch(r"[A-Za-z0-9._-]+", name) and name not in (".", "..")):
            return f"{owner}/{name}"
    raise AppError("That isn't a GitHub repo. Use owner/name or paste the repo's link.")


LOCAL = "This PC"       # stands in for the owner of mods added from a file. No GitHub name has a space.


def is_local(repo):
    return repo.startswith(LOCAL + "/")


def title_of(repo):
    """What to call a mod in messages."""
    return repo[len(LOCAL) + 1:] if is_local(repo) else repo


def local_name(paths):
    """(name, version or "") for a mod, going by its file names."""
    first = min(paths, key=lambda p: ({".asi": 0, ".dll": 1}.get(p.suffix.lower(), 2), p.name.lower()))
    name = first.name if first.is_dir() else re.sub(
        r"\.(asi|so|dll|luau?)$", "", PACKED_RE.sub("", first.name), flags=re.I)
    version = re.search(r"(?<![A-Za-z0-9])v?\d+(\.\d+)+|(?<![A-Za-z0-9])v\d+(?![A-Za-z0-9])", name, re.I)
    short = name[:version.start()].strip(" ._-([") if version else name
    return re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", short or name).strip()[:60] or "Mod", version[0] if version else ""


TOKEN = {"saved": "", "rejected": False}    # held in memory while the app runs
TOKEN_PAGE = "https://github.com/settings/personal-access-tokens/new"


def github_token():
    return "" if TOKEN["rejected"] else TOKEN["saved"] or os.environ.get("GITHUB_TOKEN", "").strip()


REPLIES = {}                        # (path, token) -> (etag, reply) from this session
LIMIT = {"left": None, "reset": 0}  # what GitHub last said about the hourly limit
AUTO_EVERY = 30 * 60                # seconds between checks while the app is open


def note_limit(headers):
    try:
        LIMIT.update(left=int(headers["X-RateLimit-Remaining"]), reset=int(headers["X-RateLimit-Reset"]))
    except (KeyError, TypeError, ValueError):
        pass


def can_check(mods, age, focus):
    """May the app check by itself now? age is how many seconds ago it last did.
    Without a token GitHub allows only 60 requests an hour, so keep some for what the user does."""
    if age < (60 if github_token() else 300) if focus else age < AUTO_EVERY:
        return False
    if LIMIT["left"] is None or time.time() >= LIMIT["reset"]:
        return True
    cost = mods + 1     # one for the app itself
    return LIMIT["left"] >= (2 * cost + 10 if focus else min(cost, 50))


def api_open(path, token):
    old = REPLIES.get((path, token))
    req = urllib.request.Request(API + path, headers={
        "Accept": "application/vnd.github+json", "User-Agent": f"GTA6ModManager/{VERSION}"})
    if token:
        # "Unredirected" means it is never passed on if GitHub points us at another site.
        req.add_unredirected_header("Authorization", f"Bearer {token}")
    if old:
        # If nothing changed GitHub just says so, which doesn't count towards a token's limit.
        req.add_header("If-None-Match", old[0])
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            note_limit(r.headers)
            reply = json.load(r)
            if r.headers.get("ETag"):
                REPLIES[path, token] = (r.headers["ETag"], reply)
            return reply
    except urllib.error.HTTPError as e:
        note_limit(e.headers)
        if e.code == 304 and old:
            return old[1]
        raise


def api_get(path):
    token = github_token()
    try:
        try:
            return api_open(path, token)
        except urllib.error.HTTPError as e:
            if e.code != 401 or not token:
                raise
            TOKEN["rejected"] = True    # expired or deleted: carry on without it
            return api_open(path, "")
    except urllib.error.HTTPError as e:
        if e.code == 451:
            raise AppError("Taken down (DMCA)") from None
        if e.code == 404:
            raise AppError("Repo deleted, renamed or private") from None
        if e.code in (403, 429):
            if e.headers.get("X-RateLimit-Remaining") == "0":
                reset = int(e.headers.get("X-RateLimit-Reset") or time.time())
                raise TryLater("GitHub limit hit, retry after "
                               + datetime.fromtimestamp(reset).strftime("%H:%M")) from None
            raise TryLater("GitHub refused access") from None
        raise TryLater(f"GitHub error {e.code}") from None
    except (urllib.error.URLError, TimeoutError, OSError):
        raise TryLater("Can't reach GitHub") from None
    except ValueError:
        raise TryLater("GitHub sent an unreadable reply") from None


def check_token(token):
    """Raise AppError unless GitHub accepts the token. Uses none of the hourly limit."""
    if not re.fullmatch(r"(github_pat_|gh[a-z]_)[A-Za-z0-9_]{20,250}", token):
        raise AppError("That doesn't look like a GitHub token. It should start with github_pat_ or ghp_. "
                       "Don't enter your password here.")
    try:
        api_open("/rate_limit", token)
    except urllib.error.HTTPError as e:
        if e.code == 401:
            raise AppError("GitHub didn't accept that token. Check you copied all of it and that it "
                           "hasn't expired.") from None
        raise AppError(f"GitHub couldn't check the token (error {e.code}). Try again later.") from None
    except (OSError, ValueError):
        raise AppError("Can't reach GitHub to check the token. Check your connection.") from None


def windows_crypt(data, lock):
    """Encrypt or decrypt with the key Windows keeps for this user account."""
    import ctypes
    from ctypes import wintypes

    class Blob(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_char))]
    buf, out = ctypes.create_string_buffer(data, len(data)), Blob()
    src = Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    crypt = ctypes.WinDLL("crypt32", use_last_error=True)
    fn = crypt.CryptProtectData if lock else crypt.CryptUnprotectData
    fn.restype = wintypes.BOOL
    fn.argtypes = [ctypes.POINTER(Blob), ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
                   ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(Blob)]
    if not fn(ctypes.byref(src), None, None, None, None, 1, ctypes.byref(out)):
        raise OSError("Windows couldn't encrypt or decrypt the token")
    try:
        return ctypes.string_at(out.data, out.size)
    finally:
        free = ctypes.WinDLL("kernel32").LocalFree
        free.argtypes, free.restype = [ctypes.c_void_p], ctypes.c_void_p
        free(ctypes.cast(out.data, ctypes.c_void_p))


def fetch_releases(repo):
    """All recent releases, newest first."""
    found = [r for r in api_get(f"/repos/{repo}/releases?per_page=30") if not r.get("draft")]
    found.sort(key=lambda r: r.get("published_at") or "", reverse=True)
    return [{
        "kind": "release", "id": rel["tag_name"], "pre": rel["prerelease"],
        "label": rel["tag_name"] + (" (pre)" if rel["prerelease"] else ""),
        "date": rel.get("published_at") or "", "notes": rel.get("body") or "",
        "url": rel["html_url"],
        "assets": [{"id": a["id"], "name": a["name"], "size": a["size"],
                    "url": a["browser_download_url"], "digest": a.get("digest")}
                   for a in rel["assets"] if a.get("state", "uploaded") == "uploaded"],
        "source": rel.get("zipball_url"),
    } for rel in found]


def fetch_latest(repo, prerelease=False, releases=None):
    """Newest release, or newest commit when the repo has no releases."""
    releases = fetch_releases(repo) if releases is None else releases
    if releases:
        stable = [r for r in releases if not r["pre"]]
        return (releases if prerelease or not stable else stable)[0]
    commits = api_get(f"/repos/{repo}/commits?per_page=1")
    if not commits:
        raise AppError("Repo is empty")
    c = commits[0]
    return {"kind": "commit", "id": c["sha"], "label": c["sha"][:7],
            "date": c["commit"]["committer"]["date"], "url": c["html_url"], "assets": [],
            "notes": "This repo has no releases, so its latest commit is tracked.\n\n"
                     + c["commit"]["message"],
            "source": f"{API}/repos/{repo}/zipball/{c['sha']}"}


def score_asset(name):
    n = name.lower()
    if re.search(r"\.(sha\d*|sig|asc|md5|txt|json|vsix|pdb|elf|deb|rpm|appimage|dmg)$", n):
        return -1
    if re.search(r"macos|darwin|android|ps5|arm64|symbols|source|(?<![a-z])(sdk|src)(?![a-z])", n):
        return 0
    if WINDOWS and "linux" in n:
        return 0
    score = 1
    if n.endswith((".zip", ".asi", ".luau", ".lua") + (() if WINDOWS else (".tar.gz", ".tgz", ".tar.xz", ".so"))):
        score += 2
    elif n.endswith((".7z", ".rar")):
        score += 1
    if re.search(r"(?<![a-z])(win(dows)?|linux)(?![a-z])", n):      # on Linux both can be right, so ask
        score += 1
    return score


def asset_pattern(name):
    """Turn a file name into a pattern that still matches the next version."""
    return re.sub(r"\d+(?:[._]\d+)*", "*", name.replace("[", "?").replace("]", "?"))


def choose_asset(latest, pattern=""):
    if latest["kind"] == "commit" or not latest["assets"]:
        return {"id": latest["id"], "name": f"source-{latest['id'][:12]}.zip".replace("/", "-"),
                "size": 0, "url": latest["source"], "digest": None}
    assets = latest["assets"]
    if pattern:
        hits = [a for a in assets if fnmatch.fnmatch(a["name"].lower(), pattern.lower())]
        if len(hits) == 1:
            return hits[0]
        if hits:
            raise NeedsAssetChoice(hits)
    scored = [(score_asset(a["name"]), a) for a in assets]
    usable = [(s, a) for s, a in scored if s >= 0]
    if not usable:
        raise NeedsAssetChoice(assets)
    best = max(s for s, _ in usable)
    top = [a for s, a in usable if s == best]
    if len(top) == 1 and not pattern and best > 0:
        return top[0]
    raise NeedsAssetChoice([a for _, a in usable])


def download(asset, folder, progress=lambda done, total: None):
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", asset["name"]).strip(". ") or "download"
    dest = Path(folder) / name
    sha, done = hashlib.sha256(), 0
    try:
        req = urllib.request.Request(asset["url"], headers={"User-Agent": f"GTA6ModManager/{VERSION}"})
        with urllib.request.urlopen(req, timeout=30) as r, open(dest, "wb") as f:
            total = int(r.headers.get("Content-Length") or asset["size"] or 0)
            while chunk := r.read(1 << 18):
                f.write(chunk)
                sha.update(chunk)
                done += len(chunk)
                progress(done, total)
    except urllib.error.HTTPError as e:
        raise AppError(f"Download failed (error {e.code})") from None
    except (urllib.error.URLError, TimeoutError, ConnectionError):
        raise AppError("Download failed. Check your connection.") from None
    if asset["size"] and done != asset["size"]:
        raise AppError("Download was cut short. Try again.")
    digest = asset.get("digest") or ""
    if digest.startswith("sha256:") and digest[7:].lower() != sha.hexdigest():
        raise AppError("The download doesn't match GitHub's checksum, so it wasn't installed.")
    return dest


# ---------------------------------------------------- updating this app ----

UPDATE_DIR = ".gta6-mod-manager-update-"


def app_package():
    """The release file that replaces this copy of the app, or None when run from source."""
    if not FROZEN or platform.machine().lower() not in ("x86_64", "amd64"):
        return None
    if WINDOWS:
        return "GTA6ModManager.exe"
    return "GTA6ModManager-x86_64.AppImage" if IN_APPIMAGE else "GTA6ModManager-linux.tar.gz"


def version_key(text):
    """"v0.10.0" as (0, 10), so versions compare as numbers. Empty if it isn't a plain version."""
    m = re.fullmatch(r"v?(\d+(?:\.\d+)*)", text.strip())
    parts = [int(x) for x in m[1].split(".")] if m else []
    while parts and not parts[-1]:
        parts.pop()
    return tuple(parts)


def find_app_update():
    """The newest release of this app if it's newer than this copy, else None."""
    newer = [r for r in fetch_releases(HOME_REPO) if not r["pre"] and version_key(r["id"]) > version_key(VERSION)]
    return max(newer, key=lambda r: version_key(r["id"]), default=None)


def install_app_update(release, progress=lambda done, total: None):
    """Download a release and put it in place of this copy. The app has to restart afterwards."""
    asset = next((a for a in release["assets"] if a["name"] == app_package()), None)
    if not asset or not (asset["digest"] or "").startswith("sha256:"):
        raise AppError("This release has no download that can be installed automatically. Get it from GitHub.")
    folder = PROGRAM.parent
    try:
        box = Path(tempfile.mkdtemp(prefix=UPDATE_DIR, dir=folder))
    except OSError:
        raise AppError(f"The app can't change files in {folder}. Move it to a folder of your own, "
                       "or download the new version from GitHub.") from None
    moved = []      # (where it was, where it is now)
    try:
        got = download(asset, box, progress)        # also compares it with GitHub's checksum
        swaps = [(got, PROGRAM)]
        if asset["name"].endswith(".tar.gz"):
            with tarfile.open(got) as t:
                t.extractall(box / "new", filter="data")
            new = box / "new" / "GTA6ModManager"
            swaps = [(new / "_internal", folder / "_internal"), (new / "GTA6ModManager", PROGRAM)]
        if not all(new.exists() for new, _ in swaps):
            raise AppError("The download isn't complete, so nothing was changed.")
        if not WINDOWS:
            swaps[-1][0].chmod(0o755)
        # A running program can't be overwritten, but it can be moved aside.
        for i, (new, target) in enumerate(swaps):
            if target.exists():
                os.replace(target, box / f"old-{i}")
                moved.append((target, box / f"old-{i}"))
            os.replace(new, target)
    except BaseException as e:
        for n, (target, old) in enumerate(reversed(moved)):
            try:
                if target.exists():
                    os.replace(target, box / f"failed-{n}")
                os.replace(old, target)
            except OSError:
                pass
        if all(target.exists() for target, _ in moved):
            shutil.rmtree(box, ignore_errors=True)
        if isinstance(e, (OSError, tarfile.TarError)):
            raise AppError(f"The update couldn't be installed, so this version was kept: {e}") from None
        raise


def restart_app():
    env = outside_env()
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"      # start fresh, not as a helper of this process
    for name in ("TCL_LIBRARY", "TK_LIBRARY", "APPDIR", "APPIMAGE"):
        env.pop(name, None)
    subprocess.Popen([str(PROGRAM)], env=env, start_new_session=True, stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def clear_old_updates():
    """Delete what the last update moved aside. It was still running back then."""
    if FROZEN:
        for box in PROGRAM.parent.glob(UPDATE_DIR + "*"):
            shutil.rmtree(box, ignore_errors=True)


# ------------------------------------------------------------- archives ----

def safe_rel(name):
    """Clean relative path, or None if the entry must not be written."""
    name = name.replace("\\", "/")
    if name.startswith("/") or ":" in name or "\x00" in name:
        raise AppError("Archive contains an unsafe path, so nothing was installed.")
    parts = [p for p in name.split("/") if p not in ("", ".")]
    if ".." in parts:
        raise AppError("Archive contains an unsafe path, so nothing was installed.")
    return PurePosixPath(*parts) if parts else None


PACKED_RE = re.compile(r"\.(part\d+\.rar|(7z|zip|rar)\.\d{3}|zipx?|7z|rar|tar|tgz|tbz2?|txz|tzst|"
                       r"(tar\.)?(gz|bz2|xz|zst|lzma)|lzh|lha|arj|cab)$", re.I)


def is_packed(name):
    return bool(PACKED_RE.search(name))


def first_part(paths):
    """The file to open when an archive comes in several parts, else None."""
    def base(p):
        return re.sub(r"\.(part\d+\.rar|\d{3}|r\d\d|rar)$", "", p.name, flags=re.I).lower()
    if len({(p.parent, base(p)) for p in paths}) != 1 or \
            not all(re.search(r"\.(rar|r\d\d|\d{3})$", p.name, re.I) for p in paths):
        return None
    beside = [p for p in paths[0].parent.iterdir() if p.is_file() and base(p) == base(paths[0])]
    return next((p for p in sorted(beside, key=lambda p: p.name.lower())
                 if re.search(r"\.(part0*1\.rar|0*1)$", p.name, re.I)), None) or next(
        (p for p in beside if re.search(r"(?<!\d)\.rar$", p.name, re.I)), None)


def seven_zip():
    """7-Zip opens what Python can't. It comes with the app, so only running from source needs it installed."""
    name = "7z.exe" if WINDOWS else "7zzs"
    places = [Path(getattr(sys, "_MEIPASS", PROGRAM.parent / "build")) / "7zip" / name]
    if WINDOWS:
        places += [Path(os.environ[x]) / "7-Zip/7z.exe" for x in ("ProgramFiles", "ProgramFiles(x86)")
                   if os.environ.get(x)]
    return next((str(p) for p in places if p.is_file()), None) or shutil.which("7zz") or shutil.which("7z")


def run_seven_zip(*args):
    tool = seven_zip()
    if not tool:
        raise AppError("Opening this kind of file needs 7-Zip. Install it from 7-zip.org, or unpack the file "
                       "yourself and add the folder with Add from PC.")
    try:
        # An empty-looking password makes it fail on locked files rather than wait for one.
        p = subprocess.run([tool, *args[:1], "-p-", "-sccUTF-8", "-y", *args[1:]], stdin=subprocess.DEVNULL,
                           capture_output=True, env=outside_env(),
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except OSError as e:
        raise AppError(f"Couldn't start 7-Zip: {e.strerror or e}") from None
    out = p.stdout.decode("utf-8", "replace")
    if p.returncode:
        text = out + p.stderr.decode("utf-8", "replace")
        errors = re.findall(r"^ERROR: (.+)", text, re.M)
        if errors and all(e.startswith("Dangerous link") for e in errors):
            return out      # it left out links to other places, which aren't wanted anyway
        LOG.info("7-Zip gave code %s", p.returncode)
        if re.search("wrong password|encrypted archive|enter password", text, re.I):
            raise AppError("The archive is password-protected. Unpack it yourself, then add the folder "
                           "with Add from PC.")
        if re.search("missing volume", text, re.I):
            raise AppError("Part of this archive is missing. Put all its parts in one folder, then try again.")
        raise AppError("The archive is damaged or isn't complete.")
    return out


def unpack_other(archive, dest):
    """Extract with 7-Zip into a folder of its own, then keep only the ordinary files."""
    listing = run_seven_zip("l", "-slt", "-ba", "--", str(archive))
    for name in re.findall(r"^Path = (.*?)\r?$", listing, re.M):
        safe_rel(name)
    if sum(int(n) for n in re.findall(r"^Size = (\d+)", listing, re.M)) > MAX_UNPACKED:
        raise AppError("Archive unpacks to more than 20 GB, so it was refused.")
    box = Path(tempfile.mkdtemp(prefix="unpack-", dir=dest.parent))
    try:
        run_seven_zip("x", f"-o{box}", "--", str(archive))
        files = [Path(here) / n for here, _, names in os.walk(box) for n in names]
        files = [f for f in files if f.is_file() and not f.is_symlink()]
        if len(files) == 1 and files[0].suffix.lower() == ".tar" and not archive.name.lower().endswith(".tar"):
            return unpack(files[0], dest)       # .tar.zst and the like are packed twice
        for f in files:
            target = dest / f.relative_to(box)
            target.parent.mkdir(parents=True, exist_ok=True)
            os.replace(f, target)
    finally:
        shutil.rmtree(box, ignore_errors=True)
    return True


def unpack(archive, dest):
    """Extract into dest. Returns False when the file isn't a supported archive."""
    low, total = archive.name.lower(), 0

    def write(rel, src, size):
        nonlocal total
        total += size
        if total > MAX_UNPACKED:
            raise AppError("Archive unpacks to more than 20 GB, so it was refused.")
        target = dest / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        with src, open(target, "wb") as f:
            shutil.copyfileobj(src, f, 1 << 20)

    try:
        if low.endswith(".zip"):
            with zipfile.ZipFile(archive) as z:
                for i in z.infolist():
                    is_link = (i.external_attr >> 16) & 0o170000 == 0o120000
                    rel = safe_rel(i.filename)
                    if rel and not i.is_dir() and not is_link:
                        write(rel, z.open(i), i.file_size)
            return True
        if low.endswith((".tar.gz", ".tgz", ".tar.xz", ".tar.bz2", ".tar")):
            with tarfile.open(archive) as t:
                for m in t:
                    rel = safe_rel(m.name)
                    if rel and m.isfile():
                        write(rel, t.extractfile(m), m.size)
            return True
    except NotImplementedError:
        pass        # packed in a way only 7-Zip knows
    except RuntimeError:
        raise AppError("The archive is password-protected. Unpack it yourself, then add the folder "
                       "with Add from PC.") from None
    except (zipfile.BadZipFile, tarfile.TarError, EOFError, gzip.BadGzipFile, lzma.LZMAError, zlib.error):
        if not seven_zip():
            raise AppError("The archive is damaged.") from None
        # It may just have the wrong ending, which 7-Zip sees through.
    return is_packed(archive.name) and unpack_other(archive, dest)


# --------------------------------------------------------- install plans ----

def expand(text):
    return Path(os.path.expandvars(os.path.expanduser(text)))


def is_larp(root):
    """LarpCity and Larp More Better keep the program that runs the game in bin."""
    return any((Path(root) / "bin").glob("[Ll][Aa][Rr][Pp]*.[Ee][Xx][Ee]"))


def ignored_mods(where):
    """The mods folder in the root of a Larp launcher that keeps its mods in bin, else None."""
    root = where["root"]
    unused = is_larp(root) and norm(root / "bin") in map(norm, where["mods"].parents)
    return root / "mods" if unused else None


def style_folders(root, in_bin):
    """Folder settings for root/mods (VODKA style) or root/bin/mods (Larp style)."""
    root, pre = Path(root), "bin/" if in_bin else ""
    # Windows only loads loader files from beside the .exe that runs the game.
    beside = in_bin and (is_larp(root) or (not any(root.glob("*.exe")) and any((root / "bin").glob("*.exe"))))
    return {"dlls": pre + "mods", "plugins": pre + "plugins", "scripts": pre + "scripts",
            "loader": "bin" if beside else "."}


def detect_style(root):
    """Folder settings that suit the launcher in this folder."""
    root = Path(root)

    def has(base):
        return {d for d in KNOWN_DIRS if (base / d).is_dir()}
    plain, inner = has(root), has(root / "bin")
    # Larp More Better makes a mods folder in the root too, but only reads plugins and scripts from bin.
    return style_folders(root, is_larp(root) or (
        inner and not plain or plain == {"mods"} and bool(inner - plain)
        or not plain and not any(root.glob("*.exe")) and any((root / "bin").glob("*.exe"))))


def folders(settings):
    if not settings.get("game"):
        raise AppError("Choose your launcher's folder in Settings first.")
    game = expand(settings["game"])
    if not game.is_dir():
        raise AppError(f"The launcher folder doesn't exist:\n{game}")

    def inside(name, default):
        """A folder under the root, matching existing names whatever their capitals (for Linux)."""
        at = game
        for part in expand(settings.get(name) or default).parts:
            nxt = at / part
            if not WINDOWS and not nxt.exists() and at.is_dir():
                nxt = next((c for c in at.iterdir() if c.name.lower() == part.lower()), nxt)
            at = nxt
        return at
    mods = inside("dlls", "mods")
    return {"game": game, "root": game, "mods": mods, "dlls": mods,
            "plugins": inside("plugins", "plugins"),
            "scripts": inside("scripts", "scripts"),
            "loader": inside("loader", ".")}


def strip_wrapper(files):
    """Drop 'ModName-1.2/' style folders that wrap a whole archive."""
    base = PurePosixPath()
    while files and all(len(f.parts) > 1 for f in files):
        tops = {f.parts[0] for f in files}
        if len(tops) != 1 or next(iter(tops)).lower() in KNOWN_DIRS:
            break
        top = tops.pop()
        base /= top
        files = [f.relative_to(top) for f in files]
    return base, files


def rule_key(rel):
    """Paths compare without version numbers, so choices survive updates."""
    return re.sub(r"v?\d+(\.\d+)+", "#", rel.lower())


def find_rule(rel, rules):
    """The user's choice for a file: (destination, path below it) or None. Closest wins."""
    parts = rel.split("/")
    for n in range(len(parts), 0, -1):
        key = rule_key("/".join(parts[:n])) + ("" if n == len(parts) else "/")
        if key in rules:
            return rules[key], "/".join(parts[n - 1:])   # folders keep their own name
    return None


def set_items(plan):
    plan["items"] = [(e["src"], e["dest"]) for e in plan["entries"] if e["dest"]]
    plan["ask"] = [e["rel"] for e in plan["entries"] if e["why"] == "ask"]
    return plan


def make_plan(stage, mod, settings, rules=None, source=False):
    """Decide where every file goes.

    Each entry has a "why": auto (recognised), rule (user chose), ask (user should
    choose) or skip (readme, licence and so on).
    """
    stage = Path(stage)
    found = [PurePosixPath(p.relative_to(stage).as_posix()) for p in stage.rglob("*") if p.is_file()]
    base, files = strip_wrapper(sorted(found))
    plan = {"mode": "install", "entries": [], "note": ""}
    layout = mod.get("layout", "auto")
    rules = mod.get("rules", {}) if rules is None else rules
    if layout == "download":
        plan["mode"] = "download"
        return set_items(plan)
    where = folders(settings)

    def kind_of(f):
        ext = f.suffix.lower()
        return "plugins" if ext in PLUGIN_EXT else "scripts" if ext in SCRIPT_EXT else None

    def is_doc(f):
        return (any(p.startswith(".") for p in f.parts) or f.suffix.lower() == ".md"
                or (f.suffix.lower() in DOC_EXT and any(DOC_RE.match(p) for p in f.parts))
                or (source and len(f.parts) > 1 and f.parts[0].lower() in DEV_DIRS))

    def unsure(f):
        return (f.suffix.lower() in RUNNABLE_EXT | {".pdb", ".lib"}
                or (len(f.parts) > 1 and f.parts[0].lower() in DEV_DIRS))

    def known_index(f):
        return next((i for i, p in enumerate(f.parts[:-1]) if p.lower() in KNOWN_DIRS), None)

    loose = [f for f in files if not is_doc(f) and not unsure(f) and known_index(f) is None]
    anchors = {}
    for f in loose:
        if kind := kind_of(f):
            if anchors.get(f.parent) != "plugins":
                anchors[f.parent] = kind
    proxies = {(f.parent, f.stem.lower()) for f in loose
               if f.suffix.lower() == ".dll" and f.stem.lower() in PROXY_DLLS}

    def beside_exe(f):
        return (f.parent, f.stem.lower()) in proxies and f.suffix.lower() in CONFIG_EXT | {".dll"}
    if not anchors:
        anchors = {f.parent: "dlls" for f in loose
                   if f.suffix.lower() == ".dll" and not beside_exe(f)}

    names = {f.name.lower() for f in files}

    def loader_place(f):
        """VISE's core sits with the loader files. ViceHook keeps its plugins beside ViceHook.dll in mods."""
        name = f.name.lower()
        if names & VISE_FILES:
            return where["loader"] / f.name if name in LOADER_CORE else None
        if "vicehook.dll" in names and name in VICEHOOK_FILES | {"vicehook.dll", "vicehook.ini", "vicemenu.ini"}:
            return where["mods"] / f.name
        return None

    def automatic(f):
        if layout == "asis":
            return where["root"] / f
        if layout == "folder":
            return (where["root"] / expand(mod["folder"]) if mod.get("folder") else where["mods"]) / f
        if unsure(f):
            return None
        i = known_index(f)
        if i is not None:
            return where[f.parts[i].lower()].joinpath(*f.parts[i + 1:])
        if place := loader_place(f):
            return place
        if beside_exe(f):
            return where["loader"] / f.name
        # The outermost folder that holds mod files keeps its inner layout.
        for parent in reversed(f.parents):
            if parent in anchors:
                return where[kind_of(f) or anchors[parent]] / f.relative_to(parent)
        return None

    for f in files:
        rel, dest = str(f), None
        rule = find_rule(rel, rules)
        if rule:
            why, (target, below) = "rule", rule
            if target != "ignore":
                dest = (where["root"] / expand(target[5:]) if target.startswith("path:")
                        else where[target]) / below
        elif is_doc(f) and layout == "auto":
            why = "skip"
        else:
            dest = automatic(f)
            why = "auto" if dest else "ask"
        plan["entries"].append({"rel": rel, "src": stage / base / f, "dest": dest, "why": why})
    set_items(plan)
    if any(Path(x).suffix.lower() in RUNNABLE_EXT for x in plan["ask"]):
        plan["note"] = "This mod has an installer or program that may need extra steps. Choose where its " \
                       "files go, or " + ("follow the author's instructions." if is_local(mod.get("repo", ""))
                                             else "just download them and follow the author's instructions.")
    elif plan["ask"]:
        plan["note"] = "Some files weren't recognised. Choose where they go, or ignore them."
    return plan


# ------------------------------------------------- finding existing mods ----

# Code libraries whose links turn up inside mods but aren't the mod itself.
LIBRARY_OWNERS = {"ocornut", "tsudakageyu", "nlohmann", "gabime", "fmtlib", "luau-lang", "microsoft",
                  "google", "madler", "boostorg", "rust-lang", "llvm", "curl", "openssl", "facebook",
                  "nothings", "lua", "luajit", "zyantific", "cursey", "khronosgroup", "gpuopen-librariesandsdks"}
SCAN_SCRIPT_EXT = SCRIPT_EXT | {".js", ".cs"}
# Loaders and PC layers that may keep mods in AppData instead of the game folder.
APPDATA_NAMES = ("victory", "vicehook", "vodka", "larp", "larpcity", "darner", "vise")
SKIP_DIRS = {"node_modules", ".git", ".versions"}

# Files that belong to the two common loaders. Names are compared in lower case.
VISE, VICEHOOK = "letilav0/VISE", "0x000NULL/vicehook"
VISE_FILES = {"vise_core.dll", "vice_core.dll", "vise-luau.asi", "vise-menu.asi", "vise-textures.asi",
              "vise-vfs.asi", "vise-console.asi", "vise-mnk.asi"}
LOADER_CORE = {"vise_core.dll", "vice_core.dll", "vicehook.dll", "vicehook.ini", "vise.ini"}
VICEHOOK_FILES = {"vicemenu.asi", "vicelua.asi", "viceluau.asi", "vicejs.asi", "vicemodsdk.asi"}
SHARED_FILES = {"vicehook.dll", "hello.asi"}    # VISE ships these too, so the other files decide
LOADER_FILES = VISE_FILES | VICEHOOK_FILES | {"vicehook.dll"}
GENERIC_NAMES = {"main", "init", "index", "script", "mod", "plugin", "menu", "trainer", "loader", "test"}
LINK_RE = re.compile(rb"github\.com/([A-Za-z0-9][A-Za-z0-9-]*)/([A-Za-z0-9._-]+)", re.I)


def squash(name):
    name = re.sub(r"[-_ ]?v?\d+(\.\d+)+$", "", name)
    return re.sub(r"[^a-z0-9]", "", name.lower())


def similar(a, b):
    a, b = squash(a), squash(b)
    if min(len(a), len(b)) < 4:
        return a == b
    return a in b or b in a or difflib.SequenceMatcher(None, a, b).ratio() >= 0.8


# Words many unrelated mods start with, so sharing one means nothing.
COMMON_WORDS = {"vice", "vise", "gta6", "gtavi", "better", "custom", "simple", "super", "real", "realistic",
                "enhanced", "improved", "extra", "auto", "native", "local", "open", "scripthook", "city"}


def same_mod_name(a, b):
    """Stricter than similar(): do two file names look like parts of one mod?"""
    first = [re.split(r"[-_. ]+", x.lower())[0] for x in (a, b)]
    if first[0] == first[1] and len(first[0]) >= 4 and first[0] not in COMMON_WORDS | GENERIC_NAMES:
        return True
    a, b = sorted((squash(a), squash(b)), key=len)
    if len(a) < 4 or a in COMMON_WORDS | GENERIC_NAMES:
        return False
    return b.startswith(a) or difflib.SequenceMatcher(None, a, b).ratio() >= 0.88


def row_stem(row):
    return Path(row["name"]).stem if row["files"][0].name == row["name"] else row["name"]


def loader_repos(name, present):
    """Repos a loader file may come from, most likely first. present: every file name found."""
    name = name.lower()
    vise = bool(present & (VISE_FILES | {"vise.ini", "vise.log"}))
    if name in VISE_FILES:
        return [VISE]
    if name in VICEHOOK_FILES:
        return [VICEHOOK]
    if name == "vicehook.dll":
        if present & VICEHOOK_FILES or not vise:
            return [VICEHOOK] + [VISE] * vise
        return [VISE, VICEHOOK]
    return [VISE] if name == "hello.asi" and vise else []


def links_in(data):
    """GitHub repos mentioned in a file's contents, in order, minus known libraries."""
    hits = LINK_RE.findall(data)
    wide, at = "github.com/".encode("utf-16-le"), -1
    while (at := data.find(wide, at + 1)) >= 0:
        text = data[at:at + 300].decode("utf-16-le", "ignore").encode("ascii", "replace")
        if m := LINK_RE.match(text):
            hits.append(m.groups())
    out = []
    for owner, name in hits:
        owner, name = owner.decode(), re.sub(r"\.git$", "", name.decode().rstrip("."))
        if name and owner.lower() not in LIBRARY_OWNERS and f"{owner}/{name}" not in out:
            out.append(f"{owner}/{name}")
    return out


class RemoteFile(io.RawIOBase):
    """Reads parts of a file on the web, so a zip's file list needs no full download."""

    def __init__(self, url):
        self.url, self.at, self.tail, self.tail_at = url, 0, b"", 0
        self.tail = self._get("bytes=-65536")
        self.tail_at = self.size - len(self.tail)

    def _get(self, span):
        req = urllib.request.Request(self.url, headers={
            "User-Agent": f"GTA6ModManager/{VERSION}", "Range": span})
        with urllib.request.urlopen(req, timeout=20) as r:
            if r.status != 206:
                raise OSError("server sends whole files only")
            self.url = r.geturl()       # skip the redirect next time
            self.size = int(r.headers["Content-Range"].rsplit("/", 1)[1])
            return r.read()

    def seekable(self):
        return True

    readable = seekable

    def tell(self):
        return self.at

    def seek(self, offset, whence=0):
        self.at = offset + (0, self.at, self.size)[whence]
        return self.at

    def read(self, n=-1):
        end = self.size if n is None or n < 0 else min(self.at + n, self.size)
        if end <= self.at:
            return b""
        if self.at >= self.tail_at:
            data = self.tail[self.at - self.tail_at:end - self.tail_at]
        else:
            data = self._get(f"bytes={self.at}-{end - 1}")
        self.at += len(data)
        return data


def zip_listing(source):
    """{path: [size, checksum]} for a zip, read from its index only."""
    with zipfile.ZipFile(source) as z:
        return {str(rel): [i.file_size, i.CRC] for i in z.infolist()
                if not i.is_dir() and (rel := safe_rel(i.filename))}


def search_repos(name):
    q = urllib.parse.quote(f"{name} in:name")
    found = api_get(f"/search/repositories?q={q}&per_page=20").get("items", [])
    about = re.compile(r"gta|grand theft|vicehook|\bvise\b|leonida|script ?hook", re.I)
    return [i["full_name"] for i in found if similar(i["name"], name) and about.search(
        " ".join([i["full_name"], i.get("description") or "", *(i.get("topics") or [])]))][:3]


# ------------------------------------------------------ store and engine ----

def sha_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


def off(path):
    """The name a file has while its mod is disabled."""
    return Path(str(path) + OFF)


def actual(path):
    """Where a file really is right now: its normal name or its .disabled one."""
    return Path(path) if Path(path).is_file() or not off(path).is_file() else off(path)


def switchable(f):
    # Settings files keep their name, so edits still work while a mod is off.
    return Path(f["path"]).suffix.lower() not in CONFIG_EXT


def norm(path):
    return os.path.normcase(os.path.abspath(path))


def copy_into(src, dest):
    """Copy via a temp name so a crash never leaves half a file."""
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".gta6mu-tmp")
    try:
        shutil.copyfile(src, tmp)
        os.replace(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)


SEARCH_TIMES = []       # when recent GitHub searches were made


class Engine:
    """All state and file work. Knows nothing about the window."""

    def __init__(self, data=DATA):
        self.data = Path(data)
        self.data.mkdir(parents=True, exist_ok=True)
        self.file = self.data / "state.json"
        self.lock = threading.RLock()
        self.settings = {"game": "", "plugins": "plugins", "scripts": "scripts", "dlls": "mods", "loader": ".",
                         "extra": [], "launcher": "",
                         "check_on_start": True}
        self.mods = {}
        self._load_cache()
        self.spotting = threading.Lock()
        self._local = (0, 0, [])
        self.spotted = {}       # what was already compared without finding a version
        if self.file.exists():
            try:
                saved = json.loads(self.file.read_text("utf-8"))
                self.settings.update(saved["settings"])
                self.mods = saved["mods"]
            except (ValueError, KeyError, TypeError):
                shutil.copy(self.file, self.data / f"state-damaged-{int(time.time())}.json")
        # Versions before 0.10.2 could pick the wrong folders for Larp launchers, so look once more.
        # Folders the user typed themselves are left alone.
        if self.settings["game"] and not self.settings.get("style_checked"):
            game = expand(self.settings["game"])
            now = {n: self.settings[n] for n in ("dlls", "plugins", "scripts", "loader")}
            if now in ({**style_folders(game, b), "loader": "."} for b in (False, True)) and game.is_dir():
                self.settings.update(detect_style(game))
                self.settings["style_checked"] = True
        self._unpark()
        self._load_token()

    # The token has its own file, so state.json stays safe to share when asking for help.
    def _load_token(self):
        TOKEN.update(saved="", rejected=False)
        try:
            data = (self.data / "github-token.dat").read_bytes()
            TOKEN["saved"] = (windows_crypt(data, False) if WINDOWS else data).decode("ascii")
        except (OSError, ValueError):
            pass    # none saved, or copied from another PC where it can't be unlocked

    def save_token(self, token):
        """Store the token for this user on this PC only. An empty one removes it."""
        path = self.data / "github-token.dat"
        try:
            if token:
                data = token.encode("ascii")
                tmp = path.with_suffix(".tmp")
                tmp.unlink(missing_ok=True)
                with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as f:
                    f.write(windows_crypt(data, True) if WINDOWS else data)
                os.replace(tmp, path)
            else:
                path.unlink(missing_ok=True)
        except OSError as e:
            raise AppError(f"Couldn't save the token: {e}") from None
        TOKEN.update(saved=token, rejected=False)

    def _unpark(self):
        """Versions before 1.5 moved disabled mods away. Put them back as .disabled files."""
        for repo, mod in self.mods.items():
            park = self.dir_for(repo, "disabled")
            if mod["enabled"] or not mod["installed"] or not park.is_dir():
                continue
            try:
                for i, f in enumerate(mod["installed"]["files"]):
                    if (park / str(i)).is_file():
                        copy_into(park / str(i), off(f["path"]) if switchable(f) else f["path"])
                shutil.rmtree(park, ignore_errors=True)
            except OSError:
                pass    # the parked copies stay put, so this is retried next time

    def save(self):
        with self.lock:
            tmp = self.file.with_suffix(".tmp")
            tmp.write_text(json.dumps({"settings": self.settings, "mods": self.mods}, indent=1), "utf-8")
            os.replace(tmp, self.file)

    def dir_for(self, repo, *parts):
        clean = [re.sub(r'[\\/:*?"<>|]', "_", p).strip(". ") or "_" for p in parts]
        return self.data.joinpath("mods", repo.lower().replace("/", "__"), *clean)

    # tracking
    @staticmethod
    def _blank(repo):
        return {"repo": repo, "prerelease": False, "pattern": "", "layout": "auto", "folder": "", "rules": {},
                "fetched": None, "enabled": True, "latest": None, "installed": None, "previous": None,
                "skip": None, "error": None}

    def add(self, text):
        repo = parse_repo(text)
        with self.lock:
            if any(r.lower() == repo.lower() for r in self.mods):
                raise AppError(f"{repo} is already on your list.")
            self.mods[repo] = self._blank(repo)
            self.save()
        LOG.info("On the list: %s", repo)
        return repo

    def check(self, repo, quiet=False):
        """Look for a newer version. Returns a message if the files on disk turned out to be another one.
        A quiet check, which the user didn't ask for, raises TryLater rather than showing it on the mod."""
        if is_local(repo):
            return self.inspect(repo)
        mod, releases = self.mods[repo], []
        try:
            releases = fetch_releases(repo)
            latest, error = fetch_latest(repo, mod["prerelease"], releases), None
        except TryLater as e:
            if quiet:
                raise
            latest, error = mod["latest"], str(e)
        except AppError as e:
            latest, error = mod["latest"], str(e)
        except (KeyError, TypeError, IndexError):
            latest, error = mod["latest"], "GitHub sent an unexpected reply"
        if error:
            LOG.warning("Checking %s: %s", repo, error)
        with self.lock:
            mod["latest"], mod["error"] = latest, error
            self.save()
        return self.look_for_gone(repo) if error else self.inspect(repo, releases)

    def inspect(self, repo, releases=None):
        """Compare a mod's files with what was installed. Returns a message if something changed."""
        gone = self.look_for_gone(repo, releases)
        if not (found := self.spot(repo, releases)):
            return gone
        self.look_for_gone(repo, releases)      # another version can have other files
        return found

    # noticing mods the user deleted or moved by hand
    def gone(self, repo):
        """(missing files, "all" or "some" or None) for an installed mod. Quick, and only a first impression:
        look_for_gone decides whether they were really deleted."""
        mod = self.mods[repo]
        inst = mod["installed"]
        try:
            # A drive that isn't connected doesn't mean the mods were deleted.
            files = [f for f in inst["files"] if switchable(f)] if inst and folders(self.settings) else []
        except AppError:
            files = []

        def there(f):
            # While a mod is off, the normal name can hold the file it replaced.
            path = Path(f["path"])
            return off(path).is_file() or path.is_file() and (mod["enabled"] or not f.get("original")) or any(
                p.is_file() for p in (      # switched off by the launcher itself
                    path.parent / OFF / path.name, path.parent / "disabled" / path.name, Path(f"{path}.off")))
        lost = [f for f in files if not there(f)]
        if len(lost) == len(files):
            return lost, "all" if lost else None
        lost = [f for f in lost if not f.get("loose")]      # may not even be part of this mod
        return lost, "some" if lost else None

    def _has_installer(self, mod, releases):
        """Does this mod come with a program that installs it? None if that can't be found out now."""
        inst, latest = mod["installed"], mod["latest"]
        if "installer" in inst:
            return inst["installer"]

        def runs(names):
            return any(PurePosixPath(n.lower()).suffix in RUNNABLE_EXT for n in names)
        assets = [a for rel in [latest, *(releases or [])] if rel for a in rel["assets"]]
        names = {Path(f["path"]).name.lower() for f in inst["files"]}
        if names & VISE_FILES or runs([*names, *mod.get("rules", {}), *(a["name"] for a in latest["assets"])]):
            return True
        packed = [a for a in assets if is_packed(a["name"])]
        asset = next((a for a in packed if a["id"] == inst.get("asset_id")), None) or max(
            packed, key=lambda a: score_asset(a["name"]), default=None)
        if not asset:
            return False
        ctx = self._scan_begin()
        try:
            inside = self._listing(asset, [], ctx)
        except (AppError, OSError):
            inside = None
        finally:
            shutil.rmtree(ctx["dir"], ignore_errors=True)
        return None if inside is None else runs(inside)

    def _really_gone(self, mod, lost, how, releases):
        """An installer may move, rename or clear up the files it was given, so for a mod that has one,
        missing files only count once nothing of the mod is left anywhere."""
        inst = mod["installed"]
        has = self._has_installer(mod, releases)
        if has is not None:
            inst["installer"] = has
        if has is False:
            return how
        if how == "some":
            return None
        if has is None:
            return inst.get("gone")     # find out next time
        names = tuple(Path(f["path"]).name.lower() for f in lost
                      if Path(f["path"]).suffix.lower() in PLUGIN_EXT | SCRIPT_EXT | {".dll"})
        present = set(self.present)     # every file name find_local just saw
        if unused := ignored_mods(folders(self.settings)):
            present |= {p.name.lower() for p in unused.rglob("*")}
        return "all" if names and not any(
            p == n or p.startswith(n + ".") for p in present for n in names) else None

    def look_for_gone(self, repo, releases=None):
        """Note whether a mod's files were deleted, following them if they were only moved.
        Returns a message if that changed. Never touches the files."""
        with self.spotting:
            mod = self.mods[repo]
            inst = mod["installed"]
            lost, how = self.gone(repo)
            moved = self._find_moved(repo, lost) if lost else {}
            really = self._really_gone(mod, lost, how, releases) if lost and len(moved) < len(lost) else None
            with self.lock:
                if self.mods.get(repo, {}).get("installed") is not inst or not inst:
                    return None
                if moved:
                    for f in inst["files"]:
                        f["path"] = moved.get(f["path"], f["path"])
                    inst["adopted"] = True      # updates go where the user put it
                left = self.gone(repo)[1]       # again, in case the app itself was just moving the files
                now = left and really and (left if not inst.get("installer") else really)
                same = now == inst.get("gone") and not moved
                if same and left == inst.get("lost"):
                    return None
                inst.update(gone=now, lost=left)
                self.save()
                if same:
                    return None
            name = repo.split("/")[1]
            return f"{name}'s files were deleted." if now == "all" else \
                f"Some of {name}'s files were deleted." if now else f"Found {name} where you moved it." if moved else None

    def fresh_look(self):
        self._local = (0, 0, [])

    def _recent_local(self):
        """find_local, but a slow answer is reused by the rest of the same check. fresh_look() starts anew."""
        at, took, rows = self._local
        if took < .3 or time.time() - at > 60:
            began = time.time()
            rows = self.find_local()
            self._local = (time.time(), time.time() - began, rows)
        return [dict(r, files=[f for f in r["files"] if not self.owner_of(f)]) for r in rows]

    def _find_moved(self, repo, lost):
        """{old path: new path} for missing files that turn up unchanged elsewhere in the mod folders."""
        names = {}
        for row in self._recent_local():
            for p in row["files"]:
                names.setdefault(p.name.lower(), []).append(p)
        out, dirs = {}, {}
        for f in lost:
            old = Path(f["path"])
            same = [p for p in names.get(old.name.lower(), [])
                    if actual(p) == (p if self.mods[repo]["enabled"] else off(p))
                    and self.look(actual(p))["sha"] == f["sha"]]
            if len(same) == 1:
                out[f["path"]] = str(same[0])
                dirs[old.parent] = same[0].parent
        for f in self.mods[repo]["installed"]["files"] if out else []:
            old = Path(f["path"])       # settings files that moved along
            new = dirs.get(old.parent, old.parent) / old.name
            if f["path"] not in out and not actual(old).is_file() and new.is_file() and not self.owner_of(new):
                out[f["path"]] = str(new)
        return out

    # noticing mods the user updated by hand
    def touched(self, repo):
        """Has a file of this mod been replaced or deleted since it was last looked at? Reads no contents."""
        inst = self.mods[repo]["installed"]
        if inst and self.gone(repo)[1] != inst.get("lost", inst.get("gone")):
            return True
        for f in inst["files"] if inst else []:
            path = actual(f["path"])
            old = self.cache["files"].get(norm(path))
            try:
                st = path.stat()
            except OSError:
                continue
            if old and switchable(f) and old["stamp"] != [st.st_size, st.st_mtime_ns]:
                return True
        return False

    def awaited(self, repo):
        """Did the user download this mod here to install it themselves, without us finding it since?"""
        inst = self.mods[repo]["installed"]
        return bool(inst and inst.get("download") and not inst["files"])

    def spot(self, repo, releases=None):
        """Compare the files on disk with the mod's releases, and note the version found.
        Returns a message if that changed anything. Never touches the files."""
        mod = self.mods.get(repo)
        inst = mod and mod["installed"]
        if not inst or not mod["latest"] or (is_local(repo) and not inst["files"]):
            return None
        releases = releases or [mod["latest"]]
        with self.spotting:
            ctx = self._scan_begin()
            try:
                return (self._spot_changed if inst["files"] else self._spot_new)(repo, mod, inst, releases, ctx)
            except (AppError, OSError) as e:
                LOG.warning("Comparing the files of %s: %s", repo, e)
                return None     # offline, or a file is in use: the next check tries again
            finally:
                shutil.rmtree(ctx["dir"], ignore_errors=True)
                self._save_cache()

    def _spot_changed(self, repo, mod, inst, releases, ctx):
        changed = {}
        for f in inst["files"]:
            path = actual(f["path"])
            if switchable(f) and path.is_file() and (now := self.look(path))["sha"] != f["sha"]:
                changed[Path(f["path"])] = now["sha"]
        key = [sorted((str(p), sha) for p, sha in changed.items()), [r["id"] for r in releases]]
        tried = self.spotted.get(repo) == key
        hit = self._match(list(changed), releases, ctx, repo) if changed and not tried and not is_local(repo) else None
        if hit and hit["wrong"]:
            hit = None      # only some files are from that version
        with self.lock:
            if mod["installed"] is not inst:
                return None     # installed or removed meanwhile
            if not hit:
                if changed:
                    self.spotted[repo] = key
                if bool(changed) != bool(inst.get("changed")):
                    inst["changed"] = bool(changed)
                    self.save()
                return None
            theirs = {norm(f["path"]) for f in hit["files"]}
            files = {norm(f["path"]): dict(f) for f in inst["files"]    # without ones this version dropped
                     if norm(f["path"]) in theirs or not switchable(f) or actual(f["path"]).is_file()}
            for path, sha in changed.items():
                files[norm(path)]["sha"] = sha
            for f in hit["files"]:
                old = files.setdefault(norm(f["path"]), f)
                old["sha"] = f["sha"] or old["sha"]
            rel = hit["rel"]
            new = dict(inst, id=rel["id"], label=rel["label"], date=rel["date"], changed=False,
                       asset_id=hit["asset"]["id"] if rel["assets"] else None, files=list(files.values()))
            mod["installed"] = new
            if mod["skip"] == rel["id"]:
                mod["skip"] = None
            if (mod.get("fetched") or {}).get("id") == rel["id"]:
                mod["fetched"] = None
            self.save()
            return f"Found {rel['label']} of {repo}, which you installed yourself."

    def _spot_new(self, repo, mod, inst, releases, ctx):
        """The mod is marked as installed, but we don't know its files yet."""
        rows = self.find_local()
        key = [sorted((str(f), self.look(actual(f))["sha"]) for r in rows for f in r["files"]),
               [r["id"] for r in releases]]
        if self.spotted.get(repo) == key:
            return None
        found = []
        for row in rows:
            if hit := self._match(row["files"], releases, ctx):
                self._assign(row, repo, {"latest": mod["latest"]}, hit)
                row["group"] = 0
                found.append(row)
        if not found:
            self.spotted[repo] = key
            return None
        with self.lock:
            if mod["installed"] is not inst or repo not in self.mods:
                return None
            skip = mod["skip"]
            self.adopt(found)
            mod["skip"] = skip if skip != mod["installed"]["id"] else None
            self.save()
            return f"Found {mod['installed']['label']} of {repo}, which you installed yourself."

    def unskip(self, repo):
        with self.lock:
            self.mods[repo]["skip"] = None
            self.save()
            return f"{self.mods[repo]['latest']['label']} of {repo} is offered again."

    def status(self, repo):
        """(code, text) shown in the table."""
        m = self.mods[repo]
        inst, latest = m["installed"], m["latest"]
        if inst and inst.get("gone") == "all":
            return "gone", "Files deleted"
        if m["error"]:
            return "error", m["error"]
        if not latest:
            return "unknown", "Not checked yet"
        if not inst:
            return "new", "Not installed"
        tail = "" if m["enabled"] else " (disabled)"
        got = m.get("fetched")
        if got and got["id"] == latest["id"] and inst["id"] != latest["id"]:
            return "got", "Downloaded, not installed"
        if inst["id"] == "?" and m["skip"] != latest["id"]:
            return "unsure", "Version unknown" + tail
        if inst["id"] != latest["id"]:
            if m["skip"] == latest["id"]:
                return "skipped", "Skipped " + latest["label"] + tail
            if inst.get("changed"):
                return "unsure", "Files changed, version unknown" + tail
            if latest["date"] >= inst["date"]:
                return "update", "Update available" + tail
        elif inst.get("asset_id") and latest["assets"] \
                and inst["asset_id"] not in [a["id"] for a in latest["assets"]]:
            return "update", "Re-uploaded by author" + tail
        if self.awaited(repo):
            return "got", "Downloaded, not installed"
        if inst.get("gone"):
            return "gone", "Some files deleted" + tail
        if not m["enabled"]:
            return "off", "Disabled"
        fine = "Installed" if is_local(repo) else "Up to date"
        return "ok", fine + (", files edited" if inst.get("changed") else "")

    def owner_of(self, path, but=None):
        n = norm(path)
        for r, m in self.mods.items():
            if r != but and m["installed"] and any(norm(f["path"]) == n for f in m["installed"]["files"]):
                return r
        return None

    # installing
    def prepare(self, repo, asset=None, progress=lambda d, t: None):
        """Download and plan. Nothing in the game folder changes yet."""
        mod = self.mods[repo]
        latest = mod["latest"]
        if not latest:
            raise AppError(mod["error"] or "Check for updates first.")
        if mod["layout"] != "download":
            folders(self.settings)
        asset = asset or choose_asset(latest, mod["pattern"])
        tmp = Path(tempfile.mkdtemp(prefix="work-", dir=self.data))
        try:
            got = download(asset, tmp, progress)
            stage = tmp / "files"
            stage.mkdir()
            if not unpack(got, stage):
                shutil.copy(got, stage / got.name)
            plan = {"repo": repo, "tmp": tmp, "stage": stage, "asset": asset, "latest": latest,
                    "source": asset["url"] == latest["source"]}
            self.replan(plan, None)
        except BaseException:
            shutil.rmtree(tmp, ignore_errors=True)
            raise
        return plan

    def prepare_local(self, paths, repo=None):
        """Plan an install from files or a folder on this PC. repo is the mod it replaces, or None for a new one."""
        paths = [Path(p) for p in paths]
        game = folders(self.settings)["game"].resolve()
        for p in paths:
            real = p.resolve()
            if real == game or game in real.parents or (p.is_dir() and real in game.parents):
                raise AppError("That's already in your launcher's folder. Press Find installed mods to add mods "
                               "you put there yourself.")
        if first := first_part(paths):
            paths = [first]
        archives = [p for p in paths if p.is_file() and is_packed(p.name)]
        if archives and len(paths) > 1:
            raise AppError("Choose one archive at a time.")
        tmp = Path(tempfile.mkdtemp(prefix="work-", dir=self.data))
        new = None
        try:
            stage = tmp / "files"
            stage.mkdir()
            if archives:
                unpack(archives[0], stage)
            else:
                total = 0
                for p in paths:
                    # A folder keeps its name, in case it's a plugins or scripts folder.
                    for f in sorted(p.rglob("*")) if p.is_dir() else [p]:
                        if f.is_symlink() or not f.is_file():
                            continue
                        total += f.stat().st_size
                        if total > MAX_UNPACKED:
                            raise AppError("That's more than 20 GB, so it was refused.")
                        copy_into(f, stage / f.relative_to(p.parent))
            found = sorted(f for f in stage.rglob("*") if f.is_file())
            if not found:
                raise AppError("There are no files in it.")
            name, version = local_name(paths)
            mark = hashlib.sha256("".join(f"{f.relative_to(stage).as_posix()} {sha_file(f)}\n" for f in found).encode())
            latest = {"kind": "local", "id": mark.hexdigest()[:16], "label": version, "url": "", "assets": [],
                      "date": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "source": None,
                      "notes": "Added from this PC, so the app can't look for newer versions. "
                               "To update it, press **Update** and choose the newer file."}
            with self.lock:
                if not repo:
                    names = {r.lower() for r in self.mods}
                    repo = new = next(r for n in range(1, 10_000) if (
                        r := f"{LOCAL}/{name}" + (f" ({n})" if n > 1 else "")).lower() not in names)
                    self.mods[repo] = self._blank(repo)
                    LOG.info("On the list: %s", repo)
            plan = {"repo": repo, "tmp": tmp, "stage": stage, "asset": {"id": None}, "latest": latest,
                    "source": False, "new": bool(new)}
            return self.replan(plan, None)
        except BaseException as e:
            shutil.rmtree(tmp, ignore_errors=True)
            if new:
                self.mods.pop(new, None)
            if isinstance(e, OSError):
                raise AppError(f"Couldn't read it: {e.strerror or e}") from None
            raise

    def replan(self, plan, rules):
        """Work out destinations again, for example after the user changed one."""
        mod = self.mods[plan["repo"]]
        plan.update(make_plan(plan["stage"], mod, self.settings, rules, plan["source"]))
        if mod["installed"] and mod["installed"].get("adopted") and mod["layout"] == "auto":
            self._keep_places(plan, mod["installed"]["files"])
        plan["conflicts"] = sorted({f"{Path(d).name} (from {title_of(o)})" for _, d in plan["items"]
                                    if (o := self.owner_of(d, but=plan["repo"]))})
        return plan

    @staticmethod
    def _keep_places(plan, files):
        """Update a mod that was found by scanning in the folder where it was found."""
        def by_name(paths):
            out = {}
            for p in map(Path, paths):
                if p.suffix.lower() in PLUGIN_EXT | SCRIPT_EXT | {".dll"}:
                    out.setdefault(p.name.lower(), []).append(p)
            return {n: ps[0] for n, ps in out.items() if len(ps) == 1}
        old, new = by_name(f["path"] for f in files), by_name(
            e["dest"] for e in plan["entries"] if e["why"] == "auto")
        moves = {new[n].parent: old[n].parent for n in new if n in old}
        for e in plan["entries"]:
            if e["why"] != "auto":
                continue
            dest = Path(e["dest"])
            exact = old.get(dest.name.lower()) if new.get(dest.name.lower()) == dest else None
            base = next((p for p in dest.parents if p in moves), None)
            e["dest"] = exact or (moves[base] / dest.relative_to(base) if base else dest)
        set_items(plan)

    def discard(self, plan):
        shutil.rmtree(plan["tmp"], ignore_errors=True)
        with self.lock:
            if plan.get("new") and plan["repo"] in self.mods and not self.mods[plan["repo"]]["installed"]:
                del self.mods[plan["repo"]]     # a mod from this PC that wasn't installed after all
                self.save()

    def apply(self, plan):
        repo, latest = plan["repo"], plan["latest"]
        mod = self.mods[repo]
        was_off = False
        try:
            if plan["mode"] == "install" and plan["ask"]:
                raise AppError("This version has files that need you to choose where they go. "
                               "Select the mod and press Install / Update.")
            if plan["mode"] == "install" and not plan["items"]:
                raise AppError("There's nothing to install, because every file is ignored.")
            if plan["conflicts"]:
                raise AppError("These files belong to another mod you installed:\n"
                               + "\n".join(plan["conflicts"][:10]))
            record = {"id": latest["id"], "label": latest["label"], "date": latest["date"],
                      "asset_id": plan["asset"]["id"], "files": []}
            if not plan["source"]:
                record["installer"] = any(PurePosixPath(e["rel"].lower()).suffix in RUNNABLE_EXT
                                          for e in plan["entries"])
            if mod["installed"] and mod["installed"].get("adopted"):
                record["adopted"] = True
            if plan["mode"] == "download":
                out = self.dir_for(repo, "downloads", latest["label"])
                shutil.rmtree(out, ignore_errors=True)
                shutil.copytree(plan["stage"], out, copy_function=shutil.copyfile)
                with self.lock:
                    if mod["installed"] and mod["installed"]["files"]:
                        mod["fetched"] = {"id": latest["id"], "path": str(out)}
                    else:
                        record["download"] = str(out)
                        mod.update(installed=record, skip=None, enabled=True)
                    self.save()
                return f"Downloaded to {out}"
            if mod["installed"] and not mod["enabled"]:
                self._set_enabled(repo, True)
                was_off = True
            with self.lock:
                return self._install(repo, mod, plan, record)
        finally:
            self.discard(plan)
            if was_off:
                self._set_enabled(repo, False)

    def _install(self, repo, mod, plan, record):
        latest = plan["latest"]
        old = mod["installed"]
        old_files = {norm(f["path"]): f for f in (old["files"] if old else [])}
        snap = self.dir_for(repo, f"backup-{time.time_ns()}")
        snap.mkdir(parents=True)
        kept, undo = [], []   # undo: (path, saved copy or None)
        previous = dict(old, files=[]) if old else None

        def save_copy(path):
            copy = snap / str(len(undo))
            if path.exists():
                shutil.copyfile(path, copy)
            else:
                copy = None
            undo.append((path, copy))
            return copy

        try:
            new_paths = set()
            for src, dest in plan["items"]:
                key, dest = norm(dest), Path(dest)
                if key in new_paths:
                    raise AppError(f"Two files in this mod would both become {dest.name}.")
                new_paths.add(key)
                was, exists = old_files.get(key), dest.is_file()
                entry = {"path": str(dest), "sha": sha_file(src), "original": was and was.get("original")}
                current = sha_file(dest) if exists else None
                copy = save_copy(dest)
                if was and previous is not None and copy:
                    previous["files"].append(dict(was, saved=str(copy)))
                if exists and dest.suffix.lower() in CONFIG_EXT and current != entry["sha"] \
                        and (not was or current != was["sha"]):
                    kept.append(dest.name)      # user-edited settings always win
                else:
                    if exists and not was:      # replacing a file that isn't ours
                        entry["original"] = str(copy)
                    copy_into(src, dest)
                record["files"].append(entry)
            for key, f in old_files.items():    # files the new version dropped
                path = Path(f["path"])
                if key in new_paths or not path.is_file():
                    continue
                if path.suffix.lower() in CONFIG_EXT and sha_file(path) != f["sha"]:
                    continue
                previous["files"].append(dict(f, saved=str(save_copy(path))))
                if f.get("loose"):
                    record["files"].append(f)
                    continue
                self._remove_file(f)
            if latest["kind"] == "local":
                mod["latest"] = latest
            stale = mod["previous"]
            if previous and not previous["files"]:
                previous = None     # nothing to go back to
            mod.update(installed=record, previous=previous, skip=None, enabled=True, fetched=None)
            self.save()
        except BaseException as e:
            for path, copy in reversed(undo):
                try:
                    if copy:
                        copy_into(copy, path)
                    else:
                        path.unlink(missing_ok=True)
                except OSError:
                    pass
            if isinstance(e, PermissionError):
                raise AppError("Windows blocked a file change. Close the game and try again.\n"
                               "Nothing was changed.") from None
            if isinstance(e, OSError):
                raise AppError(f"Install failed and was undone: {e}") from None
            raise
        self._prune(repo, mod, stale)
        msg = " ".join([title_of(repo), *record["label"].split()]) + f" installed ({len(record['files'])} file{'s' * (len(record['files']) != 1)})."
        if kept:
            msg += " Kept your settings in " + ", ".join(kept[:4]) + "."
        return msg

    def _prune(self, repo, mod, stale):
        """Delete backups nothing refers to any more."""
        used = {Path(x).parent for part in (mod["installed"], mod["previous"]) if part
                for f in part["files"] for x in (f.get("saved"), f.get("original")) if x}
        for d in self.dir_for(repo).glob("backup-*"):
            if d not in used:
                shutil.rmtree(d, ignore_errors=True)

    def _remove_file(self, f):
        path = Path(f["path"])
        if f.get("original") and Path(f["original"]).is_file():
            copy_into(f["original"], path)
            return
        path.unlink(missing_ok=True)
        try:
            stop = {norm(p) for p in folders(self.settings).values()}
            parent = path.parent
            while norm(parent) not in stop and parent.name.lower() not in KNOWN_DIRS and not any(parent.iterdir()):
                parent.rmdir()
                parent = parent.parent
        except (OSError, AppError):
            pass

    # moving mods after the folder settings change
    def misplaced(self):
        """{repo: {old path: new path}} for mods this app put in another style's folders."""
        try:
            where = folders(self.settings)
        except AppError:
            return {}
        root, out = where["root"], {}
        old = [(base / d, where[d]) for base in (root, root / "bin") for d in sorted(KNOWN_DIRS)]
        current = {norm(p) for p in where.values()}
        unused = ignored_mods(where)

        def target(path, rules):
            chosen = [root / expand(t[5:]) for t in rules if t.startswith("path:")]
            if any(p == path or p in path.parents for p in chosen):
                return None     # the user typed this folder
            for base, new in old:
                if norm(base) not in current and base in path.parents:
                    return new / path.relative_to(base)
            loader = path.stem.lower() in PROXY_DLLS and path.suffix.lower() in CONFIG_EXT | {".dll"} \
                or path.name.lower() in LOADER_CORE
            if loader and "root" not in rules and path.parent in (root, root / "bin") and norm(path.parent) != norm(where["loader"]):
                return where["loader"] / path.name
            return None
        for repo, mod in self.mods.items():
            inst = mod["installed"]
            if not inst or mod["layout"] != "auto":
                continue
            rules = set(mod.get("rules", {}).values())
            files = inst["files"] + (mod["previous"]["files"] if mod["previous"] else [])
            moves = {f["path"]: str(t) for f in files if (t := target(Path(f["path"]), rules))
                     # Mods found by scanning stay where they were found, unless that folder isn't used.
                     and (not inst.get("adopted") or unused in Path(f["path"]).parents)}
            if any(f["path"] in moves for f in inst["files"]):
                out[repo] = moves
        return out

    def move_misplaced(self):
        """Move those mods to the folders the launcher uses. Returns (how many moved, problems)."""
        moved, problems = 0, []
        with self.lock:
            for repo, moves in self.misplaced().items():
                try:
                    self._move(repo, moves)
                    moved += 1
                except AppError as e:
                    problems.append(f"{title_of(repo)}: {e}")
        return moved, problems

    def _move(self, repo, moves):
        mod, todo = self.mods[repo], []
        for f in mod["installed"]["files"]:
            if f["path"] not in moves:
                continue
            dest, parked = Path(moves[f["path"]]), not mod["enabled"] and switchable(f)
            src, to = (off(f["path"]), off(dest)) if parked else (Path(f["path"]), dest)
            if self.owner_of(dest, but=repo):
                raise AppError(f"{dest.name} is already there from another mod.")
            for there in (dest, off(dest)):
                if there.is_file() and src.is_file() and sha_file(there) != sha_file(src):
                    raise AppError(f"a different {dest.name} is already there.")
            if src.is_file():
                todo.append((f, src, to, parked))
        made = []
        try:
            for f, src, to, parked in todo:
                if not to.exists():
                    made.append(to)
                    copy_into(src, to)
        except OSError as e:
            for to in made:
                to.unlink(missing_ok=True)
            raise AppError(f"couldn't copy its files ({e.strerror}).") from None
        # From here every file is in its new place, so save that before clearing the old ones.
        old = [(dict(f), src, parked) for f, src, to, parked in todo]
        for part in (mod["installed"], mod["previous"]):
            for f in part["files"] if part else []:
                if f["path"] in moves:
                    f.update(path=moves[f["path"]], original=None)
        self.save()
        stuck = []
        for f, src, parked in old:
            try:
                if parked:
                    src.unlink(missing_ok=True)
                else:
                    self._remove_file(f)
            except OSError:
                stuck.append(str(src))
        self._prune(repo, mod, None)
        if stuck:
            raise AppError("moved, but these old copies are in use. Close the game and delete them:\n"
                           + "\n".join(stuck))

    def rollback(self, repo):
        with self.lock:
            mod = self.mods[repo]
            prev, cur = mod["previous"], mod["installed"]
            if not prev or not cur:
                raise AppError("There's no earlier version saved for this mod.")
            if not mod["enabled"]:
                raise AppError("Enable this mod before rolling back.")
            keep = {norm(f["path"]) for f in prev["files"]}
            try:
                current = {norm(f["path"]): f for f in cur["files"]}
                for f in prev["files"]:
                    now = current.get(norm(f["path"]))
                    if not (now and self._edited(now)):
                        copy_into(f["saved"], f["path"])
                for f in cur["files"]:
                    path = Path(f["path"])
                    if norm(path) not in keep and path.is_file() and not self._edited(f):
                        self._remove_file(f)
            except OSError as e:
                raise AppError(f"Couldn't finish rolling back. Close the game and try again.\n{e}") from None
            mod.update(installed=dict(prev, files=[{k: v for k, v in f.items() if k != "saved"}
                                                   for f in prev["files"]]),
                       previous=None, skip=cur["id"])
            if is_local(repo):      # there's no newer version to skip, only this file
                mod.update(latest=dict(mod["latest"], id=prev["id"], label=prev["label"], date=prev["date"]), skip=None)
            self.save()
            self._prune(repo, mod, None)
            if is_local(repo):
                return f"{title_of(repo)} is back on {prev['label'] or 'the earlier files'}."
            return f"{repo} is back on {prev['label']}. {cur['label']} will be skipped."

    @staticmethod
    def _edited(f):
        path = Path(f["path"])
        return path.suffix.lower() in CONFIG_EXT and path.is_file() and sha_file(path) != f["sha"]

    def set_enabled(self, repo, on):
        """The user's own choice for one mod, so "Turn back on" leaves it alone from now on."""
        text = self._set_enabled(repo, on)
        self._unpause(repo)
        return text

    def _unpause(self, repo):
        with self.lock:
            if repo in self.settings.get("paused", []):
                self.settings["paused"].remove(repo)
                self.save()

    def _set_enabled(self, repo, on):
        """Disabling adds .disabled to the end of the mod's file names."""
        with self.lock:
            mod = self.mods[repo]
            inst = mod["installed"]
            files = [f for f in inst["files"] if switchable(f)] if inst else []
            if not files:
                raise AppError("Only mods whose files this app tracks can be disabled. "
                               "If you installed it yourself, press Find installed mods first.")
            if mod["enabled"] == on:
                return "Nothing to change."
            pairs = []
            for f in files:
                src, dest = (off(f["path"]), Path(f["path"])) if on else (Path(f["path"]), off(f["path"]))
                if on and (other := self.owner_of(dest, but=repo)):
                    raise AppError(f"{dest.name} is now used by {title_of(other)}.")
                if src.is_file():
                    if dest.exists() and not (on and f.get("original")):
                        raise AppError(f"{dest.name} already exists. Move or delete it, then try again.")
                    pairs.append((src, dest))
            done = []
            try:
                for src, dest in pairs:
                    os.replace(src, dest)
                    done.append((src, dest))
                for f in files if not on else []:
                    if f.get("original"):
                        copy_into(f["original"], f["path"])
            except OSError:
                for src, dest in reversed(done):
                    try:
                        os.replace(dest, src)
                    except OSError:
                        pass
                raise AppError("Couldn't rename the mod's files. Close the game and try again.") from None
            mod["enabled"] = on
            self.save()
            return f"{title_of(repo)} {'enabled' if on else 'disabled'}."

    # many mods at once
    def can_switch(self, repo):
        inst = self.mods[repo]["installed"]
        return bool(inst and any(map(switchable, inst["files"])))

    def active(self):
        """The mods that are on and can be turned off."""
        return [r for r in self.mods if self.can_switch(r) and self.mods[r]["enabled"]]

    def paused(self):
        """The mods that "Turn back on" brings back."""
        return [r for r in self.settings.get("paused", [])
                if r in self.mods and self.can_switch(r) and not self.mods[r]["enabled"]]

    def _switch(self, wanted):
        """Turn the wanted mods on and all others off. Returns {repo: why it couldn't be done}.
        Every mod is saved as it's done, so running this again picks up after an interruption."""
        todo = [r for r in self.mods if self.can_switch(r) and self.mods[r]["enabled"] != (r in wanted)]
        problems = {}
        for repo in sorted(todo, key=lambda r: r in wanted):    # off first, so files are free again
            try:
                self._set_enabled(repo, repo in wanted)
            except AppError as e:
                problems[repo] = str(e)
        return problems

    def _remember(self, **changes):
        with self.lock:
            for name, value in changes.items():
                if value is None:
                    self.settings.pop(name, None)
                else:
                    self.settings[name] = value
            self.save()

    def _not_hunting(self):
        if self.settings.get("hunt"):
            raise AppError("You're looking for a broken mod. Finish or stop that first.")

    def pause(self):
        """Turn every mod off, and remember which ones were on."""
        self._not_hunting()
        self._remember(paused=self.active() + self.paused())
        return self._switch(())

    def resume(self):
        """Turn on the mods that pause() turned off. Mods that were off before stay off."""
        self._not_hunting()
        problems = self._switch({*self.active(), *self.paused()})
        self._remember(paused=self.paused() or None)
        return problems

    # profiles: named sets of mods
    def profiles(self):
        return self.settings.get("profiles", {})

    def profile_mods(self, name):
        return [r for r in self.profiles()[name] if r in self.mods and self.can_switch(r)]

    def current_profile(self):
        """The profile whose mods are exactly the ones that are on, or None."""
        on = set(self.active())
        return next((n for n in self.profiles() if set(self.profile_mods(n)) == on), None) if on else None

    def save_profile(self, name):
        self._not_hunting()
        name = " ".join(name.split())[:40]
        if not name:
            raise AppError("Give the profile a name.")
        if not self.active():
            raise AppError("No mods are on right now, so there's nothing to save.")
        same = next((n for n in self.profiles() if n.lower() == name.lower()), name)
        self._remember(profiles={**self.profiles(), same: self.active()})
        return same

    def delete_profile(self, name):
        self._remember(profiles={n: mods for n, mods in self.profiles().items() if n != name})

    def use_profile(self, name):
        """Turn on exactly the mods in a profile. The state before is kept until it has worked."""
        self._not_hunting()
        before = self.settings.get("switching") or {"on": self.active(), "paused": self.paused()}
        self._remember(switching=dict(before, name=name))
        problems = self._switch(self.profile_mods(name))
        if not problems:
            self._remember(switching=None, paused=None)
        return problems

    def undo_profile(self):
        """Go back to how things were before a profile switch that didn't finish."""
        before = self.settings["switching"]
        problems = self._switch(before["on"])
        if not problems:
            self._remember(switching=None, paused=before["paused"] or None)
        return problems

    # Finding a broken mod. With the mods in a fixed order, some first part of the list works and one mod
    # more doesn't. Halving finds that mod, also when it only breaks together with an earlier one.
    # "good" is a number of mods that works, "bad" a number that doesn't.
    def is_loader(self, repo):
        """Do other mods need this one before they can run?"""
        names = {Path(f["path"]).name.lower() for f in self.mods[repo]["installed"]["files"]}
        proxies = {n + ".dll" for n in PROXY_DLLS - {"dxgi", "d3d9", "d3d11", "d3d12"}}     # those are graphics mods
        return repo in (VISE, VICEHOOK) or bool(names & (LOADER_FILES | proxies))

    def hunt_start(self, keep):
        self._not_hunting()
        on = self.active()
        order = [r for r in on if r not in keep]
        if not order:
            raise AppError("There are no mods to test. Turn on the mods you were playing with first."
                           if not on else "Leave at least one mod to test.")
        self._remember(hunt={"on": on, "order": order, "found": [], "step": "none", "good": 0,
                             "bad": len(order), "past": []})

    def hunt_wanted(self):
        """The mods that should be on for the current test."""
        h = self.settings["hunt"]
        tried = {"none": 0, "kept": 0, "half": (h["good"] + h["bad"]) // 2}.get(h["step"], len(h["order"]))
        return [r for r in h["on"] if r not in h["order"][tried:] and r not in h["found"]]

    def hunt_apply(self):
        return self._switch(self.hunt_wanted())

    def hunt_left(self):
        """About how many tests are still to come, with this one."""
        h = self.settings["hunt"]
        halves = max(h["bad"] - h["good"] - 1, 0).bit_length()
        last = len(h["order"]) > 1      # whether the rest works without the mod that was found
        return {"none": 1 + halves + last, "half": halves + last, "rest": 1}.get(h["step"], 0)

    def hunt_answer(self, broken):
        """Note how the test went and work out the next one."""
        h = json.loads(json.dumps(self.settings["hunt"]))
        h["past"].append({x: y for x, y in self.settings["hunt"].items() if x != "past"})
        if h["step"] == "none" and broken:
            h["step"] = "kept"          # it isn't any of the mods that were tested
        elif h["step"] == "rest" and not broken:
            h["step"] = "done"
        else:
            if h["step"] == "half":
                h["bad" if broken else "good"] = (h["good"] + h["bad"]) // 2
            elif h["step"] == "rest":
                h["bad"] = len(h["order"])
            h["step"] = "half"
            if h["bad"] - h["good"] == 1:
                h["found"].append(h["order"].pop(h["good"]))
                h["step"] = "rest" if h["good"] < len(h["order"]) else "done"
        self._remember(hunt=h)

    def hunt_back(self):
        """Take back the last answer."""
        h = self.settings["hunt"]
        self._remember(hunt=dict(h["past"][-1], past=h["past"][:-1]))

    def hunt_end(self, keep_off=False):
        """Put the mods back as they were, without the broken ones if keep_off."""
        h = self.settings["hunt"]
        problems = self._switch([r for r in h["on"] if not (keep_off and r in h["found"])])
        if not problems:
            self._remember(hunt=None)
        return problems

    # sharing the list
    def shareable(self):
        """(repos anyone can get, {repo: why it's left out}). Asks GitHub, so not for the UI thread."""
        have = [r for r, m in self.mods.items() if m["installed"]]
        left = {r: "added from this PC" for r in have if is_local(r)}
        ask = [r for r in have if r not in left]
        with ThreadPoolExecutor(8) as workers:
            public = [r for r, seen in zip(ask, workers.map(is_public, ask)) if seen]
        left.update({r: "private, or GitHub couldn't be reached" for r in ask if r not in public})
        return public, left

    def write_list(self, path, repos):
        """Only what's needed to get the same mods: no folders, no settings, nothing about this PC."""
        mods = []
        for repo in repos:
            m = self.mods[repo]
            mods.append({"repo": repo, **({"file": m["pattern"]} if m["pattern"] else {}),
                         **({"prerelease": True} if m["prerelease"] else {})})
        try:
            Path(path).write_text(json.dumps({"app": APP, "format": 1, "mods": mods}, indent=1), "utf-8")
        except OSError as e:
            raise AppError(f"Couldn't save the list: {e.strerror or e}") from None

    def install_list(self, wanted, say=lambda text: None, progress=lambda done, total: None):
        """Install mods from a shared list. Returns (installed repos, {repo: what went wrong})."""
        good, bad = [], {}
        for i, item in enumerate(wanted, 1):
            repo = item["repo"]
            say(f"Installing {repo} ({i} of {len(wanted)})...")
            try:
                known = next((r for r in self.mods if r.lower() == repo.lower()), None)
                repo = known or self.add(repo)
                if not known:
                    self.mods[repo].update(pattern=item["file"], prerelease=item["prerelease"])
                self.check(repo)
                if self.mods[repo]["error"]:
                    raise AppError(self.mods[repo]["error"])
                self.apply(self.prepare(repo, None, progress))
                good.append(repo)
            except AppError as e:
                bad[repo] = str(e)
            except Exception as e:      # one bad mod shouldn't stop the rest
                LOG.exception("Installing %s", repo)
                bad[repo] = f"Unexpected problem: {e!r}"
        return good, bad

    def uninstall(self, repo, forget=False):
        self._unpause(repo)
        with self.lock:
            mod = self.mods[repo]
            left = []
            if mod["installed"]:
                try:
                    for f in mod["installed"]["files"]:
                        if not mod["enabled"] and switchable(f):
                            off(f["path"]).unlink(missing_ok=True)
                        elif self._edited(f):
                            left.append(Path(f["path"]).name)
                        else:
                            self._remove_file(f)
                except OSError as e:
                    raise AppError(f"Couldn't remove a file. Close the game and try again.\n{e}") from None
                mod.update(installed=None, previous=None, enabled=True, skip=None, fetched=None)
                shutil.rmtree(self.dir_for(repo), ignore_errors=True)
            if forget:
                del self.mods[repo]
            self.save()
            msg = f"{title_of(repo)} removed."
            return msg + (" Left your edited settings: " + ", ".join(left) + "." if left else "")

    # finding mods that were there before this app
    def find_local(self):
        """Mod files in the game's folders that this app isn't managing yet."""
        where = folders(self.settings)
        game = where["game"]
        rows, seen = [], set()
        done = {norm(game)}     # places already searched
        present, report = set(), {"places": [], "tracked": 0, "disabled": 0}

        def walk(root):
            """Files under root. Linked folders are followed unless that would repeat something."""
            top = os.path.realpath(root)
            been = {top}
            stack = [str(root)]
            while stack:
                here, names, dirs = stack.pop(), [], []
                try:
                    with os.scandir(here) as found:
                        for x in found:
                            if not x.is_dir():
                                names.append(x.name)
                                continue
                            if x.name.lower() in SKIP_DIRS or (norm(x.path) in done and here != x.path):
                                continue
                            info = x.stat(follow_symlinks=False)
                            if x.is_symlink() or getattr(info, "st_file_attributes", 0) & 0x400:
                                real = os.path.realpath(x.path)
                                a, b = norm(real) + os.sep, norm(top) + os.sep
                                if real in been or a.startswith(b) or b.startswith(a):
                                    continue
                                been.add(real)
                            dirs.append(x.path)
                except OSError:
                    continue
                stack += sorted(dirs, reverse=True)
                # Disabled files are listed under their normal name.
                yield from sorted({Path(here) / (n[:-len(OFF)] if n.lower().endswith(OFF) else n)
                                   for n in names})

        def take(name, files):
            files = [f for f in files if norm(f) not in seen]
            seen.update(norm(f) for f in files)
            free = [f for f in files if not self.owner_of(f)]
            report["tracked"] += len(files) - len(free)
            if free:
                rows.append({"name": name, "files": free, "repo": "", "match": None, "options": [],
                             "folder": self.short(free[0].parent), "note": "Not found on GitHub"})
            return len(files)

        def gather(root, whole_game=False):
            count, groups = 0, {}
            for p in walk(root):
                ext = p.suffix.lower()
                present.add(p.name.lower())
                above = [x.lower() for x in p.relative_to(root).parts[:-1]]
                if ext not in PLUGIN_EXT | SCAN_SCRIPT_EXT | {".dll"} or norm(p) in seen:
                    continue
                if "disabled" in above:
                    report["disabled"] += 1
                    seen.add(norm(p))
                elif ext in PLUGIN_EXT or (
                        ext == ".dll" and (not whole_game or p.name.lower() in LOADER_FILES)):
                    count += take(p.name, [p])
                elif ext in SCAN_SCRIPT_EXT and ("scripts" in above or not whole_game):
                    # A script mod is a file, or a folder, directly inside a scripts folder.
                    i = len(above) - above[::-1].index("scripts") if "scripts" in above else 0
                    parts = p.relative_to(root).parts
                    groups.setdefault(parts[:i + 1], []).append(p)
            for key, files in groups.items():
                count += take(key[-1], files)
            return count

        places = [where[x] for x in ("plugins", "scripts", "mods")]
        places += [b / d for b in (game, game / "bin") for d in sorted(KNOWN_DIRS) if (b / d).is_dir()]
        places += [Path(x) for x in self.settings.get("extra", [])]
        bases = [os.environ[b] for b in ("LOCALAPPDATA", "APPDATA") if os.environ.get(b)]
        if not WINDOWS:
            bases += [Path.home() / ".local/share", Path.home() / ".config"]
        for base in bases:
            for name in APPDATA_NAMES:
                for sub in ("mods", "plugins", "scripts"):
                    if (Path(base) / name / sub).is_dir():
                        places.append(Path(base) / name / sub)
        unused = ignored_mods(where)
        if unused and norm(unused) not in map(norm, self.settings.get("extra", [])):
            done.add(norm(unused))      # also keeps the search of the whole folder out of it
            report["unused"] = str(unused)
        for place in places:
            if norm(place) not in done:
                done.add(norm(place))
                report["places"].append(
                    (str(place), gather(place) if place.is_dir() else None))
        report["places"].append((str(game) + " (everything else)", gather(game, True)))
        for p in {*game.glob("*"), *where["loader"].glob("*")}:
            # The game ships DLLs with these names too, so only list ones that link to a repo.
            if p.is_file() and p.suffix.lower() == ".dll" and p.stem.lower() in PROXY_DLLS and self.look(p)["links"]:
                take(p.name, [p])
        self.present, self.report = present, report
        return rows

    def short(self, path):
        try:
            rel = Path(path).relative_to(expand(self.settings["game"]))
            return "root folder" if str(rel) == "." else str(rel)
        except ValueError:
            return str(path)

    def report_text(self):
        lines = [f"{path}: " + ("folder doesn't exist" if n is None else f"{n} mod file{'s' * (n != 1)}")
                 for path, n in self.report["places"]]
        for key, text in (("tracked", "already on your list"), ("disabled", "in a disabled folder")):
            if self.report[key]:
                lines.append(f"Not shown: {self.report[key]} {text}")
        if self.report.get("unused"):
            lines.append(f"Not searched: {self.report['unused']}, because your launcher uses {self.settings['dlls']}")
        return "\n".join(lines)

    def scan(self, say=lambda text: None):
        say("Looking through your folders...")
        self._load_cache()
        rows = self.find_local()
        ctx = self._scan_begin()
        count = [0]

        def step(row, fn):
            try:
                fn(row, ctx)
            except AppError as e:
                row["note"] = str(e)
            with ctx["lock"]:
                count[0] += 1
                say(f"Identifying mods, {count[0]} of {len(rows)} checked...")
        try:
            with ThreadPoolExecutor(SCAN_WORKERS) as pool:
                list(pool.map(lambda r: step(r, self._scan_row), rows))
                # Searching GitHub is the slow part, so only names that are still unknown get searched.
                claimed = {norm(f["path"]) for r in rows if r["match"] for f in r["match"]["files"]}
                left = [r for r in rows if r.get("search") and not all(norm(f) in claimed for f in r["files"])]
                count[0] = len(rows) - len(left)
                list(pool.map(lambda r: step(r, self._search_row), left))
            for row in rows:
                self._settle(row, ctx)
        finally:
            shutil.rmtree(ctx["dir"], ignore_errors=True)
            self._save_cache()
        # When some of a mod's files give its version, the rest just belong to it.
        dated = {r["repo"].lower() for r in rows if r["match"] and r["match"]["rel"]}
        for r in rows:
            if r["match"] and not r["match"]["rel"] and r["repo"].lower() in dated:
                r.update(part=r["repo"], note=f"Part of {r['repo']}", match=None, repo="")
        claimed = {norm(f["path"]): r["repo"] for r in rows if r["match"] for f in r["match"]["files"]}
        for r in rows:
            owner = {claimed.get(norm(f)) for f in r["files"]}
            if not r["match"] and len(owner) == 1 and None not in owner:
                r["part"] = owner.pop()
                r["note"] = f"Part of {r['part']}"
        self.group_rows(rows)
        return rows

    def _scan_row(self, row, ctx):
        """Try everything that needs no search: loader names, your list, and links in the files."""
        stem = row_stem(row)
        if loaders := loader_repos(row["name"], self.present):
            self._scan_loader(row, loaders, ctx)
            return
        links = []
        for f in row["files"][:20]:
            for x in [actual(f), *(f.with_suffix(e) for e in CONFIG_EXT)]:
                if x.is_file():
                    links += [k for k in self.look(x)["links"] if k not in links]
        listed = [r for r in self.mods if not is_local(r) and similar(r.split("/")[1], stem)]
        near = [k for k in links if similar(k.split("/")[1], stem)]
        row["options"] = list(dict.fromkeys(listed + near + links))[:4]
        # One clear link inside the file is good evidence even without a version match.
        row["sure"] = (near or (links if len(links) == 1 else []))[:1]
        if not self._try(row, row["options"], ctx):
            row["search"] = squash(stem) not in GENERIC_NAMES and stem.lower() not in PROXY_DLLS

    def _search_row(self, row, ctx):
        name = row_stem(row)
        key, now = name.lower(), time.time()
        old = self.cache["search"].get(key)
        if not old or now - old[0] > (7 if old[1] else 1) * 86400:
            self._wait_turn(ctx)
            old = self.cache["search"][key] = [now, search_repos(name)]
        more = [r for r in old[1] if r not in row["options"]]
        row["options"] = row["options"] + more
        self._try(row, more, ctx)

    @staticmethod
    def _wait_turn(ctx):
        """GitHub allows 10 searches a minute without a token and 30 with one."""
        limit = 28 if github_token() else 9
        while True:
            with ctx["lock"]:
                now = time.time()
                turns = SEARCH_TIMES[:] = [t for t in SEARCH_TIMES if now - t < 61]
                if len(turns) < limit:
                    SEARCH_TIMES.append(now)
                    return
                wait = 61 - (now - turns[0])
            time.sleep(max(wait, 0.1))

    def _settle(self, row, ctx):
        sure = row.get("sure")
        if row["match"] or row.get("part"):
            return
        if sure and ctx["checked"].get(sure[0]):
            self._assign(row, sure[0], ctx["checked"][sure[0]], None)
        elif row["options"] and row["note"] == "Not found on GitHub":
            row["note"] = "Possible match, pick it below"

    # what earlier scans learned, so the next one is quick
    def _load_cache(self):
        try:
            saved = json.loads((self.data / "scan-cache.json").read_text("utf-8"))
            self.cache = {k: dict(saved[k]) for k in ("files", "zips", "search")}
        except (OSError, ValueError, KeyError, TypeError):
            self.cache = {"files": {}, "zips": {}, "search": {}}

    def _save_cache(self):
        """Keep only recent entries. Losing this file is harmless."""
        try:
            out = {k: dict(list(v.items())[-n:]) for (k, v), n in zip(self.cache.items(), (5000, 400, 1000))}
            tmp = self.data / "scan-cache.tmp"
            tmp.write_text(json.dumps(out), "utf-8")
            os.replace(tmp, self.data / "scan-cache.json")
        except (OSError, RuntimeError):
            pass

    def look(self, path):
        """Size, checksums and GitHub links of a local file. Unchanged files are read only once."""
        path = Path(path)
        st, key = path.stat(), norm(path)
        old = self.cache["files"].get(key)
        if old and old["stamp"] == [st.st_size, st.st_mtime_ns]:
            return old
        if st.st_size <= 200 * 1024 ** 2:
            data = path.read_bytes()
            crc, sha, links = zlib.crc32(data), hashlib.sha256(data).hexdigest(), links_in(data)
        else:
            crc, sha, links = 0, sha_file(path), []
            with open(path, "rb") as f:
                while chunk := f.read(1 << 20):
                    crc = zlib.crc32(chunk, crc)
        out = {"stamp": [st.st_size, st.st_mtime_ns], "id": [st.st_size, crc], "sha": sha, "links": links}
        self.cache["files"].pop(key, None)
        self.cache["files"][key] = out
        return out

    @staticmethod
    def group_rows(rows):
        """Give rows that look like one mod the same "group" number."""
        groups = {}     # number: [repo or None, shortest name]
        by_repo = {}
        for row in rows:
            repo = (row["repo"] or row.get("part") or "").lower()
            if repo:
                n = by_repo.setdefault(repo, len(by_repo))
                old = groups.get(n)
                groups[n] = [repo, min(old[1], row_stem(row), key=len) if old else row_stem(row)]
                row["group"] = n
        for row in sorted((r for r in rows if not (r["repo"] or r.get("part"))),
                          key=lambda r: len(row_stem(r))):
            stem = row_stem(row)
            near = [n for n, (repo, name) in groups.items()
                    if same_mod_name(name, stem) or (repo and same_mod_name(repo.split("/")[1], stem))]
            if len(near) == 1:      # two candidates would be a coin toss, so leave it alone
                row["group"] = near[0]
                if groups[near[0]][0]:
                    row["note"] = "Grouped by similar name"
            else:
                row["group"] = len(groups)
                groups[row["group"]] = [None, stem]

    @staticmethod
    def group_summary(group):
        """(repo, result text) for a whole group, going by its oldest identified file."""
        known = [r for r in group if r["match"]]
        if not known:
            notes = [r["note"] for r in group if r["note"] != "Not found on GitHub"]
            return "", notes[0] if notes else group[0]["note"]
        row = min(known, key=lambda r: r["match"]["rel"]["date"] if r["match"]["rel"] else "")
        return row["repo"], row["note"]

    def _scan_loader(self, row, repos, ctx):
        """VISE and ViceHook files are recognised by name, so only the version is in question."""
        row["options"] = repos
        try:
            if self._try(row, repos, ctx):
                return
        except AppError as e:
            row.update(part=repos[0], note=f"Part of {repos[0]}, but: {e}")
            return
        if info := ctx["checked"].get(repos[0]):
            self._assign(row, repos[0], info, None)
        else:
            row.update(part=repos[0], note=f"Part of {repos[0]}, but its page isn't available")

    def identify(self, rows, text):
        """Check one row, or a group of rows, against a repo the user typed."""
        rows = rows if isinstance(rows, list) else [rows]
        repo = parse_repo(text)
        self._load_cache()
        ctx = self._scan_begin()
        try:
            hits = [self._try(row, [repo], ctx, strict=True) for row in rows]
            for row, hit in zip(rows, hits):
                if any(hits) and not hit:
                    row.update(repo="", match=None, note="Grouped by similar name")
                elif not hit:
                    self._assign(row, repo, ctx["checked"][repo], None)
        finally:
            shutil.rmtree(ctx["dir"], ignore_errors=True)
            self._save_cache()

    def _scan_begin(self):
        return {"dir": Path(tempfile.mkdtemp(prefix="work-", dir=self.data)), "checked": {},
                "bytes": 0, "lock": threading.Lock(), "once": {}}

    @staticmethod
    def _once(ctx, key, fn):
        """Run fn once per scan even when several mods need the same answer."""
        with ctx["lock"]:
            slot = ctx["once"].setdefault(key, {"lock": threading.Lock()})
        with slot["lock"]:
            if "value" not in slot:
                try:
                    slot["value"] = fn(), None
                except AppError as e:
                    slot["value"] = None, str(e)
        value, problem = slot["value"]
        if problem:
            raise AppError(problem)
        return value

    def _repo_info(self, repo):
        releases = fetch_releases(repo)
        latest = fetch_latest(repo, releases=releases)
        return {"latest": latest, "releases": releases or [latest]}

    def _try(self, row, repos, ctx, strict=False):
        """Assign the row to the first repo with a release containing exactly this file."""
        for repo in repos:
            try:
                info = self._once(ctx, ("repo", repo.lower()), lambda: self._repo_info(repo))
            except AppError as e:
                if strict or "limit" in str(e) or "reach" in str(e):
                    raise
                info = None
            ctx["checked"][repo] = info
            hit = info and self._match(row["files"], info["releases"], ctx)
            if hit:
                self._assign(row, repo, info, hit)
                return True
        return False

    def _match(self, mains, releases, ctx, repo=None):
        """The release these files came from. repo: the mod they already belong to, if any."""
        seen = {f: self.look(actual(f)) for f in mains}
        for rel in releases:                # cheap: GitHub's own fingerprints
            for a in rel["assets"]:
                if len(mains) == 1 and a["digest"] == "sha256:" + seen[mains[0]]["sha"]:
                    return {"rel": rel, "asset": a, "files": [], "wrong": 0}
        ids = {f: x["id"] for f, x in seen.items()}
        names = {f.name.lower() for f in mains}
        best, useful, misses = None, set(), 0
        for rel in releases[:SCAN_RELEASES]:
            assets = sorted((a for a in rel["assets"] if score_asset(a["name"]) > 0),
                            key=lambda a: -score_asset(a["name"]))[:3]
            if not rel["assets"]:
                assets = [choose_asset(rel)]
            # Once we know which download holds this mod, only look at that one in older versions.
            assets = [a for a in assets if asset_pattern(a["name"]) in useful] or assets
            named = False
            for a in assets:
                stage = self._listing(a, ids.values(), ctx)
                if not stage:
                    continue
                if any(p.rsplit("/", 1)[-1].lower() in names for p in stage):
                    useful.add(asset_pattern(a["name"]))
                    named = True
                hit = self._compare(ids, stage, repo)
                if hit and (best is None or hit[0] < best[0]):
                    best = (hit[0], {"rel": rel, "asset": a, "files": hit[1], "wrong": hit[0]})
                    if not hit[0]:
                        return best[1]
            misses = 0 if named or best else misses + 1
            if misses == 3:     # three versions without a file of this name: wrong repo
                break
        return best and best[1]

    def _listing(self, asset, wanted, ctx):
        """{path: [size, checksum]} of a release download, or None if it can't be read."""
        key = str(asset["id"])
        if key in self.cache["zips"]:
            return self.cache["zips"][key]
        name = asset["name"].lower()
        archive = is_packed(name)
        if not archive and asset["size"] and asset["size"] not in [size for size, _ in wanted]:
            return None         # a single file of another size can't be the same file

        def read():
            if name.endswith(".zip"):
                try:
                    return zip_listing(RemoteFile(asset["url"]))
                except (OSError, ValueError, KeyError, zipfile.BadZipFile, AppError):
                    pass        # fall back to downloading it
            return self._download_listing(asset, ctx)
        found = self._once(ctx, ("asset", key), read)
        if found and asset["size"]:
            self.cache["zips"][key] = found
        return found

    def _download_listing(self, asset, ctx):
        with ctx["lock"]:
            if asset["size"] > SCAN_FILE_LIMIT or ctx["bytes"] + asset["size"] > SCAN_TOTAL_LIMIT:
                return None
            ctx["bytes"] += asset["size"]

        def watch(done, total):
            if done > SCAN_FILE_LIMIT:
                raise AppError("Too big to compare")
        box = Path(tempfile.mkdtemp(dir=ctx["dir"]))
        try:
            got = download(asset, box, watch)
            if got.name.lower().endswith(".zip"):
                return zip_listing(got)
            out = box / "files"
            out.mkdir()
            if not unpack(got, out):
                shutil.copy(got, out / got.name)
            return {p.relative_to(out).as_posix(): [p.stat().st_size, zlib.crc32(p.read_bytes())]
                    for p in out.rglob("*") if p.is_file()}
        except (AppError, OSError, zipfile.BadZipFile):
            return None
        finally:
            shutil.rmtree(box, ignore_errors=True)

    def _compare(self, ids, stage, repo=None):
        """(number of differing files, file entries) if this release holds a main file."""
        by_id = {tuple(v): PurePosixPath(p) for p, v in stage.items()}
        if not any(tuple(v) in by_id for v in ids.values()):
            return None
        entries, wrong = {}, sum(tuple(v) not in by_id for v in ids.values())
        for main, code in ids.items():
            if tuple(code) not in by_id:
                continue
            origin = by_id[tuple(code)].parent
            for p, shipped in stage.items():
                p = PurePosixPath(p)
                try:
                    here = main.parent / p.relative_to(origin)
                except ValueError:
                    continue
                now = actual(here)
                if DOC_RE.match(p.name) or not now.is_file() or self.owner_of(here, but=repo):
                    continue
                mine = self.look(now)
                same = mine["id"] == list(shipped)
                if same or here.suffix.lower() in CONFIG_EXT:
                    # A blank fingerprint marks settings the user has changed.
                    entries[norm(here)] = {"path": str(here), "sha": mine["sha"] if same else "",
                                           "original": None}
                elif here.suffix.lower() in PLUGIN_EXT | SCRIPT_EXT | {".dll"} and here not in ids:
                    wrong += 1
        return wrong, list(entries.values())

    def _assign(self, row, repo, info, hit):
        files = {norm(f["path"]): f for f in (hit["files"] if hit else [])}
        for f in row["files"]:
            files.setdefault(norm(f), {"path": str(f), "sha": self.look(actual(f))["sha"], "original": None})
            for ext in CONFIG_EXT:
                c = f.with_suffix(ext)
                if c.is_file() and not self.owner_of(c):
                    # No known original, so treat it as edited: never overwritten or deleted.
                    files.setdefault(norm(c), {"path": str(c), "sha": "", "original": None})
        latest = info["latest"]
        row.update(repo=repo, match={"latest": latest, "rel": hit and hit["rel"],
                                     "asset": hit and hit["asset"], "files": list(files.values())})
        if not hit:
            row["note"] = f"Version unknown, latest is {latest['label']}"
        elif hit["rel"]["id"] == latest["id"] or hit["rel"]["date"] > latest["date"]:
            row["note"] = f"Up to date ({hit['rel']['label']})"
        else:
            row["note"] = f"Update available ({hit['rel']['label']} to {latest['label']})"
        if all(actual(f) != f for f in row["files"]):
            row["note"] += ", disabled"

    def adopt(self, rows):
        """Start managing scanned mods. Changes no game files."""
        groups, skipped, extras, home = {}, [], {}, {}
        repos = {r["group"]: r["repo"].lower() for r in rows if r["match"]}
        for row in rows:
            low = repos.get(row["group"], "")
            for f in row["files"]:
                home[norm(f)] = low
            if row["match"]:
                groups.setdefault(row["repo"].lower(), []).append(row)
            elif low:
                extras.setdefault(low, []).extend(row["files"])
        with self.lock:
            for low, group in groups.items():
                repo = next((r for r in self.mods if r.lower() == low), None)
                if repo and self.mods[repo]["installed"] and self.mods[repo]["installed"]["files"]:
                    skipped.append(repo)
                    continue
                repo = repo or self.add(group[0]["repo"])
                known = [g["match"] for g in group if g["match"]["rel"]]
                # If files disagree, assume the older version so an update is offered.
                pick = min(known, key=lambda m: m["rel"]["date"]) if len(known) == len(group) else None
                files = {norm(f["path"]): f for g in group for f in g["match"]["files"]
                         if home.get(norm(f["path"]), low) == low}      # not ones the user separated
                for f in extras.get(low, []):
                    # Only the name suggests these belong, so updates never delete them.
                    files.setdefault(norm(f), {"path": str(f), "sha": sha_file(actual(f)),
                                               "original": None, "loose": True})
                on = [f for f in files.values() if switchable(f) and Path(f["path"]).is_file()]
                if on:      # partly switched off: manage only what's active
                    files = {k: f for k, f in files.items() if Path(f["path"]).is_file()}
                rel = pick and pick["rel"]
                mod = self.mods[repo]
                mod.update(latest=group[0]["match"]["latest"], error=None, skip=None, previous=None,
                           enabled=bool(on), installed={
                               "id": rel["id"] if rel else "?", "label": rel["label"] if rel else "unknown",
                               "date": rel["date"] if rel else "", "adopted": True,
                               "asset_id": pick["asset"]["id"] if rel and rel["assets"] else None,
                               "files": list(files.values())})
                if rel and rel["assets"] and not mod["pattern"]:
                    try:
                        choose_asset(rel)
                    except NeedsAssetChoice:
                        mod["pattern"] = asset_pattern(pick["asset"]["name"])
            self.save()
        done = len(groups) - len(skipped)
        return f"Now tracking {done} existing mod{'s' * (done != 1)}." + (
            " Already managed: " + ", ".join(skipped) + "." if skipped else "")

    def mark_installed(self, repo):
        with self.lock:
            mod = self.mods[repo]
            latest = mod["latest"]
            if not latest:
                raise AppError("Check for updates first.")
            files = []
            for f in mod["installed"]["files"] if mod["installed"] else []:
                if actual(f["path"]).is_file():     # the user replaced these, so note them afresh
                    files.append(dict(f, sha=sha_file(actual(f["path"]))) if switchable(f) else f)
            mod.update(previous=None, skip=None, fetched=None, installed={
                "id": latest["id"], "label": latest["label"], "date": latest["date"],
                "asset_id": None, "adopted": True, "files": files})
            self.save()
            return f"{title_of(repo)} is kept as it is." if is_local(repo) else \
                f"{repo} marked as installed at {latest['label']}. You'll be told about newer versions."


# -------------------------------------------------------- release notes ----

INLINE_RE = re.compile(r"""
    (?P<esc>\\[\\`*_{}\[\]()\#+\-.!|<>~])
  | (?P<tick>`+)(?P<code>.+?)(?P=tick)(?!`)
  | \[(?P<text>(?:[^\[\]]|\[[^\[\]]*\])*)\]\((?P<href>[^\s)]*(?:\([^\s)]*\)[^\s)]*)?)(?:\s+["'][^"']*["'])?\)
  | <?(?P<url>https?://[^\s<>]*[^\s<>.,;:!?'")\]*_])>?
  | \*\*(?P<b1>\S(?:.*?\S)?)\*\* | (?<!\w)__(?P<b2>\S(?:.*?\S)?)__(?!\w)
  | ~~(?P<strike>\S.*?)~~
  | (?<![\w*])\*(?P<i1>[^\s*](?:[^*]*[^\s*])?)\*(?![\w*]) | (?<!\w)_(?P<i2>[^\s_](?:[^_]*[^\s_])?)_(?!\w)
  | (?<![\w/@.])@(?P<user>[A-Za-z0-9][A-Za-z0-9-]*)
  | (?<![\w&/])\#(?P<issue>\d+)\b
""", re.X)
EMOJI_RE = re.compile("[\U0001F000-\U0001FAFF\U000E0000-\U000E007F\u2600-\u27BF\u2B00-\u2BFF\uFE0F\u200D\u20E3]+ ?")


def short_url(url):
    """github.com/a/b/pull/12 reads better as #12."""
    m = re.match(r"https?://github\.com/([^/]+/[^/]+)/(pull|issues|commit|compare|releases/tag)/([^/?#]+)", url)
    if m:
        kind, last = m[2], urllib.parse.unquote(m[3])
        return "#" + last if kind in ("pull", "issues") else last[:7] if kind == "commit" \
            else last.replace("...", " to ")
    text = re.sub(r"^https?://(www\.)?", "", url).rstrip("/")
    return text if len(text) <= 60 else text[:57] + "..."


def inline(text, repo="", tags=()):
    """Split one line of Markdown into (text, tags, link) pieces."""
    out, at = [], 0

    def plain(t):
        if t:
            out.append((t, tags, None))
    for m in INLINE_RE.finditer(text):
        plain(text[at:m.start()])
        at = m.end()
        if m["esc"]:
            plain(m["esc"][1])
        elif m["code"]:
            out.append((m["code"].strip() or m["code"], tags + ("mono",), None))
        elif m["href"] is not None:
            link = m["href"] if re.match(r"https?://", m["href"], re.I) else None
            for t, more, _ in inline(m["text"], "", tags):
                out.append((short_url(t) if t.startswith("http") else t, more, link))
        elif m["url"]:
            out.append((short_url(m["url"]), tags, m["url"]))
        elif m["user"]:
            out.append(("@" + m["user"], tags, "https://github.com/" + m["user"]))
        elif m["issue"]:
            out.append(("#" + m["issue"], tags, f"https://github.com/{repo}/issues/{m['issue']}" if repo else None))
        else:
            for key, tag in (("b1", "bold"), ("b2", "bold"), ("i1", "italic"), ("i2", "italic"), ("strike", "strike")):
                if m[key]:
                    out += inline(m[key], repo, tags + (tag,))
    plain(text[at:])
    return out


def render_notes(text, repo=""):
    """Turn GitHub release notes into [(text, tags, link)] ready for the window."""
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\t", "    ")
    text = re.sub(r"<!--.*?-->", "", text, flags=re.S)
    text = re.sub(r"</summary>", "</summary>\n", text, flags=re.I)
    out, fence, table, lines = [], None, [], []

    def add(pieces, block):
        pieces = [(t, (block,) + tags, link) for t, tags, link in pieces if t]
        if any(t.strip() for t, _, _ in pieces):
            out.extend(pieces + [("\n", (block,), None)])

    def gap():
        if out and out[-1][1] != ("gap",):
            out.append(("\n", ("gap",), None))

    def flush_table():
        rows = [[c.strip() for c in re.split(r"(?<!\\)\|", x.strip().strip("|"))] for x in table]
        table.clear()
        rows = [x for x in rows if not all(re.fullmatch(r":?-+:?", c or "-") for c in x)]
        if not rows:
            return
        head, body = rows[0], rows[1:]
        if not body:
            add(inline("   ".join(head), repo), "p")
        for row in body:    # columns don't fit a narrow pane, so each row becomes a bullet
            pieces = [("\u2022  ", ("sign",), None)] + inline(row[0], repo, ("bold",))
            for name, cell in list(zip(head[1:], row[1:])):
                if cell:
                    pieces += [("   " + name + ": " if name else "   ", ("dim",), None)] + inline(cell, repo)
            add(pieces, "li0")
        gap()

    for raw in text.split("\n"):
        mark = re.match(r"\s*(`{3,}|~{3,})", raw)
        if fence:
            if mark and mark[1].startswith(fence):
                fence = None
                gap()
            else:
                out.append((raw + "\n", ("pre",), None))
            continue
        if mark:
            flush_table() if table else None
            fence = mark[1]
            gap()
            continue
        line = re.sub(r"!\[[^\]]*\]\([^)]*\)|<img\b[^>]*>", "", raw)            # pictures and badges
        line = re.sub(r"\[\s*\]\([^)]*\)", "", line)                          # links that only held a picture
        line = re.sub(r"<summary>(.*?)</summary>", r"**\1**", line, flags=re.I)
        line = re.sub(r"</?(b|strong)>", "**", line, flags=re.I)
        line = re.sub(r"</?(code|kbd)>", "`", line, flags=re.I)
        line = re.sub(r"<h[1-6][^>]*>(.*?)</h[1-6]>", r"## \1", line, flags=re.I)
        line = re.sub(r"<li[^>]*>", "- ", line, flags=re.I)
        line = re.sub(r"<a\b[^>]*href=[\"']([^\"']+)[\"'][^>]*>(.*?)</a>", r"[\2](\1)", line, flags=re.I)
        line = re.sub(r"</?[a-z][a-z0-9]*(\s[^<>]*)?/?>", "", line, flags=re.I)
        line = EMOJI_RE.sub("", html.unescape(line)).replace("\u00a0", " ").rstrip()
        bare = line.strip()
        if bare.startswith("|") and bare.count("|") > 1:
            table.append(bare)
            continue
        if table:
            flush_table()
        if not bare or bare == "**" * (len(bare) // 2):
            gap()
        elif m := re.match(r"(#{1,6})\s+(.*?)\s*#*$", bare):
            gap()
            add(inline(m[2], repo), "h1" if len(m[1]) == 1 else "h2" if len(m[1]) == 2 else "h3")
        elif re.fullmatch(r"=+|(\*\s*){3,}|(-\s*){3,}|(_\s*){3,}", bare):
            # Under a line of text this marks a heading, otherwise it's a divider.
            start = len(out) - 1
            while start > 0 and out[start - 1][0] != "\n":
                start -= 1
            if out and set(bare) <= {"=", "-"} and " " not in bare and out[-1] == ("\n", ("p",), None):
                out[start:] = [(t, ("h1" if bare[0] == "=" else "h2",) + tags[1:], u) for t, tags, u in out[start:]]
            else:
                gap()
        elif m := re.match(r"(\s*)([-*+]|\d+[.)])\s+(.*)", line):
            level = min(len(m[1]) // 2, 3)
            body, sign = m[3], "\u2022" if len(m[2]) == 1 else m[2]
            if box := re.match(r"\[([ xX])\]\s+", body):
                body, sign = body[box.end():], "\u2013" if box[1] == " " else "\u2713"
            add([(sign + "  ", ("sign",), None)] + inline(body, repo) if body else [], f"li{level}")
        elif bare.startswith(">"):
            body = bare.lstrip("> ")
            if m := re.fullmatch(r"\[!(\w+)\]", body):
                add([(m[1].capitalize(), ("bold",), None)], "quote")
            else:
                add(inline(body, repo), "quote")
        elif line.startswith("  ") and out and out[-1][1] and out[-1][1][0].startswith("li"):
            add(inline(bare, repo), "more" + out[-1][1][0][2:])      # a bullet's next line
        else:
            add(inline(bare, repo), "p")
    if table:
        flush_table()
    while out and out[-1][1] == ("gap",):
        out.pop()
    while out and out[0][1] == ("gap",):
        out.pop(0)
    return out


# ------------------------------------------------------------- drawing ----

def rgb(color):
    return tuple(int(color[i:i + 2], 16) for i in (1, 3, 5))


def png(w, h, pixel, wide=0, tall=0):
    """A small PNG from pixel(x, y) -> (r, g, b, a), so no image files or libraries are needed.

    wide and tall repeat the middle column and row, giving a big picture for little work.
    """
    lines = [[bytes(pixel(x + .5, y + .5)) for x in range(w)] for y in range(h)]
    if wide > w:
        lines = [x[:w // 2] + [x[w // 2]] * (wide - w) + x[w // 2:] for x in lines]
        w = wide
    if tall > h:
        lines = lines[:h // 2] + [lines[h // 2]] * (tall - h) + lines[h // 2:]
        h = tall
    rows = b"".join(b"\0" + b"".join(x) for x in lines)

    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0)) \
        + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b"")


def box_edge(x, y, w, h, r):
    """Distance to the edge of a rounded box. Negative inside."""
    dx, dy = abs(x - w / 2) - w / 2 + r, abs(y - h / 2) - h / 2 + r
    return (max(dx, 0) ** 2 + max(dy, 0) ** 2) ** .5 + min(max(dx, dy), 0) - r


def stroke(x, y, points):
    """Distance to a line drawn through the points."""
    best = 1e9
    for (ax, ay), (bx, by) in zip(points, points[1:]):
        dx, dy = bx - ax, by - ay
        t = max(0, min(1, ((x - ax) * dx + (y - ay) * dy) / (dx * dx + dy * dy)))
        best = min(best, ((x - ax - t * dx) ** 2 + (y - ay - t * dy) ** 2) ** .5)
    return best


def mix(a, b, t):
    t = max(0, min(1, t))
    return tuple(round(p + (q - p) * t) for p, q in zip(a, b))


def rounded(w, h, r, fill, line=None, pad=0, mark=None, ink="#ffffff", width=1.0, back=None, wide=0, tall=0):
    """Rounded box image. pad adds clear space on the right, mark draws a line on top.

    back fills the corners with a solid colour, which draws much faster than see-through ones.
    """
    f, e, i = rgb(fill), rgb(line or fill), rgb(ink)

    def pixel(x, y):
        d = box_edge(x, y, w, h, r)
        color = mix(f, e, d + 1.5) if line else f
        if mark:
            color = mix(color, i, width / 2 + .5 - stroke(x, y, mark))
        if back:
            return (*mix(rgb(back), color, .5 - d), 255)
        return (*color, round(255 * max(0, min(1, .5 - d))))
    return png(w + pad, h, pixel, wide, tall)


def icon_png(n):
    """The app's icon: an arrow dropping into a tray."""
    u, top, low, white = n / 64, rgb("#ff6aa6"), rgb("#7a5cff"), (255, 255, 255)
    lines = ([(32, 14), (32, 37)], [(22, 28), (32, 38), (42, 28)], [(16, 38), (16, 49), (48, 49), (48, 38)])

    def pixel(x, y):
        d = box_edge(x, y, n, n, 15 * u)
        ink = min(stroke(x / u, y / u, p) for p in lines) * u
        return (*mix(mix(top, low, (x + y) / (2 * n)), white, 2.7 * u + .5 - ink),
                round(255 * max(0, min(1, .5 - d))))
    return png(n, n, pixel)


# ----------------------------------------------------- log and reports ----

URL_LIMIT = 7000        # GitHub refuses addresses much longer than this


def package_name():
    return "source" if not FROZEN else ".exe" if WINDOWS else "AppImage" if IN_APPIMAGE else ".tar.gz"


def system_name():
    if not WINDOWS:
        try:
            for line in Path("/etc/os-release").read_text("utf-8").splitlines():
                if line.startswith("PRETTY_NAME="):
                    return line.split("=", 1)[1].strip("\"'")
        except (OSError, ValueError):
            pass
        return "Linux"
    build = platform.version()      # Windows 11 still calls itself 10 in some places
    new = build.startswith("10.0.") and build.split(".")[2].isdigit() and int(build.split(".")[2]) >= 22000
    return f"Windows {'11' if new else platform.release()} ({build})"


def start_log(engine):
    """Log to one file in the app's data folder. Each start lists the mods, so names can be hidden later."""
    LOG.setLevel(logging.INFO)
    LOG.propagate = False
    path = engine.data / "log.txt"
    try:
        if path.exists() and path.stat().st_size > 300_000:
            os.replace(path, engine.data / "log-old.txt")
        out = logging.FileHandler(path, encoding="utf-8", errors="replace")
        out.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%Y-%m-%d %H:%M:%S"))
    except OSError:
        out = logging.NullHandler()
    LOG.addHandler(out)
    LOG.info("Started %s %s (%s) on %s", APP, VERSION, package_name(), system_name())
    for repo in list(engine.mods):
        LOG.info("On the list: %s", repo)


def is_public(repo):
    """Can anyone open this repo? Asked without a token. Counts as private when unsure."""
    try:
        req = urllib.request.Request("https://github.com/" + repo, method="HEAD",
                                     headers={"User-Agent": f"GTA6ModManager/{VERSION}"})
        with urllib.request.urlopen(req, timeout=8) as r:
            return r.status == 200
    except (OSError, ValueError):
        return False


class Scrubber:
    """Takes private details out of text before it leaves the PC."""

    def __init__(self, engine, private=()):
        self.words = []         # (pattern, replacement), most specific first
        for i, repo in enumerate(sorted(private), 1):
            name = f"private-mod-{i}"
            self._add(repo, name)
            if len(repo.split("/")[1]) > 3:
                self._add(repo.split("/")[1], name, whole=True)
        for token in {TOKEN["saved"], os.environ.get("GITHUB_TOKEN", "").strip()} - {""}:
            self._add(token, "<token>")
        folders = [(engine.data, "<app data>"), (PROGRAM.parent, "<app folder>"), (Path.home(), "~")]
        if engine.settings["game"]:
            folders.append((expand(engine.settings["game"]), "<launcher folder>"))
        folders += [(Path(x), f"<mod folder {i}>") for i, x in enumerate(engine.settings.get("extra", []), 1)]
        for path, name in sorted(folders, key=lambda x: -len(str(x[0]))):
            if len(path.parts) > 1:
                # Slashes can be either way round, and are doubled inside quoted text.
                parts = [re.escape(x) for x in re.split(r"[\\/]+", str(path).rstrip("\\/"))]
                self.words.append((re.compile(r"[\\/]+".join(parts) + r"(?![\w-])", re.I), name))
        for get, name in ((getpass.getuser, "<user>"), (platform.node, "<pc>")):
            try:
                word = get()
            except (OSError, KeyError, ImportError):
                continue
            if len(word) > 2 and word.lower() not in ("root", "user", "admin", "mods", "game", "games", "windows",
                                                      "linux", "localhost", "steam"):
                self._add(word, name, whole=True)

    def _add(self, word, name, whole=False):
        edge = r"(?<![\w]){}(?![\w])" if whole else "{}"
        self.words.append((re.compile(edge.format(re.escape(word)), re.I), name))

    def clean(self, text):
        for pattern, name in self.words:
            text = pattern.sub(lambda m, name=name: name, text)
        text = re.sub(r"\b(?:gh[a-z]_\w{10,}|github_pat_\w{10,})", "<token>", text)
        text = re.sub(r"(?i)\b(bearer|authorization:?|token=)\s*(?!<)[\w.\-]{10,}", r"\1 <token>", text)
        text = re.sub(r"(https?://)[^\s/@]+@", r"\1", text)                    # name:password@site
        text = re.sub(r"(https?://[^\s?#\"']+)\?[^\s\"')]+", r"\1", text)       # signed download links
        text = re.sub(r"[\w.+-]+@[\w-]+\.[\w.-]+", "<email>", text)
        # Windows user names can have spaces in them.
        text = re.sub(r"(?i)([a-z]:[\\/]+users[\\/]+)(?!<)[^\\/\"'<>:|\n]+(?=[\\/])", r"\1<user>", text)
        return re.sub(r"(?i)([\\/](?:users|home|media)[\\/]+)(?!<)[^\\/\s\"':<>|]+", r"\1<user>", text)


def make_report(engine):
    """{"text": the whole cleaned report, "summary": its first part, "log": the rest, "scrub": Scrubber,
    "public": repos that may be named}. Asks GitHub which repos are public, so not for the UI thread."""
    try:
        log = (engine.data / "log.txt").read_text("utf-8", "replace")
    except OSError:
        log = ""
    repos = set(engine.mods) | set(re.findall(r"^\S+ \S+ INFO On the list: (.+/.+)$", log, re.M))
    ask = sorted(r for r in repos if not is_local(r))   # files from this PC are nobody else's business
    with ThreadPoolExecutor(8) as pool:
        public = {r for r, seen in zip(ask, pool.map(is_public, ask)) if seen}
    scrub = Scrubber(engine, repos - public)
    st = engine.settings
    lines = [f"{APP} {VERSION} ({package_name()})", f"System: {system_name()}, {platform.machine()}"]
    if not WINDOWS:
        lines.append("Desktop: " + (os.environ.get("XDG_CURRENT_DESKTOP") or "unknown") + ", "
                     + (os.environ.get("XDG_SESSION_TYPE") or "unknown"))
    lines += [f"Python: {platform.python_version()}",
              "GitHub token: " + ("rejected" if TOKEN["rejected"] else "set" if github_token() else "not set"),
              f"Folders: dll={st['dlls']} asi={st['plugins']} scripts={st['scripts']} loader={st['loader']}"
              + ("" if st["game"] else ", no launcher folder chosen"),
              f"Switched: {len(engine.active())} on, {len(engine.paused())} waiting to be turned back on"
              + (", looking for a broken mod" if st.get("hunt") else "")
              + (", profile switch not finished" if st.get("switching") else ""),
              "", f"Mods: {len(engine.mods)}"]
    for repo, m in sorted(engine.mods.items()):
        inst, latest = m["installed"], m["latest"]
        lines.append(f"- {repo}: {engine.status(repo)[1]}. Installed {(inst['label'] or 'no version') if inst else 'none'}, latest "
                     f"{(latest['label'] or 'no version') if latest else 'unknown'}, {len(inst['files']) if inst else 0} files, "
                     f"layout {m['layout']}")
    summary, log = scrub.clean("\n".join(lines)), scrub.clean(log).strip()
    return {"summary": summary, "log": log, "text": f"{summary}\n\nLog\n{log}\n", "scrub": scrub, "public": public}


def issue_url(template, **fields):
    return f"https://github.com/{HOME_REPO}/issues/new?" + urllib.parse.urlencode(
        {"template": template, **{k: v for k, v in fields.items() if v}})


def bug_url(engine, report, what="", repo=""):
    """(address of a filled-in bug report, whether the whole log fitted)"""
    st, scrub = engine.settings, report["scrub"]
    style = "root/bin/mods" if st["dlls"].startswith("bin/") else "root/" + st["dlls"]
    what = scrub.clean(what.strip())[:1500]
    fields = dict(title=what.splitlines()[0][:80] if what else "", what=what,
                  system=f"{report['summary'].splitlines()[1][8:]}, {package_name()}", version=VERSION,
                  launcher=scrub.clean(f"Mods are in {style}"),
                  mod=f"https://github.com/{repo}" if repo in report["public"] else "")
    log = report["log"].splitlines()
    keep = len(log)
    while True:
        cut = [] if keep == len(log) else ["(older lines left out)"]
        url = issue_url("bug_report.yml", **fields, log="\n".join(
            [report["summary"], "", "Log", *cut, *(log[-keep:] if keep else [])]))
        if len(url) <= URL_LIMIT:
            return url, keep == len(log)
        if not keep:
            break
        keep = keep * 3 // 4
    fields["what"] = what[:500]     # a huge mod list: leave the details to the saved file
    return issue_url("bug_report.yml", **fields), False


def feature_url(engine, idea):
    idea = Scrubber(engine).clean(idea.strip())[:3000]
    while True:
        url = issue_url("feature_request.yml", title=idea.splitlines()[0][:80] if idea else "", idea=idea)
        if len(url) <= URL_LIMIT:
            return url
        idea = idea[:len(idea) * 3 // 4]


def open_long_url(engine, url):
    """Windows cuts long addresses short, so there a small page passes the browser on to it."""
    if WINDOWS and len(url) > 2000:
        page = engine.data / "open-github.html"
        try:
            page.write_text(f'<!DOCTYPE html><meta charset="utf-8"><title>Opening GitHub</title>'
                            f'<meta http-equiv="refresh" content="0;url={html.escape(url)}">'
                            f'<a href="{html.escape(url)}">Continue to GitHub</a>', "utf-8")
            url = str(page)
        except OSError:
            pass
    open_outside(url)


def save_report(engine, text):
    folder = Path.home() / "Downloads"
    if not folder.is_dir():
        folder = engine.data
    path = folder / f"gta6-mod-manager-log-{datetime.now():%Y-%m-%d-%H%M%S}.txt"
    try:
        path.write_text(text, "utf-8")
    except OSError as e:
        raise AppError(f"Couldn't save the log: {e}") from None
    return path


def read_list(path):
    """The mods in a shared list: [{"repo", "file", "prerelease"}]. The file can come from anyone."""
    wrong = AppError("That isn't a mod list made with this app.")
    try:
        if Path(path).stat().st_size > 1024 ** 2:
            raise wrong
        data = json.loads(Path(path).read_text("utf-8-sig"))
    except OSError as e:
        raise AppError(f"Couldn't read the list: {e.strerror or e}") from None
    except (ValueError, RecursionError):
        raise wrong from None
    if not isinstance(data, dict) or data.get("app") != APP or not isinstance(data.get("mods"), list):
        raise wrong
    if data.get("format") != 1:
        raise AppError("This list was made with a newer version of the app. Update the app to open it.")
    out = {}
    for item in data["mods"][:1000]:
        try:
            repo = parse_repo(item["repo"])
        except (AppError, KeyError, TypeError, AttributeError):
            continue
        file = item.get("file")
        out.setdefault(repo.lower(), {"repo": repo, "prerelease": item.get("prerelease") is True,
                                      "file": file if isinstance(file, str) and len(file) <= 200 else ""})
    if not out:
        raise AppError("There are no mods in that list.")
    return list(out.values())


# ------------------------------------------------ starting the launcher ----

def find_launcher(engine):
    """The program in the launcher's folder that looks like the launcher, or None."""
    root = expand(engine.settings["game"])
    if not engine.settings["game"] or not root.is_dir():
        return None
    ours = {norm(f["path"]) for m in engine.mods.values() if m["installed"] for f in m["installed"]["files"]}
    found = [p for p in root.iterdir() if p.is_file() and norm(p) not in ours
             and p.suffix.lower() in ({".exe"} if WINDOWS else {".exe", ".appimage", ".sh", ""})
             and (p.suffix.lower() == ".exe" or os.access(p, os.X_OK))
             and not re.search(r"unins|setup|crash|redist|update|helper|install", p.name, re.I)]
    named = [p for p in found if re.search(r"launcher", p.stem, re.I)] or [
        p for p in found if re.search(r"larp|vodka|victory", p.stem, re.I)] or found
    return str(named[0]) if len(named) == 1 else None


def start_launcher(target):
    """Open the launcher the user chose: a program, or an address such as steam://rungameid/123."""
    if re.match(r"[a-z][a-z0-9+.-]+://", target, re.I):
        open_outside(target)
        return
    path = expand(target)
    if not path.is_file():
        raise AppError(f"The launcher isn't there any more:\n{path}\n\nChoose it again in Settings.")
    if WINDOWS:
        import ctypes
        kept = {n: os.environ.pop(n) for n in ("TCL_LIBRARY", "TK_LIBRARY") if n in os.environ}
        if FROZEN:      # otherwise the launcher looks for its files in this app's folder first
            ctypes.windll.kernel32.SetDllDirectoryW(None)
        try:
            os.startfile(path, **({"cwd": str(path.parent)} if sys.version_info >= (3, 10) else {}))
        except OSError as e:
            if getattr(e, "winerror", None) != 1223:    # the user said no to Windows' own question
                raise AppError(f"Windows couldn't open the launcher: {e.strerror or e}") from None
        finally:
            os.environ.update(kept)
            if FROZEN:
                ctypes.windll.kernel32.SetDllDirectoryW(ctypes.c_wchar_p(sys._MEIPASS))
        return
    command = [str(path)]
    if path.suffix.lower() == ".exe":
        if not (wine := shutil.which("wine")):
            raise AppError("Wine isn't installed, so the app can't open a Windows launcher. If you start it with "
                           "Steam, put its address in Settings, such as steam://rungameid/123.")
        command.insert(0, wine)
    env = outside_env()
    for name in ("TCL_LIBRARY", "TK_LIBRARY", "APPDIR", "APPIMAGE", "ARGV0", "OWD"):
        env.pop(name, None)
    try:
        subprocess.Popen(command, cwd=path.parent, env=env, start_new_session=True, stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError as e:
        raise AppError(f"Couldn't open the launcher: {e.strerror or e}") from None


def drop_library():
    """The folder with tkdnd, which lets files be dropped on the window. From source it's optional."""
    here = Path(getattr(sys, "_MEIPASS", PROGRAM.parent / "build")) / "tkdnd"
    if here.is_dir():
        return here
    try:
        import tkinter
        import tkinterdnd2
    except ImportError:
        return None
    if platform.machine().lower() not in ("amd64", "x86_64"):
        return None
    name = ("win" if WINDOWS else "linux") + "-x64" + ("-tcl9" if tkinter.TkVersion >= 9 else "")
    return Path(tkinterdnd2.__file__).parent / "tkdnd" / name


# ------------------------------------------------------- Linux desktop ----

def folder_commands(title, start, window):
    """The desktop's own folder pickers that are installed, best match first."""
    start = os.path.join(start or str(Path.home()), "")
    commands = [["kdialog", "--title", title, "--attach", str(window), "--getexistingdirectory", start],
                ["zenity", "--file-selection", "--directory", "--title", title, "--filename", start]]
    if "KDE" not in os.environ.get("XDG_CURRENT_DESKTOP", "").upper().split(":"):
        commands.reverse()
    return [c for c in commands if shutil.which(c[0])]


def file_commands(title, start, window):
    """The same for choosing one or more files."""
    start = os.path.join(start or str(Path.home()), "")
    commands = [["kdialog", "--title", title, "--attach", str(window), "--multiple", "--separate-output",
                 "--getopenfilename", start],
                ["zenity", "--file-selection", "--multiple", "--separator", "\n", "--title", title,
                 "--filename", start]]
    if "KDE" not in os.environ.get("XDG_CURRENT_DESKTOP", "").upper().split(":"):
        commands.reverse()
    return [c for c in commands if shutil.which(c[0])]


def save_commands(title, start, window):
    """The same for choosing where to save a file."""
    commands = [["kdialog", "--title", title, "--attach", str(window), "--getsavefilename", start],
                ["zenity", "--file-selection", "--save", "--confirm-overwrite", "--title", title,
                 "--filename", start]]
    if "KDE" not in os.environ.get("XDG_CURRENT_DESKTOP", "").upper().split(":"):
        commands.reverse()
    return [c for c in commands if shutil.which(c[0])]


def menu_files():
    share = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")
    return (share / "applications/gta6-mod-manager.desktop",
            share / "icons/hicolor/128x128/apps/gta6-mod-manager.png")


def menu_target():
    """The program the app menu entry opens, or None without an entry."""
    try:
        m = re.search(r"^X-GTA6ModManager-Path=(.*)$", menu_files()[0].read_text("utf-8"), re.M)
    except (OSError, ValueError):
        return None
    return m and m[1]


def add_to_menu():
    def quote(arg):
        # Quoted once for the command line, then once more for the .desktop file.
        arg = re.sub(r'(["`$\\])', r"\\\1", str(arg)).replace("%", "%%")
        return '"' + arg.replace("\\", "\\\\") + '"'
    command = [PROGRAM] if FROZEN else [sys.executable, PROGRAM]
    entry, icon = menu_files()
    if "\n" in str(PROGRAM):
        raise AppError("The app is in a folder whose name can't be used in the app menu.")
    try:
        for path in (entry, icon):
            path.parent.mkdir(parents=True, exist_ok=True)
        icon.write_bytes(icon_png(128))
        entry.write_text("[Desktop Entry]\nType=Application\n"
                         f"Name={APP}\nComment=Install and update GTA 6 mods from GitHub\n"
                         f"Exec={' '.join(map(quote, command))}\nIcon={icon.stem}\nTerminal=false\n"
                         "Categories=Game;\nStartupWMClass=Gta6-mod-manager\n"
                         f"X-GTA6ModManager-Path={PROGRAM}\n", "utf-8")
    except OSError as e:
        raise AppError(f"Couldn't add it to the app menu: {e}") from None


def remove_from_menu():
    try:
        for path in menu_files():
            path.unlink(missing_ok=True)
    except OSError as e:
        raise AppError(f"Couldn't remove it from the app menu: {e}") from None


# --------------------------------------------------------------- window ----

def nice_date(text):
    try:
        then = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return ""
    days = (datetime.now(then.tzinfo) - then).days
    return "today" if days < 1 else "yesterday" if days == 1 else f"{days} days ago" if days < 30 \
        else then.strftime("%d %b %Y")


def run_gui(engine):
    import tkinter as tk
    from tkinter import filedialog, font as tkfont, messagebox, ttk

    BG, PANEL, FIELD, LINE, SEL = "#0f1118", "#171a24", "#20242f", "#2d3240", "#272c3b"
    TEXT, MUTED, DIM, ACCENT = "#e9ebf3", "#949bb0", "#5b6175", "#ff6aa6"
    COLORS = {"update": "#ffb454", "unsure": "#ffb454", "ok": "#5fd39a", "error": "#ff7676", "gone": "#ff7676", "new": "#b79cff",
              "off": DIM, "unknown": DIM, "skipped": DIM, "got": "#6db3ff"}

    if WINDOWS:
        try:
            import ctypes
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("GTA6ModManager")
        except (AttributeError, OSError):
            pass

    root = tk.Tk(className="gta6-mod-manager")
    root.withdraw()
    root.title(APP)
    k = max(1.0, root.winfo_fpixels("1i") / 96)
    if not WINDOWS:
        k = min(k, 2.0)
    root.geometry(f"{min(int(1180 * k), root.winfo_screenwidth())}x"
                  f"{min(int(740 * k), root.winfo_screenheight() - int(60 * k))}")
    root.minsize(int(960 * k), int(560 * k))
    root.configure(bg=BG)
    have = set(tkfont.families())
    family = next((x for x in ("Segoe UI", "Inter", "Noto Sans", "Cantarell", "Ubuntu", "DejaVu Sans")
                   if x in have), "TkDefaultFont")
    code_family = next((x for x in ("Cascadia Mono", "Consolas", "Noto Sans Mono", "DejaVu Sans Mono")
                        if x in have), "Courier")
    font, bold = (family, 10), (family, 10, "bold")
    pictures = {}       # Tk drops images that nothing holds on to

    def picture(name, data):
        pictures[name] = tk.PhotoImage(data=data)
        return pictures[name]
    icons = [picture(f"icon{n}", icon_png(n)) for n in (64, 32, 16)]
    root.iconphoto(True, *icons)

    def dark_title(win):
        """Ask Windows for a dark title bar to match."""
        if WINDOWS:
            try:
                win.update_idletasks()
                on = ctypes.c_int(1)
                ctypes.windll.dwmapi.DwmSetWindowAttribute(
                    ctypes.c_void_p(int(win.wm_frame(), 16)), 20, ctypes.byref(on), 4)
            except (AttributeError, OSError, ValueError):
                pass

    def run_picker(parent, commands):
        """What the user picked in the desktop's own picker, "" if cancelled, None if there isn't one."""
        for command in commands:
            try:
                proc = subprocess.Popen(command, env=outside_env(), stdin=subprocess.DEVNULL,
                                        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            except OSError:
                continue
            before = root.grab_current()
            shield = tk.Frame(parent)       # takes the clicks, so only the picker can be used
            shield.place(x=0, y=0, width=1, height=1)
            try:
                try:
                    shield.grab_set()
                except tk.TclError:
                    pass        # only means the window behind stays clickable
                while proc.poll() is None:
                    root.update()
                    time.sleep(.02)
                shield.destroy()
                if before and before.winfo_viewable():
                    before.grab_set()
            except tk.TclError:     # the window was closed meanwhile
                proc.kill()
                proc.communicate()
                return ""
            picked = os.fsdecode(proc.communicate()[0]).rstrip("\n")
            if proc.returncode == 0 and picked:
                return picked
            if proc.returncode == 1:        # cancelled
                return ""
        return None

    def pick_folder(parent, title, start=None):
        picked = None if WINDOWS else run_picker(parent, folder_commands(title, start, parent.winfo_id()))
        if picked is not None and (not picked or os.path.isdir(picked)):
            return picked
        return filedialog.askdirectory(parent=parent, title=title, initialdir=start or None, mustexist=True)

    def pick_files(parent, title, start=None):
        """A list of files, empty if cancelled."""
        picked = None if WINDOWS else run_picker(parent, file_commands(title, start, parent.winfo_id()))
        if picked is not None:
            files = picked.split("\n") if picked else []
            if all(map(os.path.isfile, files)):
                return files
        return list(filedialog.askopenfilenames(parent=parent, title=title, initialdir=start or None))

    def pick_save(parent, title, name):
        """Where to save a file, or "" if cancelled."""
        start = str((Path.home() / "Downloads" if (Path.home() / "Downloads").is_dir() else Path.home()) / name)
        picked = None if WINDOWS else run_picker(parent, save_commands(title, start, parent.winfo_id()))
        if picked is None:
            picked = filedialog.asksaveasfilename(
                parent=parent, title=title, initialdir=str(Path(start).parent), initialfile=name,
                defaultextension=".json", filetypes=[("Mod list", "*.json")])
        return picked if not picked or picked.lower().endswith(".json") else picked + ".json"

    s = ttk.Style(root)
    s.theme_use("clam")
    s.configure(".", background=BG, foreground=TEXT, font=font, bordercolor=LINE, darkcolor=PANEL,
                lightcolor=PANEL, troughcolor=PANEL, fieldbackground=FIELD, insertcolor=TEXT,
                selectbackground="#4a3a78", selectforeground=TEXT, focuscolor=BG)
    rad, size = int(8 * k), int(28 * k)

    def skin(name, normal, edge=None, back=BG, wide=160, tall=0, **states):
        """A rounded, stretchable widget background with one picture per state.

        Tk fills a widget by repeating the picture's middle, so bigger pictures mean fewer steps.
        """
        def shot(*colors):
            return rounded(size, size, rad, *colors, back=back, wide=int(wide * k), tall=int(tall * k))
        shots = [(state, picture(f"{name}.{state}", shot(*colors))) for state, colors in states.items()]
        s.element_create(name, "image", picture(name, shot(normal, edge)), *shots,
                         border=rad, padding=0, sticky="nsew", width=size, height=size)
    for prefix, back in (("", BG), ("Card.", PANEL)):
        skin(prefix + "Soft.bg", FIELD, back=back, disabled=("#171a23",), pressed=(LINE,), active=("#2a2f3d",),
             focus=(FIELD, "#6b5bb5"))
        skin(prefix + "Main.bg", ACCENT, back=back, disabled=(FIELD,), pressed=("#e5528e",), active=("#ff85b7",),
             focus=(ACCENT, "#ffd0e3"))
    skin("Field.bg", FIELD, LINE, wide=500, focus=(FIELD, "#7a63d8"))
    skin("Card.bg", PANEL, "#212531", wide=640, tall=640)

    def button_style(name, bg, picture_name, **options):
        s.layout(name, [(picture_name, {"sticky": "nsew", "children": [
            ("Button.padding", {"sticky": "nsew", "children": [("Button.label", {"sticky": "nsew"})]})]})])
        s.configure(name, background=bg, padding=(int(14 * k), int(7 * k)), width=-8, anchor="center", **options)
        s.map(name, background=[], foreground=[("disabled", DIM)])
    for prefix, bg in (("", BG), ("Card.", PANEL)):
        button_style(prefix + "TButton", bg, prefix + "Soft.bg")
        button_style(prefix + "Main.TButton", bg, prefix + "Main.bg", foreground="#2b0817", font=bold)
    for name, main in (("Tool.TButton", ""), ("Main.Tool.TButton", "Main.")):       # tighter, for under the list
        button_style(name, PANEL, f"Card.{main or 'Soft.'}bg", **(dict(foreground="#2b0817", font=bold) if main else {}))
        s.configure(name, padding=(int(10 * k), int(7 * k)), width=0)
    s.layout("Card.TFrame", [("Card.bg", {"sticky": "nsew"})])
    s.configure("Card.TFrame", background=BG)
    s.configure("Inner.TFrame", background=PANEL)
    s.configure("Muted.TLabel", foreground=MUTED)
    s.configure("Title.TLabel", font=(family, 14, "bold"))
    s.configure("Name.TLabel", font=(family, 17, "bold"), background=PANEL)
    s.configure("Meta.TLabel", foreground=MUTED, background=PANEL)
    s.configure("State.TLabel", font=bold, background=PANEL)

    s.layout("TEntry", [("Field.bg", {"sticky": "nsew", "children": [
        ("Entry.padding", {"sticky": "nsew", "children": [("Entry.textarea", {"sticky": "nsew"})]})]})])
    s.configure("TNotebook", background=BG, bordercolor=BG, lightcolor=BG, darkcolor=BG, borderwidth=0,
                tabmargins=0, padding=0)
    s.layout("TNotebook", [("Notebook.client", {"sticky": "nsew"})])
    s.layout("TNotebook.Tab", [("Notebook.tab", {"sticky": "nsew", "children": [
        ("Notebook.padding", {"sticky": "nsew", "children": [("Notebook.label", {"sticky": ""})]})]})])
    s.configure("TNotebook.Tab", background=BG, foreground=MUTED, padding=(int(16 * k), int(8 * k)), font=bold,
                bordercolor=BG, lightcolor=BG, borderwidth=0)
    s.map("TNotebook.Tab", background=[("selected", SEL)], foreground=[("selected", TEXT), ("active", TEXT)],
          lightcolor=[("selected", SEL)], padding=[("selected", (int(16 * k), int(8 * k)))],
          expand=[("selected", (0, 0, 0, 0))])
    s.configure("TEntry", padding=(int(10 * k), int(5 * k)))
    s.layout("TCombobox", [("Field.bg", {"sticky": "nsew", "children": [
        ("Combobox.downarrow", {"side": "right", "sticky": "ns"}),
        ("Combobox.padding", {"expand": 1, "sticky": "nsew", "children": [
            ("Combobox.textarea", {"sticky": "nsew"})]})]})])
    n = int(28 * k)
    s.element_create("Combobox.downarrow", "image", picture("down", png(n, int(16 * k), lambda x, y: (
        *rgb(MUTED), round(255 * max(0, min(1, k - .2 - stroke(x, y, [
            (n / 2 - 4 * k, 6 * k), (n / 2, 10 * k), (n / 2 + 4 * k, 6 * k)]))))))), sticky="")
    s.configure("TCombobox", padding=(int(10 * k), int(5 * k)), foreground=TEXT)
    s.map("TCombobox", fieldbackground=[], foreground=[])
    for opt, val in (("background", FIELD), ("foreground", TEXT), ("selectBackground", "#4a3a78"),
                     ("selectForeground", TEXT), ("borderWidth", 0), ("font", "TkDefaultFont")):
        root.option_add(f"*TCombobox*Listbox.{opt}", val)

    n, gap = int(18 * k), int(8 * k)
    tick = [(n * .27, n * .52), (n * .44, n * .69), (n * .74, n * .34)]
    spot = [(n / 2, n / 2), (n / 2 + .01, n / 2)]
    for kind, r, mark, wide in (("Check", 5 * k, tick, 2 * k), ("Radio", n / 2, spot, n * .42)):
        s.element_create(kind + ".mark", "image", picture(kind, rounded(n, n, r, FIELD, "#4a5166", gap)),
                         ("selected", picture(kind + "1", rounded(n, n, r, ACCENT, None, gap, mark, "#2b0817", wide))),
                         ("active", picture(kind + "2", rounded(n, n, r, FIELD, ACCENT, gap))), sticky="")
        base = "T" + kind + "button"
        s.layout(base, [(kind + "button.padding", {"sticky": "nsew", "children": [
            (kind + ".mark", {"side": "left", "sticky": ""}),
            (kind + "button.label", {"side": "left", "sticky": "nsew"})]})])
        s.configure(base, padding=(0, int(3 * k)))
        s.map(base, background=[("active", BG)], foreground=[("disabled", DIM)])

    s.layout("Treeview", [("Treeview.treearea", {"sticky": "nsew"})])
    s.configure("Treeview", background=PANEL, fieldbackground=PANEL, foreground=TEXT,
                rowheight=int(32 * k), borderwidth=0)
    s.configure("Mods.Treeview", rowheight=int(42 * k), indent=0)
    s.layout("Mods.Treeview.Item", [("Treeitem.padding", {"sticky": "nsew", "children": [
        ("Treeitem.image", {"side": "left", "sticky": ""}), ("Treeitem.text", {"side": "left", "sticky": ""})]})])
    s.configure("Treeview.Heading", background=PANEL, foreground=MUTED, relief="flat", borderwidth=0,
                padding=(int(8 * k), int(7 * k)), font=(family, 9))
    s.map("Treeview.Heading", background=[("active", PANEL)])
    s.map("Treeview", background=[("selected", SEL)], foreground=[])

    thin = int(10 * k)
    clear = picture("clear", png(thin, thin, lambda x, y: (0, 0, 0, 0)))
    s.element_create("Thin.thumb", "image", picture("thumb", rounded(thin, thin * 3, thin / 2, "#3a4052", back=PANEL, tall=int(400 * k))),
                     ("disabled", clear), ("active", picture("thumb1", rounded(thin, thin * 3, thin / 2, DIM, back=PANEL, tall=int(400 * k)))),
                     border=(0, thin // 2, 0, thin // 2), padding=0, sticky="nsew",
                     width=thin, height=thin * 3)
    s.layout("Vertical.TScrollbar", [("Vertical.Scrollbar.trough", {"sticky": "ns", "children": [
        ("Thin.thumb", {"expand": 1, "sticky": "nsew"})]})])
    s.configure("Vertical.TScrollbar", troughcolor=PANEL, background=PANEL, bordercolor=PANEL,
                lightcolor=PANEL, darkcolor=PANEL, borderwidth=0, relief="flat")
    s.map("Vertical.TScrollbar", background=[], troughcolor=[])
    s.configure("TProgressbar", background=ACCENT, troughcolor=FIELD, bordercolor=BG, lightcolor=ACCENT,
                darkcolor=ACCENT, borderwidth=0, thickness=int(6 * k))

    def dot(code):
        name = "dot-" + code
        if name not in pictures:
            c, a, b = rgb(COLORS[code]), int(30 * k), int(20 * k)
            picture(name, png(a, b, lambda x, y: (*c, round(255 * max(0, min(
                1, 4.5 * k + .5 - ((x - 14 * k) ** 2 + (y - b / 2) ** 2) ** .5))))))
        return pictures[name]

    events, pool = queue.Queue(), ThreadPoolExecutor(4)
    busy = {"n": 0, "checks": 0}    # work that blocks the buttons, and checks, which don't
    app_update = [None]     # a newer release of this app

    def background(fn, done=None, kind="n"):
        """Run fn off the UI thread, then done(result) on it."""
        busy[kind] += 1
        refresh_buttons()

        def work():
            try:
                result, err = fn(), None
            except Exception as e:  # shown to the user below
                result, err = None, e
            events.put((kind, done, result, err))
        pool.submit(work)

    def pump():
        try:
            while True:
                ev = events.get_nowait()
                if ev[0] == "say":
                    say(ev[1])
                elif ev[0] == "spotted":
                    if ev[1]:
                        say(ev[1])
                    refresh()
                elif ev[0] == "checked":
                    if ev[1]:
                        refresh()
                    if ev[1] or status.get().startswith("Checked at"):
                        say(check_summary(ev[2]))
                elif ev[0] == "app":
                    app_update[0] = ev[1]
                    app_btn.configure(text=f"Update app to {ev[1]['label']}")
                    app_btn.pack(side="right", padx=int(8 * k))
                elif ev[0] == "progress":
                    show_progress(ev[1] / ev[2] if ev[2] else 0)
                else:
                    kind, done, result, err = ev
                    busy[kind] -= 1
                    show_progress(0)
                    if err:
                        say("")
                        LOG.error("%s", err, exc_info=None if isinstance(err, AppError) else err)
                        text = str(err) if isinstance(err, AppError) else f"Unexpected problem: {err!r}"
                        messagebox.showerror(APP, text, parent=root)
                    elif done:
                        done(result)
                    refresh()
        except queue.Empty:
            pass
        finally:
            root.after(80, pump)

    def say(text):
        status.set(text)
        if text and not text.startswith("Identifying mods"):
            LOG.info("%s", text)

    def crashed(kind, err, trace):
        """A bug in the window itself. Without this it would pass unseen."""
        LOG.error("Unexpected problem", exc_info=(kind, err, trace))
        messagebox.showerror(APP, f"Unexpected problem: {err!r}\n\nYou can report it in Settings > Help.")
    root.report_callback_exception = crashed

    # layout
    side_pad = int(20 * k)
    top = ttk.Frame(root, padding=(side_pad, int(16 * k), side_pad, int(12 * k)))
    top.pack(fill="x")
    ttk.Label(top, image=icons[1]).pack(side="left", padx=(0, int(10 * k)))
    ttk.Label(top, text=APP, style="Title.TLabel").pack(side="left")
    ttk.Label(top, text=VERSION, style="Muted.TLabel").pack(side="left", padx=int(10 * k), pady=(int(4 * k), 0))
    ttk.Button(top, text="Settings", command=lambda: settings_dialog()).pack(side="right")
    scan_btn = ttk.Button(top, text="Find installed mods", command=lambda: scan())
    scan_btn.pack(side="right", padx=int(8 * k))
    ttk.Button(top, text="Play", style="Main.TButton", command=lambda: play()).pack(side="right")
    app_btn = ttk.Button(top, style="Main.TButton", command=lambda: settings_dialog("About"))     # shown when there's an update

    addbar = ttk.Frame(root, padding=(side_pad, 0, side_pad, int(14 * k)))
    addbar.pack(fill="x")
    entry = ttk.Entry(addbar, font=font)
    entry.pack(side="left", fill="x", expand=True, ipady=int(2 * k))
    entry.bind("<Return>", lambda e: add_repo())
    hint = tk.Label(entry, text="Paste a mod's GitHub link or owner/name", bg=FIELD, fg=DIM, font=font, bd=0,
                    cursor="xterm")
    hint.bind("<Button-1>", lambda e: entry.focus_set())

    def show_hint(_=None):
        if entry.get():
            hint.place_forget()
        else:
            hint.place(x=int(11 * k), rely=.5, anchor="w")
    for event in ("<KeyRelease>", "<FocusIn>", "<FocusOut>", "<<Paste>>"):
        entry.bind(event, lambda e: root.after(1, show_hint), add="+")
    show_hint()
    ttk.Button(addbar, text="Add mod", command=lambda: add_repo()).pack(side="left", padx=int(8 * k))
    local_btn = ttk.Button(addbar, text="Add from PC", command=lambda: choose_local())
    local_btn.pack(side="left", padx=(0, int(20 * k)))
    check_btn = ttk.Button(addbar, text="Check for updates", command=lambda: check_all())
    check_btn.pack(side="left")
    update_all_btn = ttk.Button(addbar, text="Update all", style="Main.TButton", command=lambda: update_all())
    update_all_btn.pack(side="left", padx=(int(8 * k), 0))

    foot = ttk.Frame(root, padding=(side_pad, int(8 * k), side_pad, int(12 * k)))
    foot.pack(side="bottom", fill="x")
    status = tk.StringVar()
    bar = ttk.Progressbar(foot, length=int(180 * k))
    ttk.Label(foot, textvariable=status, style="Muted.TLabel").pack(side="left", fill="x")

    def show_progress(share):
        """The bar is only on screen while something is downloading."""
        bar["value"] = 100 * share
        if share and not bar.winfo_ismapped():
            bar.pack(side="right")
        elif not share:
            bar.pack_forget()

    body = ttk.Frame(root, padding=(side_pad, 0))
    body.pack(fill="both", expand=True)
    body.columnconfigure(0, weight=11, uniform="half")
    body.columnconfigure(1, weight=10, uniform="half")
    body.rowconfigure(0, weight=1)
    upper = ttk.Frame(body, style="Card.TFrame", padding=int(8 * k))
    upper.grid(row=0, column=0, sticky="nsew", padx=(0, int(14 * k)))
    tree = ttk.Treeview(upper, columns=("version", "state"), show="tree headings", selectmode="browse",
                        style="Mods.Treeview", height=5)
    for c, label, width in (("#0", "        Mod", 200), ("version", "Version", 120), ("state", "Status", 180)):
        tree.heading(c, text=label, anchor="w")
        tree.column(c, width=int(width * k), minwidth=int(80 * k), anchor="w")
    tree.tag_configure("off", foreground=MUTED)
    scroll = ttk.Scrollbar(upper, command=tree.yview)
    tree.configure(yscrollcommand=scroll.set)
    tools = ttk.Frame(upper, style="Inner.TFrame")
    tools.pack(side="bottom", fill="x", padx=int(4 * k), pady=(int(8 * k), int(2 * k)))
    scroll.pack(side="right", fill="y")
    tree.pack(fill="both", expand=True)

    pane = ttk.Frame(body, style="Card.TFrame", padding=(int(20 * k), int(16 * k), int(8 * k), int(12 * k)))
    pane.grid(row=0, column=1, sticky="nsew")
    name_text, meta_text, state_text = tk.StringVar(), tk.StringVar(), tk.StringVar()
    ttk.Label(pane, textvariable=name_text, style="Name.TLabel").pack(anchor="w")
    ttk.Label(pane, textvariable=meta_text, style="Meta.TLabel").pack(anchor="w", pady=(int(2 * k), 0))
    state_label = ttk.Label(pane, textvariable=state_text, style="State.TLabel", wraplength=int(440 * k))
    state_label.pack(anchor="w", pady=(int(8 * k), 0))
    acts = ttk.Frame(pane, style="Inner.TFrame")
    acts.pack(fill="x", pady=(int(12 * k), int(14 * k)))
    rule = tk.Frame(pane, bg=LINE, height=1)
    rule.pack(fill="x", padx=(0, int(12 * k)))
    notes_box = ttk.Frame(pane, style="Inner.TFrame")
    notes_box.pack(fill="both", expand=True, pady=(int(10 * k), 0))
    notes = tk.Text(notes_box, bg=PANEL, fg="#cfd3e0", font=font, wrap="word", relief="flat", padx=0, pady=0, bd=0,
                    highlightthickness=0, state="disabled", selectbackground="#4a3a78", cursor="arrow", width=10,
                    height=5, spacing2=int(3 * k))
    notes_scroll = ttk.Scrollbar(notes_box, command=notes.yview)
    notes.configure(yscrollcommand=notes_scroll.set)
    notes_scroll.pack(side="right", fill="y", padx=(int(6 * k), 0))
    notes.pack(fill="both", expand=True)

    def px(v):
        return int(v * k)
    for tag, options in {
        "p": dict(spacing3=px(3)), "gap": dict(font=(family, 4)),
        "h1": dict(font=(family, 14, "bold"), foreground=TEXT, spacing1=px(4), spacing3=px(6)),
        "h2": dict(font=(family, 12, "bold"), foreground=TEXT, spacing1=px(6), spacing3=px(5)),
        "h3": dict(font=bold, foreground=TEXT, spacing1=px(4), spacing3=px(4)),
        "quote": dict(lmargin1=px(14), lmargin2=px(14), foreground=MUTED, spacing3=px(3)),
        "pre": dict(font=(code_family, 9), background=FIELD, lmargin1=px(10), lmargin2=px(10), rmargin=px(10),
                    lmargincolor=FIELD, spacing1=px(1), spacing3=px(1)),
        **{f"li{i}": dict(lmargin1=px(6 + 18 * i), lmargin2=px(20 + 18 * i), spacing3=px(4)) for i in range(4)},
        **{f"more{i}": dict(lmargin1=px(20 + 18 * i), lmargin2=px(20 + 18 * i), spacing3=px(4)) for i in range(4)},
        "sign": dict(foreground=ACCENT), "dim": dict(foreground=MUTED), "bold": dict(font=bold, foreground=TEXT),
        "italic": dict(font=(family, 10, "italic")), "strike": dict(overstrike=True),
        "mono": dict(font=(code_family, 9), background=FIELD, foreground="#ffc2da"),
        "link": dict(foreground="#8fb8ff"),
    }.items():
        try:
            notes.tag_configure(tag, **options)
        except tk.TclError:         # an older Tk without margin colours
            options.pop("lmargincolor", None)
            notes.tag_configure(tag, **options)
    for a, b in (("Enter", "hand2"), ("Leave", "arrow")):
        notes.tag_bind("link", f"<{a}>", lambda e, b=b: notes.configure(cursor=b))
    shown = [None]

    def write_notes(pieces):
        """Show formatted text, unless it's what is already there."""
        if pieces == shown[0]:
            return
        shown[0] = pieces
        notes.configure(state="normal")
        notes.delete("1.0", "end")
        for tag in notes.tag_names():
            if tag.startswith("go"):
                notes.tag_delete(tag)
        for i, (text, tags, link) in enumerate(pieces):
            if tags and tags[0] in ("h1", "h2", "h3"):
                tags = tuple(t for t in tags if t != "bold")    # headings are bold already
            if link:
                tags += ("link", f"go{i}")
                notes.tag_bind(f"go{i}", "<Button-1>", lambda e, link=link: link() if callable(link) else open_outside(link))
            notes.insert("end", text, tags)
        notes.configure(state="disabled")
        notes.yview_moveto(0)

    def selected():
        sel = tree.selection()
        return sel[0] if sel and sel[0] in engine.mods else None

    def add_tool(text, command):
        b = ttk.Button(tools, text=text, style="Tool.TButton", command=command)
        b.pack(side="left", padx=(0, int(6 * k)))
        return b
    pause_btn = add_tool("Turn all off", lambda: pause_or_resume())
    profile_btn = add_tool("Profiles", lambda: profiles_dialog())
    hunt_btn = add_tool("Find broken mod", lambda: hunt_dialog())
    share_btn = add_tool("Share", lambda: share_menu())

    def show_notes():
        repo = selected()
        m = engine.mods.get(repo) if repo else None
        if not m:
            name_text.set("No mods yet")
            meta_text.set("")
            state_text.set("")
            write_notes(render_notes(
                "Paste a mod's GitHub link at the top and press **Add mod**, or press **Add from PC** for one you "
                "downloaded yourself. You can also drop files on this window.\n\nAlready have mods? Press "
                "**Find installed mods** and they'll be picked up from your launcher's folder."))
            return
        latest, inst = m["latest"], m["installed"]
        code, text = engine.status(repo)
        owner, name = repo.split("/")
        name_text.set(name if len(name) < 32 else name[:30] + "...")
        about = ["by " + owner]
        if inst:
            about.append(f"{inst['label']} installed" if inst["label"] != "unknown" else "installed version unknown")
        if latest and nice_date(latest["date"]):
            about.append(f"{latest['label']} released {nice_date(latest['date'])}")
        if is_local(repo):
            about = ["from this PC"] + ([inst["label"]] if inst and inst["label"] else []) + (
                [f"added {nice_date(inst['date'])}"] if inst and nice_date(inst["date"]) else [])
        meta_text.set("   \u00b7   ".join(about))
        state_text.set(text)
        state_label.configure(foreground=MUTED if code in ("off", "unknown", "skipped") else COLORS[code])
        pieces = []
        if code == "skipped":
            pieces += [(f"You skipped {latest['label']}. ", ("p", "dim"), None),
                       ("Offer it again", ("p",), unskip), ("\n", ("p",), None), ("\n", ("gap",), None)]
        if code == "gone":
            pieces += [("All of this mod's files are gone from your launcher's folders. Press Reinstall to put "
                        "them back, or " if inst["gone"] == "all" else
                        "Some of this mod's files are gone from your launcher's folders. Press Reinstall to put "
                        "them back, or ", ("p", "dim"), None),
                       ("take it off your list", ("p",), forget) if inst["gone"] == "all" else
                       ("keep it as it is", ("p",), lambda: simple(engine.mark_installed)),
                       (".\n", ("p", "dim"), None), ("\n", ("gap",), None)]
        if inst and inst.get("changed") and is_local(repo):
            pieces += [("This mod's files changed since you added it.\n", ("p", "dim"), None), ("\n", ("gap",), None)]
        elif inst and inst.get("changed"):
            pieces += [("This mod's files changed since they were installed, and they don't match a version on "
                        "GitHub. Updating replaces them, but you can roll back.\n", ("p", "dim"), None),
                       ("\n", ("gap",), None)]
        if inst and inst.get("download"):
            pieces += [(f"Unpacked to {inst['download']}\n", ("p", "dim"), None), ("\n", ("gap",), None)]
        if latest:
            body = render_notes(latest["notes"], repo)
            pieces += body or [("The author didn't write any release notes.", ("p", "dim"), None)]
        write_notes(pieces)

    def refresh():
        repo = selected()
        order = {"gone": 0, "update": 1, "unsure": 2, "error": 3, "new": 4}
        rows = sorted(engine.mods, key=lambda r: (order.get(engine.status(r)[0], 5), r.split("/")[1].lower()))
        tree.delete(*tree.get_children())
        for r in rows:
            m, (code, text) = engine.mods[r], engine.status(r)
            old = m["installed"]["label"] if m["installed"] else ""
            new = m["latest"]["label"] if m["latest"] else ""
            version = f"{old} \u2192 {new}" if old and new and old != new and code in ("update", "unsure", "got", "skipped") else old or new or "-"
            tree.insert("", "end", iid=r, text=r.split("/")[1], image=dot(code), values=(version, text),
                        tags=("off",) if not m["enabled"] else ())
        if rows:
            tree.selection_set(repo if repo in engine.mods else rows[0])
        show_notes()
        refresh_buttons()

    def refresh_buttons():
        hunting = bool(engine.settings.get("hunt"))
        repo, idle = selected(), busy["n"] == 0 and not hunting
        m = engine.mods.get(repo) if repo else None
        inst = m and m["installed"]
        code = engine.status(repo)[0] if m else None
        on = {
            "install": m and m["latest"], "toggle": inst and inst["files"],
            "back": inst and m["previous"], "more": m,
        }
        for name, b in buttons.items():
            b.state(["!disabled" if idle and on[name] else "disabled"])
        fresh = not m or not inst or code in ("update", "unsure", "gone")
        buttons["install"].configure(style="Card.Main.TButton" if fresh else "Card.TButton")
        buttons["install"].configure(text="Update" if code in ("update", "unsure", "skipped") or (
            repo and is_local(repo) and code != "gone") else "Reinstall" if inst else "Install")
        buttons["toggle"].configure(text="Disable" if not m or m["enabled"] else "Enable")
        scan_btn.state(["!disabled" if idle else "disabled"])
        check_btn.state(["!disabled" if idle and not busy["checks"] and engine.mods else "disabled"])
        waiting = [r for r in engine.mods if engine.status(r)[0] == "update"]
        update_all_btn.configure(text=f"Update all ({len(waiting)})" if waiting else "Update all")
        update_all_btn.state(["!disabled" if idle and waiting else "disabled"])
        off, on = engine.paused(), engine.active()
        pause_btn.configure(text="Turn back on" if off else "Turn all off")
        pause_btn.state(["!disabled" if idle and (off or on) else "disabled"])
        name = engine.current_profile()
        profile_btn.configure(text="Profile: " + (name if len(name) < 13 else name[:10].strip() + "...") if name else "Profiles")
        profile_btn.state(["!disabled" if idle and (on or off or engine.profiles()) else "disabled"])
        hunt_btn.configure(text="Continue search" if hunting else "Find broken mod",
                           style="Main.Tool.TButton" if hunting else "Tool.TButton")
        hunt_btn.state(["!disabled" if not busy["n"] and (hunting or on or off) else "disabled"])

    # actions
    def check_app():
        """Quietly look for a new version of the app itself."""
        def work():
            try:
                if found := find_app_update():
                    events.put(("app", found))
            except (AppError, KeyError, TypeError):
                pass
        pool.submit(work)

    looked = [0.0]

    def look_again(event):
        """Coming back to the window: see if the user has just put a mod's files in place."""
        if event.widget is not root or busy["n"] or time.time() - looked[0] < 3:
            return
        looked[0] = time.time()
        auto_check(focus=True)
        repos = [r for r in engine.mods if engine.touched(r) or engine.awaited(r)]

        def work():
            engine.fresh_look()
            for repo in repos:
                before = engine.status(repo)
                text = engine.inspect(repo)
                if text or engine.status(repo) != before:
                    events.put(("spotted", text))
        if repos:
            pool.submit(work)

    def still_busy():
        """Say so instead of ignoring a click while something else is being installed or read."""
        if busy["n"]:
            messagebox.showinfo(APP, "The app is still working on something else:\n\n"
                                     f"{status.get() or 'Please wait.'}\n\nTry again when it's done.", parent=root)
        elif engine.settings.get("hunt"):
            messagebox.showinfo(APP, "You're looking for a broken mod, so your mods can't change right now.\n\n"
                                     "Press Continue search to finish or stop that first.", parent=root)
        return bool(busy["n"] or engine.settings.get("hunt"))

    def add_repo():
        if still_busy():
            return
        try:
            repo = engine.add(entry.get())
        except AppError as e:
            messagebox.showerror(APP, str(e), parent=root)
            return
        entry.delete(0, "end")
        show_hint()
        refresh()
        tree.selection_set(repo)
        say(f"Checking {repo}...")
        background(lambda: engine.check(repo), lambda _: say(f"Added {repo}."), "checks")

    def choose_local(repo=None):
        """Choose between files and a folder, then install. repo is the mod to replace."""
        if still_busy():
            return
        if not engine.settings["game"]:
            messagebox.showinfo(APP, "Choose your launcher's folder first.", parent=root)
            settings_dialog()
            return
        picked = []
        d, f = dialog("Add a mod from this PC")
        ttk.Label(f, text=f"Choose the new version of {title_of(repo)}" if repo else "Add a mod you already have",
                  style="Title.TLabel").pack(anchor="w")
        ttk.Label(f, style="Muted.TLabel", justify="left", wraplength=int(440 * k),
                  text="Packed files like .zip, .7z and .rar work as they are. You'll see where everything goes "
                       "before anything is copied.").pack(anchor="w", pady=(4, 16))

        def choose(pick):
            if paths := pick():
                picked[:] = paths
                d.destroy()
        row = ttk.Frame(f)
        row.pack(fill="x")
        ttk.Button(row, text="Choose files", style="Main.TButton", command=lambda: choose(lambda: pick_files(
            d, "Choose a packed mod, or the files of one mod", last_place[0]))).pack(side="left")
        ttk.Button(row, text="Choose a folder", command=lambda: choose(lambda: list(filter(None, [pick_folder(
            d, "Choose the mod's folder", last_place[0])])))).pack(side="left", padx=8)
        ttk.Button(row, text="Cancel", command=d.destroy).pack(side="right")
        run_dialog(d)
        add_local(picked, repo)

    last_place = [None]

    def add_local(paths, repo=None):
        if not paths or still_busy():
            return
        last_place[0] = str(Path(paths[0]).parent)
        name = local_name([Path(p) for p in paths])[0]
        same = next((r for r in engine.mods if r.lower() == f"{LOCAL}/{name}".lower()), None)
        if same and not repo:
            answer = messagebox.askyesnocancel(APP, f"{title_of(same)} is already on your list.\n\nReplace it with this one? "
                                                    "Choose No to add it as a separate mod.", parent=root)
            if answer is None:
                return
            repo = same if answer else None
        say("Reading the mod...")
        background(lambda: engine.prepare_local(paths, repo), lambda plan: place(plan["repo"], plan))

    checked = {"at": 0.0, "running": False}

    def auto_check(focus=False):
        """Check in the background: no pop-ups, and the buttons stay usable."""
        if not engine.settings["check_on_start"] or not engine.settings["game"] or busy["n"] or busy["checks"] or checked["running"] \
                or root.grab_current() or not can_check(
                    sum(not is_local(r) for r in engine.mods), time.time() - checked["at"], focus):
            return
        checked.update(at=time.time(), running=True)
        engine.fresh_look()
        repos = list(engine.mods)

        def work():
            changed, found = False, []
            try:
                for repo in repos:
                    if repo not in engine.mods:
                        continue
                    before = engine.status(repo), engine.mods[repo]["latest"]
                    try:
                        text = engine.check(repo, quiet=True)
                    except TryLater as e:
                        if LIMIT["left"] == 0 or "reach" in str(e):
                            raise       # the rest would fail too
                        continue
                    except KeyError:
                        continue        # taken off the list meanwhile
                    if text:
                        found.append(text)
                    if repo in engine.mods and (text or before != (engine.status(repo), engine.mods[repo]["latest"])):
                        changed = True
                if new := find_app_update():
                    events.put(("app", new))
            except AppError as e:
                LOG.info("Automatic check stopped: %s", e)
                if changed:
                    events.put(("checked", True, found))
            except Exception:
                LOG.exception("Automatic check")
            else:
                events.put(("checked", changed, found))
            finally:
                checked["running"] = False
        pool.submit(work)

    def every_minute():
        auto_check()
        root.after(60_000, every_minute)

    def check_summary(found):
        repos = engine.mods
        codes = [engine.status(r)[0] for r in repos]
        n, skipped, gone = (codes.count(c) for c in ("update", "skipped", "gone"))
        failed = sum(bool(m["error"]) for m in repos.values())
        return (f"Checked at {datetime.now():%H:%M}. "
                + (f"{n} update{'s' * (n != 1)} available. " if n else "No updates. " if failed < len(repos) else "")
                + (f"{skipped} skipped. " if skipped else "")
                + (f"{failed} couldn't be checked. " if failed else "")
                + (f"{gone} mod{'s have' if gone != 1 else ' has'} deleted files. " if gone else "")
                + (found[0] + " " if len(found) == 1 and not gone else
                   f"{len(found)} mods changed on disk. " if len(found) > 1 and not gone else "")
                + ("Your GitHub token was rejected. Add a new one in Settings." if TOKEN["rejected"] else ""))

    def check_all():
        repos = list(engine.mods)
        if not repos or busy["n"] or busy["checks"]:
            return
        checked["at"] = time.time()
        engine.fresh_look()
        say(f"Checking {len(repos)} mods...")
        left, found = [len(repos)], []

        def one(text):
            left[0] -= 1
            if text:
                found.append(text)
            if not left[0]:
                say(check_summary(found))

        def look(repo):
            try:
                return engine.check(repo)
            except KeyError:
                if repo in engine.mods:
                    raise       # not just taken off the list meanwhile
        for r in repos:
            background(lambda r=r: look(r), one, "checks")

    def scan():
        if not engine.settings["game"]:
            messagebox.showinfo(APP, "Choose your launcher's folder first.", parent=root)
            settings_dialog()       # offers to scan once a folder is saved
            return
        say("Looking for mods...")

        def done(rows):
            if not rows:
                say("No untracked mods found.")
                if messagebox.askyesno(APP, "No untracked mods were found. Looked in:\n\n" + engine.report_text()
                                       + "\n\nLook in another folder?", parent=root):
                    root.after(10, add_place)
                return
            count = len({r["group"] for r in rows})
            say(f"Found {count} mod{'s' * (count != 1)}.")
            root.after(10, lambda: scan_dialog(rows))   # after(), so results keep arriving
        background(lambda: engine.scan(lambda t: events.put(("say", t))), done)

    def add_place(parent=None):
        p = pick_folder(parent or root, "Folder that has your mods in it")
        if not p:
            return False
        p = os.path.normpath(p)
        if p not in engine.settings["extra"]:
            engine.settings["extra"].append(p)
            engine.save()
        if parent:
            parent.destroy()
        root.after(10, scan)
        return True

    def scan_dialog(rows):
        d, f = dialog("Mods you already have")
        ttk.Label(f, text="Mods you already have", style="Title.TLabel").pack(anchor="w")
        ttk.Label(f, style="Muted.TLabel", text="Files that look like one mod are grouped. Open a group to check it, "
                                                "and separate any file that doesn't belong.\nTracking changes no "
                                                "game files. Mods without a repo are left alone.").pack(
            anchor="w", pady=(2, 10))
        table = ttk.Frame(f)
        table.pack(fill="both")
        t = ttk.Treeview(table, columns=("folder", "repo", "note"), height=10, selectmode="extended")
        for c, label, width in (("#0", "Found", 230), ("folder", "Folder", 130), ("repo", "GitHub repo", 200),
                                ("note", "Result", 290)):
            t.heading(c, text=label, anchor="w")
            t.column(c, width=int(width * k), anchor="w")
        t.tag_configure("dim", foreground=MUTED)
        t.tag_configure("ok", foreground=COLORS["ok"])
        t.tag_configure("update", foreground=COLORS["update"])
        side = ttk.Scrollbar(table, command=t.yview)
        t.configure(yscrollcommand=side.set)
        side.pack(side="right", fill="y")
        t.pack(fill="both")
        group_bar = ttk.Frame(f)
        group_bar.pack(fill="x", pady=(10, 0))
        split_btn = ttk.Button(group_bar, text="Separate", command=lambda: separate())
        split_btn.pack(side="left")
        join_btn = ttk.Button(group_bar, text="Group together", command=lambda: join())
        join_btn.pack(side="left", padx=8)
        ttk.Label(group_bar, text="Hold Ctrl to select several", style="Muted.TLabel").pack(side="left")
        row_bar = ttk.Frame(f)
        row_bar.pack(fill="x", pady=(10, 0))
        ttk.Label(row_bar, text="Repo for the selected mod").pack(side="left", padx=(0, 8))
        box = ttk.Combobox(row_bar, font=font)
        box.pack(side="left", fill="x", expand=True, ipady=3)
        info = tk.StringVar()

        def members(n):
            return [r for r in rows if r["group"] == n]

        def picked():
            """Rows behind the selection. A group's own line stands for all its files."""
            out = []
            for x in t.selection():
                for r in members(int(x[1:])) if x[0] == "g" else [rows[int(x[1:])]]:
                    if r not in out:
                        out.append(r)
            return out

        def tag_for(match, note):
            return "dim" if not match else "ok" if note.startswith("Up to") else "update"

        def fill(select=None):
            opened = {x for x in t.get_children() if t.item(x, "open")}
            fresh = not t.get_children()
            t.delete(*t.get_children())
            for n in dict.fromkeys(r["group"] for r in rows):
                group = members(n)
                repo, text = engine.group_summary(group)
                parent = ""
                if len(group) > 1:
                    parent = f"g{n}"
                    places = {r["folder"] for r in group}
                    guessed = any(not r["match"] and not r.get("part") for r in group)
                    name = repo.split("/")[1] if repo else min(map(row_stem, group), key=len)
                    t.insert("", "end", iid=parent, text=f"{name} ({len(group)} files)", tags=(tag_for(repo, text),),
                             open=guessed if fresh else parent in opened or select == parent,
                             values=(places.pop() if len(places) == 1 else f"{len(places)} folders", repo or "-", text))
                for r in group:
                    t.insert(parent, "end", iid=f"r{rows.index(r)}", text=r["name"],
                             tags=(tag_for(r["match"], r["note"]),), values=(r["folder"], r["repo"] or "-", r["note"]))
            if not (select and t.exists(select)):
                select = t.get_children()[0]
            t.selection_set(select)
            t.see(select)
            count = len({r["repo"].lower() for r in rows if r["match"]})
            track.configure(text=f"Track {count} mod{'s' * (count != 1)}")
            track.state(["!disabled" if count else "disabled"])

        def pick(_=None):
            chosen = picked()
            if chosen:
                options = list(dict.fromkeys(x for r in chosen for x in r["options"]))
                box.configure(values=options)
                box.set(engine.group_summary(chosen)[0] or (options[0] if options else ""))
            split_btn.state(["!disabled" if any(len(members(r["group"])) > 1 for r in chosen) else "disabled"])
            join_btn.state(["!disabled" if len({r["group"] for r in chosen}) > 1 else "disabled"])

        def next_group():
            return max(r["group"] for r in rows) + 1

        def separate():
            chosen = [r for r in picked() if len(members(r["group"])) > 1]
            whole = {n for n in {r["group"] for r in chosen} if all(r in chosen for r in members(n))}
            for r in chosen:
                rest = [x for x in members(r["group"]) if x is not r]
                if not rest:
                    continue
                shared = r["match"] and any(x["repo"].lower() == r["repo"].lower() for x in rest)
                if r["group"] not in whole and (shared or not r["match"]):
                    r.update(repo="", match=None, note="Separated, set its repo below")
                elif not r["match"]:
                    r["note"] = "Not found on GitHub"
                r.pop("part", None)
                r["group"] = next_group()
            fill(f"r{rows.index(chosen[0])}")

        def join():
            groups = {r["group"] for r in picked()}
            repos = {r["repo"].lower() for n in groups for r in members(n) if r["match"]}
            if len(repos) > 1:
                info.set("Those are matched to different repos: " + ", ".join(sorted(repos)))
                return
            target = min(groups)
            for r in rows:
                if r["group"] in groups:
                    r["group"] = target
                    if repos and not r["match"]:
                        r["note"] = "Grouped by you"
            info.set("")
            fill(f"g{target}")

        def set_repo():
            chosen, text = picked(), box.get().strip()
            if not chosen:
                return
            here = t.selection()[0]
            if not text:
                for r in chosen:
                    r.update(repo="", match=None, note="Left alone")
                fill(here)
                return
            info.set(f"Checking {text}...")
            for b in (check, track, split_btn, join_btn):
                b.state(["disabled"])

            def work():
                try:
                    engine.identify(chosen, text)
                except AppError as e:
                    return str(e)
                # A file given a different repo from the rest of its group is a separate mod.
                repo = next((r["repo"].lower() for r in chosen if r["match"]), "")
                for n in {r["group"] for r in chosen}:
                    if any(r not in chosen and r["match"] and r["repo"].lower() != repo for r in members(n)):
                        new = next_group()
                        for r in [x for x in members(n) if x in chosen]:
                            r["group"] = new
                            r.pop("part", None)
                return ""

            def done(problem):
                if d.winfo_exists():
                    info.set(problem)
                    check.state(["!disabled"])
                    fill(here)
            background(work, done)
        check = ttk.Button(row_bar, text="Check", command=set_repo)
        check.pack(side="left", padx=(8, 0))
        ttk.Label(f, textvariable=info, style="Muted.TLabel").pack(anchor="w", pady=(6, 0))

        def ok():
            d.destroy()
            background(lambda: engine.adopt(rows), say)
        end = ttk.Frame(f)
        end.pack(fill="x", pady=(10, 0))
        track = ttk.Button(end, style="Main.TButton", command=ok)
        track.pack(side="right")
        ttk.Button(end, text="Cancel", command=d.destroy).pack(side="right", padx=8)
        ttk.Button(end, text="Look in another folder", command=lambda: add_place(d)).pack(side="left")
        ttk.Button(end, text="Where it looked", command=lambda: messagebox.showinfo(
            APP, engine.report_text(), parent=d)).pack(side="left", padx=8)
        t.bind("<<TreeviewSelect>>", pick)
        fill()
        run_dialog(d)

    def progress(done, total):
        events.put(("progress", done, total))

    def install(asset=None, ask=False):
        repo = selected()
        if not repo:
            return
        if is_local(repo):
            choose_local(repo)
            return
        m = engine.mods[repo]
        if not isinstance(asset, dict):
            try:
                asset = choose_asset(m["latest"], m["pattern"])
            except NeedsAssetChoice as e:
                asset = pick_asset(repo, e.assets)
                if not asset:
                    return
                m["pattern"] = asset_pattern(asset["name"])
                engine.save()
        if ask and m["layout"] == "download":
            m["layout"] = "auto"
        quick = not ask and engine.status(repo)[0] == "update"
        say(f"Downloading {asset['name']}...")

        background(lambda: engine.prepare(repo, asset, progress), lambda plan: place(repo, plan, quick))

    def place(repo, plan, quick=False):
        """Show where the files go, then install them."""
        # Updates with nothing new to decide go straight in.
        if plan["mode"] == "install" and not (quick and not plan["ask"] and not plan["conflicts"]):
            say("Choose where the files go.")
            if not placement(plan):
                engine.discard(plan)
                refresh()
                say("Cancelled. Nothing was changed.")
                return

        def done(text):
            say(text)
            if plan["mode"] == "download":
                open_path(engine.dir_for(repo, "downloads", plan["latest"]["label"]))
            refresh()
            if repo in engine.mods:
                tree.selection_set(repo)
        background(lambda: engine.apply(plan), done)

    def open_path(path):
        if path and Path(path).is_dir():
            open_outside(path)

    def update_all(ask=True):
        repos = [r for r in engine.mods if engine.status(r)[0] == "update"]
        if ask and not messagebox.askokcancel(APP, f"Update {len(repos)} mod(s)?\n\n" + "\n".join(repos), parent=root):
            return

        def work():
            good, bad = 0, []
            for r in repos:
                try:
                    engine.apply(engine.prepare(r, None, progress))
                    good += 1
                except Exception as e:  # one bad mod shouldn't stop the rest
                    bad.append(f"{r}: {e}")
            return good, bad

        def done(result):
            say(f"Updated {result[0]} of {len(repos)}.")
            for problem in result[1]:
                LOG.error("Updating %s", problem)
            if result[1]:
                messagebox.showwarning(APP, "These need your attention:\n\n" + "\n\n".join(result[1]), parent=root)
        say("Updating...")
        background(work, done)

    def simple(fn, *args):
        repo = selected()
        if repo:
            background(lambda: fn(repo, *args), say)

    def toggle():
        simple(engine.set_enabled, not engine.mods[selected()]["enabled"])

    def rollback():
        prev = engine.mods[selected()]["previous"]
        if messagebox.askokcancel(APP, f"Go back to {prev['label']}?", parent=root):
            simple(engine.rollback)

    def uninstall():
        repo = selected()
        if messagebox.askokcancel(APP, f"Remove {title_of(repo)}'s files from the game?\n\n"
                                       "Settings files you edited are left in place.", parent=root):
            simple(engine.uninstall)

    def forget():
        repo = selected()
        if messagebox.askokcancel(APP, f"Uninstall {title_of(repo)} and take it off your list?", parent=root):
            simple(engine.uninstall, True)

    def skip():
        m = engine.mods[selected()]
        m["skip"] = m["latest"]["id"]
        engine.save()
        refresh()

    def unskip():
        simple(engine.unskip)

    def open_folder():
        m = engine.mods[selected()]
        inst = m["installed"]
        got = m.get("fetched")
        open_path(got["path"] if got else inst.get("download") or (
            inst["files"] and Path(inst["files"][0]["path"]).parent))

    def more_menu():
        m = engine.mods[selected()]
        inst = m["installed"]
        menu = tk.Menu(root, tearoff=0, bg=FIELD, fg=TEXT, activebackground=SEL,
                       activeforeground=TEXT, disabledforeground=DIM, bd=0, font=font)

        def item(label, cmd, on):
            menu.add_command(label=label, command=cmd, state="normal" if on else "disabled")
        b = buttons["more"]
        where = b.winfo_rootx(), b.winfo_rooty() + b.winfo_height() + int(4 * k)
        if is_local(selected()):
            item("Open its folder", open_folder, inst and inst["files"])
            item("Uninstall", forget, True)
            menu.tk_popup(*where)
            return
        item("Open on GitHub", lambda: open_outside("https://github.com/" + selected()), True)
        item("Options", options_dialog, True)
        menu.add_separator()
        item("Open its folder", open_folder, inst and (inst["files"] or inst.get("download")))
        if engine.status(selected())[0] == "skipped":
            item("Stop skipping this version", unskip, True)
        else:
            item("Skip this version", skip, engine.status(selected())[0] in ("update", "unsure"))
        item("I already have the latest installed", lambda: simple(engine.mark_installed),
             m["latest"] and engine.status(selected())[0] != "ok")
        item("Choose where its files go", lambda: install(ask=True), m["latest"])
        menu.add_separator()
        item("Uninstall", uninstall, inst)
        item("Uninstall and remove from list", forget, True)
        menu.tk_popup(*where)

    buttons = {}
    for name, label, cmd in (
            ("install", "Install", install), ("toggle", "Disable", toggle), ("back", "Roll back", rollback),
            ("more", "More", more_menu)):
        buttons[name] = ttk.Button(acts, text=label, command=cmd,
                                   style="Card.Main.TButton" if name == "install" else "Card.TButton")
        buttons[name].pack(side="left", padx=(0, 8))

    # many mods at once
    def trouble(problems):
        return "\n\n".join(f"{title_of(r)}: {text}" for r, text in list(problems.items())[:6]) + (
            f"\n\nand {len(problems) - 6} more" if len(problems) > 6 else "")

    def pause_or_resume():
        if still_busy():
            return
        back, count = bool(engine.paused()), len(engine.paused() or engine.active())

        def done(problems):
            refresh()
            count_done = f"{count - len(problems)} mod{'s' * (count - len(problems) != 1)}"
            say(f"Turned {count_done} back on." if back else
                f"Turned off {count_done}. Press Turn back on to get them back.")
            if problems and messagebox.askretrycancel(
                    APP, f"These couldn't be turned {'back on' if back else 'off'}. If the game is open, close it "
                         f"and press Retry.\n\n{trouble(problems)}", parent=root):
                run()

        def run():
            say("Turning your mods back on..." if back else "Turning all mods off...")
            background(engine.resume if back else engine.pause, done)
        run()

    def switch_profile(name):
        def done(problems):
            refresh()
            if not problems:
                say("Switched profiles.")
                return
            if messagebox.askretrycancel(APP, "These mods couldn't be switched. If the game is open, close it and press "
                                              "Retry. Press Cancel to go back to how it was.\n\n"
                                              + trouble(problems), parent=root):
                switch_profile(name)
            else:
                undo_switch()
        say("Switching profiles...")
        background(lambda: engine.use_profile(name), done)

    def undo_switch():
        def done(problems):
            refresh()
            say("" if problems else "Your mods are back to how they were.")
            if problems and messagebox.askretrycancel(APP, "These mods couldn't be put back. Close the game and press "
                                                           "Retry.\n\n" + trouble(problems), parent=root):
                undo_switch()
        background(engine.undo_profile, done)

    def offer_unfinished():
        """The app was closed, or crashed, while it was switching profiles."""
        name = engine.settings["switching"]["name"]
        if name in engine.profiles() and messagebox.askyesno(
                APP, f"Switching to the profile {name} didn't finish last time.\n\nFinish it now? Choose No to go "
                     "back to the mods you had on before.", parent=root):
            switch_profile(name)
        else:
            undo_switch()

    def profiles_dialog():
        if still_busy():
            return
        if engine.paused():
            messagebox.showinfo(APP, "All your mods are off right now. Picking a profile turns on the mods in it. To "
                                     "save a new one, press Turn back on first.", parent=root)
        d, f = dialog("Profiles")
        ttk.Label(f, text="Profiles", style="Title.TLabel").pack(anchor="w")
        ttk.Label(f, style="Muted.TLabel", justify="left", wraplength=int(480 * k),
                  text="A profile remembers which mods are on. Using one turns those on and all your other mods "
                       "off.").pack(anchor="w", pady=(2, 10))
        t = ttk.Treeview(f, columns=("mods",), show="tree headings", height=6, selectmode="browse")
        for c, label, width in (("#0", "Name", 280), ("mods", "Mods", 200)):
            t.heading(c, text=label, anchor="w")
            t.column(c, width=int(width * k), anchor="w")
        t.pack(fill="x")
        row = ttk.Frame(f)
        row.pack(fill="x", pady=(10, 0))
        names, info = [], tk.StringVar()

        def chosen():
            return names[int(t.selection()[0])] if t.selection() else None

        def fill(select=None):
            names[:] = sorted(engine.profiles(), key=str.lower)
            t.delete(*t.get_children())
            here = engine.current_profile()
            for i, name in enumerate(names):
                count = len(engine.profile_mods(name))
                t.insert("", "end", iid=str(i), text=name,
                         values=(f"{count} mod{'s' * (count != 1)}" + (", in use now" if name == here else ""),))
            if names:
                t.selection_set(str(names.index(select) if select in names else 0))
            for b in (use, over, drop):
                b.state(["!disabled" if names else "disabled"])
            refresh_buttons()

        def use_it(_=None):
            if name := chosen():
                d.destroy()
                switch_profile(name)

        def save(name):
            try:
                fill(engine.save_profile(name))
                info.set(f"Saved with the {len(engine.active())} mods that are on now.")
                box.delete(0, "end")
            except AppError as e:
                info.set(str(e))

        def save_over():
            if messagebox.askokcancel(APP, f"Replace the mods in {chosen()} with the ones that are on now?", parent=d):
                save(chosen())

        def save_new():
            name = " ".join(box.get().split())[:40]
            if name.lower() in map(str.lower, names):
                info.set("There's already a profile with that name.")
            else:
                save(name)

        def delete():
            if messagebox.askokcancel(APP, f"Delete the profile {chosen()}?\n\nYour mods stay as they are.", parent=d):
                engine.delete_profile(chosen())
                fill()
        use = ttk.Button(row, text="Use this profile", style="Main.TButton", command=use_it)
        use.pack(side="left")
        over = ttk.Button(row, text="Save current mods to it", command=save_over)
        over.pack(side="left", padx=8)
        drop = ttk.Button(row, text="Delete", command=delete)
        drop.pack(side="left")
        ttk.Label(f, text="New profile from the mods that are on now").pack(anchor="w", pady=(18, 4))
        row = ttk.Frame(f)
        row.pack(fill="x")
        box = ttk.Entry(row, font=font)
        box.pack(side="left", fill="x", expand=True)
        box.bind("<Return>", lambda e: save_new())
        ttk.Button(row, text="Save", command=save_new).pack(side="left", padx=(8, 0))
        ttk.Label(f, textvariable=info, style="Muted.TLabel").pack(anchor="w", pady=(6, 0))
        ttk.Button(f, text="Close", command=d.destroy).pack(anchor="e", pady=(6, 0))
        t.bind("<Double-1>", lambda e: t.identify_row(e.y) and use_it())
        fill(engine.current_profile())
        if not names:
            root.after(200, lambda: box.winfo_exists() and box.focus_set())
        run_dialog(d)

    def checklist(parent, rows, columns, height=8):
        """A list with boxes to tick. rows: (key, text, note, ticked or None if it can't be). Returns the
        ticked keys, which stay up to date."""
        ticked = {key for key, _, _, on in rows if on}
        table = ttk.Frame(parent)
        table.pack(fill="both", pady=(0, 10))
        t = ttk.Treeview(table, columns=("note",), show="tree headings", height=min(max(len(rows), 3), height),
                         selectmode="browse")
        for c, label, width in zip(("#0", "note"), columns, (330, 190)):
            t.heading(c, text=label, anchor="w")
            t.column(c, width=int(width * k), anchor="w")
        t.tag_configure("dim", foreground=DIM)
        side = ttk.Scrollbar(table, command=t.yview)
        t.configure(yscrollcommand=side.set)
        side.pack(side="right", fill="y")
        t.pack(fill="both")
        for i, (key, text, note, on) in enumerate(rows):
            t.insert("", "end", iid=str(i), text="  " + text, values=(note,), tags=("dim",) if on is None else (),
                     image=pictures["Check1" if on else "Check"])

        def flip(i):
            key, _, _, on = rows[int(i)]
            if on is not None:
                ticked.symmetric_difference_update({key})
                t.item(i, image=pictures["Check1" if key in ticked else "Check"])
                t.event_generate("<<Ticked>>")
        t.bind("<Button-1>", lambda e: t.identify_row(e.y) and flip(t.identify_row(e.y)))
        t.bind("<space>", lambda e: t.selection() and flip(t.selection()[0]))
        return ticked, t

    # finding a broken mod
    def hunt_dialog():
        """Start looking, or go on where it was left."""
        if busy["n"]:
            still_busy()
            return
        if not engine.settings.get("hunt") and engine.paused():
            messagebox.showinfo(APP, "Press Turn back on first, so the app can test the mods you play with.", parent=root)
            return
        d, outer = dialog("Find the broken mod")
        page = [None]
        wide = int(500 * k)

        def fresh(title, *texts):
            """A new page in the same window."""
            if page[0]:
                page[0].destroy()
            page[0] = f = ttk.Frame(outer)
            f.pack(fill="both", expand=True)
            tk.Frame(f, bg=BG, width=wide, height=1).pack()
            ttk.Label(f, text=title, style="Title.TLabel").pack(anchor="w")
            for text in texts:
                ttk.Label(f, text=text, justify="left", wraplength=wide).pack(anchor="w", pady=(6, 0))
            return f

        def bottom(f, *right):
            row = ttk.Frame(f)
            row.pack(fill="x", pady=(18, 0))
            for i, (text, command) in enumerate(right):
                ttk.Button(row, text=text, command=command, style="TButton" if i else "Main.TButton").pack(
                    side="right", padx=(8, 0))
            return row

        def intro():
            on = engine.active()
            f = fresh("Find the broken mod", "Use this when the game crashes or something is broken, and you don't know "
                      "which mod does it. The app turns some of your mods off, you try the game, and you tell the app "
                      "whether it's fixed. After a few rounds it knows which mod it is.",
                      "Tick the mods that should stay on the whole time. Loaders are already ticked, because other mods "
                      "don't run without them.")
            tk.Frame(f, bg=BG, height=px(10)).pack()
            keep, _ = checklist(f, [(r, title_of(r), "Loader" if engine.is_loader(r) else "", engine.is_loader(r))
                                    for r in sorted(on, key=lambda r: (not engine.is_loader(r), title_of(r).lower()))],
                                ("Keep on", ""))

            def start():
                try:
                    engine.hunt_start(keep)
                except AppError as e:
                    messagebox.showinfo(APP, str(e), parent=d)
                    return
                apply()
            bottom(f, ("Start", start), ("Cancel", d.destroy))

        def switching(work, then):
            """Change the mods, then go on. Offers another try when the game was still open."""
            fresh("Find the broken mod", "Switching mods...")

            def done(problems):
                refresh()
                if not d.winfo_exists():
                    return
                if not problems:
                    then()
                    return
                f = fresh("Some mods couldn't be switched", "Close the game, then try again.", trouble(problems))
                bottom(f, ("Try again", lambda: switching(work, then)), ("Later", d.destroy))
            background(work, done)

        def apply():
            switching(engine.hunt_apply, test)

        def answer(broken):
            engine.hunt_answer(broken)
            apply()

        def leave(keep_off):
            def finished():
                d.destroy()
                say("The broken mod is off, and your other mods are back on." if keep_off else
                    "Your mods are back to how they were.")
            switching(lambda: engine.hunt_end(keep_off), finished)

        def test():
            h = engine.settings["hunt"]
            on, names = engine.hunt_wanted(), lambda repos: ", ".join(map(title_of, repos[:12])) + (
                f" and {len(repos) - 12} more" if len(repos) > 12 else "")
            if h["step"] == "done":
                many = len(h["found"]) > 1
                f = fresh("Found it" if not many else "Found them", "The problem comes from " + names(h["found"]) + ".",
                          "Everything works without " + ("them" if many else "it") + ". Check whether the author has a newer "
                          "version or knows about the problem. If you keep " + ("them" if many else "it")
                          + " off, your other mods are turned back on.")
                bottom(f, (f"Keep {'them' if many else 'it'} off", lambda: leave(True)),
                       ("Turn everything back on", lambda: leave(False)))
                return
            if h["step"] == "kept":
                kept = [r for r in h["on"] if r not in h["order"]]
                f = fresh("It isn't one of those mods", "The problem is still there with all of them off."
                          + (f" These stayed on, so it could be one of them: {names(kept)}." if kept else ""),
                          "It can also come from a game or launcher update, or from mods that aren't on your list. Find "
                          "installed mods can add those.")
                row = bottom(f, ("Put my mods back", lambda: leave(False)))
                ttk.Button(row, text="Back", command=back).pack(side="left")
                return
            left = engine.hunt_left()
            f = fresh(f"Test {len(h['past']) + 1}", f"{len(on)} of your {len(h['on'])} mods are on for this test"
                      + (f": {names(on)}." if on else "."),
                      "Open the game and do what made it crash or break. Then close the game and say what happened.",
                      f"About {left} test{'s' * (left != 1)} to go, with this one." if left > 1 else "This should be the last test.")
            row = ttk.Frame(f)
            row.pack(fill="x", pady=(16, 0))
            ttk.Button(row, text="Still broken", style="Main.TButton", command=lambda: answer(True)).pack(side="left")
            ttk.Button(row, text="It works now", style="Main.TButton", command=lambda: answer(False)).pack(
                side="left", padx=8)
            ttk.Button(row, text="Open the launcher", command=lambda: open_launcher(d)).pack(side="right")
            row = ttk.Frame(f)
            row.pack(fill="x", pady=(18, 0))
            if h["past"]:
                ttk.Button(row, text="Undo last answer", command=back).pack(side="left")
            ttk.Button(row, text="Continue later", command=d.destroy).pack(side="right")
            ttk.Button(row, text="Stop and put my mods back", command=lambda: leave(False)).pack(side="right", padx=8)

        def back():
            engine.hunt_back()
            apply()
        if engine.settings.get("hunt"):
            root.after(50, apply)
            fresh("Find the broken mod", "Switching mods...")
        else:
            intro()
        run_dialog(d)
        refresh()
        if engine.settings.get("hunt"):
            say("Still looking for the broken mod, so some mods are off. Press Continue search to go on.")

    # sharing
    def share_menu():
        menu = tk.Menu(root, tearoff=0, bg=FIELD, fg=TEXT, activebackground=SEL, activeforeground=TEXT,
                       disabledforeground=DIM, bd=0, font=font)
        menu.add_command(label="Share my mod list", command=share_list,
                         state="normal" if any(m["installed"] for m in engine.mods.values()) else "disabled")
        menu.add_command(label="Open a mod list", command=lambda: still_busy() or open_list(
            (pick_files(root, "Choose a mod list", last_place[0]) or [None])[0]))
        menu.tk_popup(share_btn.winfo_rootx(), share_btn.winfo_rooty() + share_btn.winfo_height() + int(4 * k))

    def share_list():
        if still_busy():
            return

        def show(found):
            public, left = found
            say("")
            if not public:
                messagebox.showinfo(APP, "None of your mods can be shared:\n\n" + "\n".join(
                    f"{title_of(r)}: {why}" for r, why in list(left.items())[:12]), parent=root)
                return
            on = {r for r in public if engine.mods[r]["enabled"] or r in engine.paused()}
            d, f = dialog("Share your mod list")
            ttk.Label(f, text="Share your mod list", style="Title.TLabel").pack(anchor="w")
            ttk.Label(f, style="Muted.TLabel", justify="left", wraplength=int(520 * k),
                      text="Saves a small file you can send to a friend. They open it with Share, or drop it on the "
                           "app's window, and get the newest version of each mod from GitHub. The file only holds the mods' "
                           "GitHub names and which download you use.").pack(anchor="w", pady=(2, 10))
            ticked, _ = checklist(f, [(r, r, "" if r in on else "Off right now", r in on)
                                      for r in sorted(public, key=str.lower)], ("Mod", ""))
            if left:
                ttk.Label(f, style="Muted.TLabel", justify="left", wraplength=int(520 * k),
                          text="Left out:\n" + "\n".join(f"{title_of(r)} ({why})" for r, why in list(left.items())[:6])
                               + (f"\nand {len(left) - 6} more" if len(left) > 6 else "")).pack(anchor="w")

            def save():
                if not ticked:
                    messagebox.showinfo(APP, "Tick at least one mod.", parent=d)
                    return
                if not (path := pick_save(d, "Save your mod list", "my-gta6-mods.json")):
                    return
                try:
                    engine.write_list(path, sorted(ticked, key=str.lower))
                except AppError as e:
                    messagebox.showerror(APP, str(e), parent=d)
                    return
                d.destroy()
                say(f"Saved {Path(path).name} with {len(ticked)} mod{'s' * (len(ticked) != 1)}.")
                open_path(Path(path).parent)
            ok_cancel(d, f, "Save", save)
            run_dialog(d)
        say("Checking which mods can be shared...")
        background(engine.shareable, lambda found: root.after(10, lambda: show(found)))

    def open_list(path):
        if not path or still_busy():
            return
        if not engine.settings["game"]:
            messagebox.showinfo(APP, "Choose your launcher's folder first.", parent=root)
            settings_dialog()
            return
        try:
            items = read_list(path)
        except AppError as e:
            messagebox.showerror(APP, str(e), parent=root)
            return
        last_place[0] = str(Path(path).parent)
        have = {r.lower() for r, m in engine.mods.items() if m["installed"]}
        d, f = dialog("Mods in this list")
        ttk.Label(f, text="Mods in this list", style="Title.TLabel").pack(anchor="w")
        ttk.Label(f, style="Muted.TLabel", justify="left", wraplength=int(520 * k),
                  text="Nothing has been downloaded yet. Mods can do anything a program can, so only install ones you "
                       "trust. You'll get the newest version of each.").pack(anchor="w", pady=(2, 10))
        ticked, t = checklist(f, [(x["repo"], x["repo"], "Already installed" if x["repo"].lower() in have else "",
                                   None if x["repo"].lower() in have else True) for x in items], ("Mod", ""), 10)

        def look():
            if t.selection():
                open_outside("https://github.com/" + items[int(t.selection()[0])]["repo"])

        def go():
            wanted = [x for x in items if x["repo"] in ticked]
            d.destroy()

            def done(result):
                good, bad = result
                refresh()
                say(f"Installed {len(good)} of {len(wanted)} mods from the list.")
                if bad:
                    messagebox.showwarning(APP, "These weren't installed. The ones on your list can be installed from "
                                                "there.\n\n" + trouble(bad), parent=root)
            background(lambda: engine.install_list(wanted, lambda text: events.put(("say", text)), progress), done)

        def count(_=None):
            button.configure(text=f"Install {len(ticked)} mod{'s' * (len(ticked) != 1)}")
            button.state(["!disabled" if ticked else "disabled"])
        row = ttk.Frame(f)
        row.pack(fill="x", pady=(6, 0))
        ttk.Button(row, text="Open on GitHub", command=look).pack(side="left")
        button = ttk.Button(row, style="Main.TButton", command=go)
        button.pack(side="right")
        ttk.Button(row, text="Cancel", command=d.destroy).pack(side="right", padx=8)
        t.bind("<<Ticked>>", count)
        count()
        run_dialog(d)

    # playing
    def open_launcher(parent=root):
        """Open the launcher, asking once which program it is."""
        st = engine.settings
        if not st["launcher"]:
            found = find_launcher(engine)
            if found and messagebox.askyesno(APP, f"Is this your launcher?\n\n{found}\n\nPlay will open it from now on. "
                                                  "You can change it in Settings.", parent=parent):
                st["launcher"] = found
            else:
                if not found:
                    messagebox.showinfo(APP, "Choose the program you start the game with. Play will open it from now on.",
                                        parent=parent)
                picked = pick_files(parent, "Choose your launcher", st["game"])
                if len(picked) != 1:
                    return
                st["launcher"] = os.path.normpath(picked[0])
            engine.save()
        try:
            start_launcher(st["launcher"])
            say("Opening your launcher...")
        except AppError as e:
            messagebox.showerror(APP, str(e), parent=parent)

    def play():
        if busy["n"]:
            still_busy()
            return
        waiting = [r for r in engine.mods if engine.mods[r]["enabled"] and engine.status(r)[0] == "update"]
        if waiting and not engine.settings.get("hunt"):
            answer = messagebox.askyesnocancel(
                APP, f"{len(waiting)} mod{'s have updates' if len(waiting) != 1 else ' has an update'} waiting:\n\n"
                + "\n".join(map(title_of, waiting[:10])) + (f"\nand {len(waiting) - 10} more" if len(waiting) > 10 else "")
                + "\n\nUpdate first? Choose No to play now.", parent=root)
            if answer is None:
                return
            if answer:
                update_all(ask=False)
                return
        open_launcher()

    # dropping files on the window
    drops = []

    def next_drop():
        """Add dropped mods one after the other, each when the one before is done."""
        if drops and not busy["n"] and not root.grab_current():
            add_local(drops.pop(0))
        if drops:
            root.after(300, next_drop)

    def dropped(paths):
        paths = [p for p in paths if os.path.exists(p)]
        if not paths or drops or root.grab_current() or still_busy():
            return
        if len(paths) == 1 and paths[0].lower().endswith(".json"):
            open_list(paths[0])
            return
        if not engine.settings["game"]:
            messagebox.showinfo(APP, "Choose your launcher's folder first.", parent=root)
            settings_dialog()
            return
        # Several packed mods or folders are a mod each. Loose files belong together.
        apart = len(paths) > 1 and all(os.path.isdir(p) or is_packed(p) for p in paths) \
            and not first_part([Path(p) for p in paths])
        drops[:] = [[p] for p in paths] if apart else [paths]
        next_drop()

    def allow_drops():
        """Without tkdnd the window works as before, only without this."""
        before, hint_text = [""], "Drop it to add it."

        def drop(data):
            over(False)
            paths = root.tk.splitlist(data)
            root.after(50, lambda: dropped(paths))      # after(), so the file manager doesn't have to wait
            return "copy"

        def over(on):
            if on and not busy["n"]:
                before[0] = status.get()
                status.set(hint_text)
            elif status.get() == hint_text:
                status.set(before[0])
            return "copy"
        try:
            if not (place := drop_library()):
                return
            root.tk.call("lappend", "auto_path", str(place))
            root.tk.call("package", "require", "tkdnd")
            root.tk.call("tkdnd::drop_target", "register", root, "DND_Files")
            for event, fn, extra in (("Drop:DND_Files", drop, " %D"), ("DropEnter", lambda: over(True), ""),
                                     ("DropLeave", lambda: over(False), "")):
                root.tk.call("bind", root, f"<<{event}>>", root.register(fn) + extra)
        except tk.TclError as e:
            LOG.info("Dropping files isn't available: %s", e)

    # dialogs
    def dialog(title):
        d = tk.Toplevel(root, bg=BG)
        d.withdraw()
        d.title(title)
        d.transient(root)
        d.resizable(False, False)
        f = ttk.Frame(d, padding=18)
        f.pack(fill="both", expand=True)
        d.bind("<Escape>", lambda e: d.destroy())
        return d, f

    def run_dialog(d):
        d.update_idletasks()
        x = root.winfo_rootx() + (root.winfo_width() - d.winfo_reqwidth()) // 2
        y = root.winfo_rooty() + (root.winfo_height() - d.winfo_reqheight()) // 3
        d.geometry(f"+{max(x, 0)}+{max(y, 0)}")
        dark_title(d)
        d.deiconify()
        d.wait_visibility()
        d.grab_set()
        d.focus_force()
        root.wait_window(d)

    def ok_cancel(d, f, label, ok):
        row = ttk.Frame(f)
        row.pack(fill="x", pady=(16, 0))
        ttk.Button(row, text=label, style="Main.TButton", command=ok).pack(side="right")
        ttk.Button(row, text="Cancel", command=d.destroy).pack(side="right", padx=8)

    def pick_asset(repo, assets):
        d, f = dialog("Choose a download")
        ttk.Label(f, text=f"{repo} has several files. Which one do you use?").pack(anchor="w")
        ttk.Label(f, text="Your choice is remembered for future updates.", style="Muted.TLabel").pack(
            anchor="w", pady=(0, 10))
        ranked = sorted(assets, key=lambda a: -score_asset(a["name"]))
        var, out = tk.IntVar(value=0), []
        for i, a in enumerate(ranked[:15]):
            ttk.Radiobutton(f, text=f"{a['name']}   ({a['size'] / 1048576:.1f} MB)", value=i,
                            variable=var).pack(anchor="w", pady=2)

        def ok():
            out.append(ranked[var.get()])
            d.destroy()
        ok_cancel(d, f, "Download", ok)
        run_dialog(d)
        return out[0] if out else None

    def placement(plan):
        """Show where every file goes and let the user change it. True means go ahead."""
        repo = plan["repo"]
        rules = dict(engine.mods[repo].get("rules", {}))
        d, f = dialog("Where the files go")
        ttk.Label(f, text=f"{title_of(repo)}  {plan['latest']['label']}", style="Title.TLabel").pack(anchor="w")
        note = tk.StringVar()
        ttk.Label(f, textvariable=note, style="Muted.TLabel", wraplength=int(800 * k), justify="left").pack(
            anchor="w", pady=(2, 10))
        table = ttk.Frame(f)
        table.pack(fill="both")
        t = ttk.Treeview(table, columns=("to",), height=12, selectmode="extended")
        t.heading("#0", text="File in this mod", anchor="w")
        t.heading("to", text="Goes to", anchor="w")
        t.column("#0", width=int(430 * k))
        t.column("to", width=int(380 * k), anchor="w")
        for tag, color in (("ask", COLORS["update"]), ("skip", MUTED), ("rule", COLORS["got"])):
            t.tag_configure(tag, foreground=color)
        side = ttk.Scrollbar(table, command=t.yview)
        t.configure(yscrollcommand=side.set)
        side.pack(side="right", fill="y")
        t.pack(fill="both")

        def where_text(e):
            if e["dest"]:
                return engine.short(Path(e["dest"]).parent)
            return {"ask": "You choose (ignored if you don't)", "skip": "Not needed"}.get(e["why"], "Ignored")

        def fill():
            chosen, first = t.selection(), not t.get_children()
            opened = {x for x in all_rows() if t.item(x, "open")}
            t.delete(*t.get_children())
            inside = {}
            for e in plan["entries"]:
                parts = e["rel"].split("/")
                for n in range(1, len(parts)):
                    here = "/".join(parts[:n]) + "/"
                    inside.setdefault(here, []).append(e)
                    if not t.exists(here):
                        t.insert("/".join(parts[:n - 1]) + "/" if n > 1 else "", "end", iid=here,
                                 text=parts[n - 1] + "/", open=first or here in opened)
                t.insert("/".join(parts[:-1]) + "/" if len(parts) > 1 else "", "end", iid=e["rel"],
                         text=parts[-1], values=(where_text(e),), tags=(e["why"],))
            for here, group in inside.items():
                texts, whys = {where_text(e) for e in group}, {e["why"] for e in group}
                t.item(here, values=(texts.pop() if len(texts) == 1 else "Mixed, open to see",),
                       tags=("ask" if "ask" in whys else whys.pop() if len(whys) == 1 else "",))
            t.selection_set([x for x in chosen if t.exists(x)])
            if plan["conflicts"]:
                note.set("Can't install yet, these files belong to another mod: "
                         + ", ".join(plan["conflicts"][:6]))
            else:
                note.set(plan["note"] or "Everything was recognised. Change anything you like, or just install.")
            if len(note.get()) < 110:
                note.set(note.get() + "\n")     # keep two lines so the buttons don't jump
            go.state(["disabled" if plan["conflicts"] or not plan["items"] else "!disabled"])

        def all_rows(parent=""):
            for x in t.get_children(parent):
                yield x
                yield from all_rows(x)

        def send(target):
            picked = t.selection()
            if not picked:
                messagebox.showinfo(APP, "Select one or more files or folders in the list first.", parent=d)
                return
            if target == "other":
                p = pick_folder(d, "Folder for these files", str(expand(engine.settings["game"])))
                if not p:
                    return
                target = "path:" + os.path.normpath(p)
            for x in picked:
                key = rule_key(x)
                for old in [o for o in rules if o == key or (key.endswith("/") and o.startswith(key))]:
                    del rules[old]
                if target:
                    rules[key] = target
            engine.replan(plan, rules)
            fill()

        row = ttk.Frame(f)
        row.pack(fill="x", pady=(10, 0))
        ttk.Label(row, text="Send selected to").pack(side="left", padx=(0, 8))
        for label, target in (("Root", "root"), ("mods", "mods"), ("plugins", "plugins"), ("scripts", "scripts"),
                              ("Other folder", "other"), ("Ignore", "ignore"), ("Automatic", None)):
            ttk.Button(row, text=label, width=-6, command=lambda x=target: send(x)).pack(side="left", padx=(0, 6))
        remember = tk.BooleanVar(value=True)
        ttk.Checkbutton(f, text="Remember this for the mod's future updates", variable=remember).pack(
            anchor="w", pady=(12, 0))
        yes = []

        def finish(just_download):
            if just_download:
                plan.update(mode="download", conflicts=[])
                if remember.get():
                    engine.mods[repo]["layout"] = "download"
            else:
                for rel in plan["ask"]:
                    rules[rule_key(rel)] = "ignore"
                engine.replan(plan, rules)
                if remember.get():
                    engine.mods[repo]["rules"] = rules
            engine.save()
            yes.append(1)
            d.destroy()
        end = ttk.Frame(f)
        end.pack(fill="x", pady=(12, 0))
        go = ttk.Button(end, text="Install", style="Main.TButton", command=lambda: finish(False))
        go.pack(side="right")
        if not is_local(repo):
            ttk.Button(end, text="Just download", command=lambda: finish(True)).pack(side="right", padx=(8, 0))
        ttk.Button(end, text="Cancel", command=d.destroy).pack(side="right", padx=8)
        fill()
        run_dialog(d)
        return bool(yes)

    def options_dialog():
        repo = selected()
        m = engine.mods[repo]
        d, f = dialog("Options")
        ttk.Label(f, text=repo, style="Title.TLabel").pack(anchor="w", pady=(0, 10))
        pre = tk.BooleanVar(value=m["prerelease"])
        ttk.Checkbutton(f, text="Include pre-releases", variable=pre).pack(anchor="w")
        ttk.Label(f, text="How to install").pack(anchor="w", pady=(14, 2))
        layout = tk.StringVar(value=m["layout"])
        for key, label in LAYOUTS.items():
            ttk.Radiobutton(f, text=label, value=key, variable=layout).pack(anchor="w")
        ttk.Label(f, text="Folder, for the one-folder option").pack(anchor="w", pady=(14, 2))
        folder = tk.StringVar(value=m["folder"])
        ttk.Entry(f, textvariable=folder, width=60, font=font).pack(fill="x", ipady=3)
        ttk.Label(f, text="Which download to use, * matches anything (blank = decide for me)").pack(
            anchor="w", pady=(14, 2))
        pattern = tk.StringVar(value=m["pattern"])
        ttk.Entry(f, textvariable=pattern, font=font).pack(fill="x", ipady=3)

        def ok():
            recheck = pre.get() != m["prerelease"]
            m.update(prerelease=pre.get(), layout=layout.get(), folder=folder.get().strip(),
                     pattern=pattern.get().strip())
            engine.save()
            d.destroy()
            if recheck:
                background(lambda: engine.check(repo))
        ok_cancel(d, f, "Save", ok)
        run_dialog(d)

    def pick_root(parent):
        """Ask for the launcher's folder, catching the usual wrong picks. None if cancelled."""
        p = pick_folder(parent, "Choose your launcher's main folder")
        if not p:
            return None
        p = Path(os.path.normpath(p))
        up = p
        while up.name.lower() in KNOWN_DIRS | {"bin"} and up.parent != up:
            up = up.parent
        if up != p:
            if messagebox.askyesno(APP, f"{p.name} is a folder inside your launcher's folder.\n\n"
                                        f"Use this one instead?\n{up}", parent=parent):
                p = up
        elif not (any(p.glob("*.exe")) or any((p / "bin").glob("*.exe"))
                  or any((b / d).is_dir() for b in (p, p / "bin") for d in KNOWN_DIRS)):
            if not messagebox.askyesno(APP, "This doesn't look like a launcher folder. It has no .exe and no "
                                            f"mods, plugins or scripts folder.\n\nUse it anyway?\n{p}",
                                       parent=parent):
                return None
        return p

    def token_fields(f):
        """Explanation, steps and box for a GitHub token. Returns the box's value."""
        ttk.Label(f, justify="left", wraplength=int(560 * k), style="Muted.TLabel",
                  text="Without a token, GitHub allows 60 checks an hour. With a free one it's 5,000, which helps "
                       "if you have a lot of mods.").pack(anchor="w", pady=(2, 8))
        ttk.Label(f, justify="left", wraplength=int(560 * k),
                  text="1.  Press Get a token and sign in to GitHub.\n"
                       "2.  Type any name and choose when it expires.\n"
                       "3.  Leave the access and permission settings alone. None are needed.\n"
                       "4.  Press Generate token, copy it and paste it here.").pack(anchor="w")
        row = ttk.Frame(f)
        row.pack(fill="x", pady=(10, 0))
        value, show = tk.StringVar(), tk.BooleanVar()
        ttk.Button(row, text="Get a token", command=lambda: open_outside(TOKEN_PAGE)).pack(
            side="left", padx=(0, 8))
        box = ttk.Entry(row, textvariable=value, show="\u2022", font=font, width=44)
        box.pack(side="left", fill="x", expand=True, ipady=3)
        ttk.Checkbutton(row, text="Show", variable=show, command=lambda: box.configure(
            show="" if show.get() else "\u2022")).pack(side="left", padx=(8, 0))
        ttk.Label(f, justify="left", wraplength=int(560 * k), style="Muted.TLabel",
                  text="Your token is saved only on this PC" + (", encrypted by Windows" if WINDOWS else "")
                       + ". It's never sent to anyone except GitHub. Don't share it with anyone.").pack(
            anchor="w", pady=(8, 0))
        return value

    def try_token(d, token, info, button, then):
        """Check a token with GitHub, save it, then carry on."""
        info.set("Checking the token with GitHub...")
        button.state(["disabled"])

        def work():
            try:
                check_token(token)
                engine.save_token(token)
            except AppError as e:
                return str(e)
            return ""

        def done(problem):
            if d.winfo_exists():
                button.state(["!disabled"])
                info.set(problem)
                if not problem:
                    then()
        background(work, done)

    def first_run():
        """Shown until a folder is chosen. Closing it closes the app."""
        d, f = dialog("Welcome")
        d.unbind("<Escape>")
        ttk.Label(f, text="1. Choose your launcher's folder", style="Title.TLabel").pack(anchor="w")
        ttk.Label(f, justify="left", wraplength=int(560 * k), style="Muted.TLabel",
                  text="Pick the main folder of the launcher you play GTA 6 with. It's the one that has mods, "
                       "plugins and scripts in it, or a bin folder with those inside.").pack(anchor="w", pady=(2, 8))
        row = ttk.Frame(f)
        row.pack(fill="x")
        chosen, finished, shown = [], [], tk.StringVar(value="No folder chosen yet")

        def choose():
            if p := pick_root(d):
                chosen[:] = [p]
                shown.set(str(p))
                go.state(["!disabled"])
        ttk.Button(row, text="Choose folder", command=choose).pack(side="left", padx=(0, 10))
        ttk.Label(row, textvariable=shown, wraplength=int(420 * k)).pack(side="left")

        ttk.Label(f, text="2. Add a GitHub token (optional)", style="Title.TLabel").pack(anchor="w", pady=(22, 0))
        token, info = token_fields(f), tk.StringVar()
        ttk.Label(f, textvariable=info, foreground=COLORS["update"], wraplength=int(560 * k),
                  justify="left").pack(anchor="w", pady=(8, 0))

        def finish():
            finished.append(1)
            d.destroy()

        def ok():
            text = token.get().strip()
            if text:
                try_token(d, text, info, go, finish)
            else:
                finish()
        end = ttk.Frame(f)
        end.pack(fill="x", pady=(10, 0))
        go = ttk.Button(end, text="Continue", style="Main.TButton", command=ok)
        go.pack(side="right")
        go.state(["disabled"])
        ttk.Button(end, text="Quit", command=d.destroy).pack(side="right", padx=8)
        ttk.Label(end, text="You can change both later in Settings.", style="Muted.TLabel").pack(side="left")
        run_dialog(d)
        if not finished:
            close()
            return
        engine.settings.update(detect_style(chosen[0]), game=str(chosen[0]), style_checked=True)
        engine.save()
        say(f"Using {chosen[0]}")
        if messagebox.askyesno(APP, "Look for mods you already have in this folder?", parent=root):
            scan()

    def token_dialog(parent):
        d, f = dialog("GitHub token")
        d.transient(parent)
        ttk.Label(f, text="GitHub token", style="Title.TLabel").pack(anchor="w")
        if TOKEN["saved"]:
            ttk.Label(f, text="GitHub rejected your saved token. It may have expired, so add a new one."
                      if TOKEN["rejected"] else "You have a token saved. Paste a new one to replace it.",
                      foreground=COLORS["update" if TOKEN["rejected"] else "ok"]).pack(anchor="w", pady=(4, 0))
        token, info = token_fields(f), tk.StringVar()
        ttk.Label(f, textvariable=info, foreground=COLORS["update"], wraplength=int(560 * k),
                  justify="left").pack(anchor="w", pady=(8, 0))

        def ok():
            if token.get().strip():
                try_token(d, token.get().strip(), info, go, d.destroy)
            else:
                info.set("Paste a token first.")

        def remove():
            try:
                engine.save_token("")
            except AppError as e:
                info.set(str(e))
                return
            d.destroy()
        end = ttk.Frame(f)
        end.pack(fill="x", pady=(10, 0))
        go = ttk.Button(end, text="Save token", style="Main.TButton", command=ok)
        go.pack(side="right")
        ttk.Button(end, text="Cancel", command=d.destroy).pack(side="right", padx=8)
        if TOKEN["saved"]:
            ttk.Button(end, text="Remove token", command=remove).pack(side="left")
        run_dialog(d)

    def offer_move():
        """Mods installed before the folder settings changed can follow them."""
        st = engine.settings
        now = [st[n] for n in ("game", "dlls", "plugins", "scripts", "loader")]
        try:
            if ignored_mods(folders(st)):
                now.append("bin only")
        except AppError:
            return
        if busy["n"] or st.get("placed_for") == now:
            return
        wrong = engine.misplaced()
        if wrong:
            names = "\n".join(sorted(map(title_of, wrong))[:12]) + (f"\nand {len(wrong) - 12} more" if len(wrong) > 12 else "")
            if messagebox.askyesno(APP, f"Your launcher uses {st['dlls']}, {st['plugins']} and {st['scripts']}, but "
                                        f"these mods are in other folders:\n\n{names}\n\n"
                                        "Move them to the right ones? Close the game first.", parent=root):
                moved, problems = engine.move_misplaced()
                say(f"Moved {moved} mod{'s' * (moved != 1)}")
                refresh()
                if problems:
                    messagebox.showwarning(APP, "Some mods need a look:\n\n" + "\n\n".join(problems[:8]), parent=root)
                    return      # ask again next time
        st["placed_for"] = now
        engine.save()

    def settings_dialog(tab="General"):
        d, outer = dialog("Settings")
        tabs = ttk.Notebook(outer)
        tabs.pack(fill="both", expand=True)
        pages = {}
        for name in ("General", "Help", "About"):
            pages[name] = ttk.Frame(tabs, padding=(0, int(18 * k), 0, 0))
            tabs.add(pages[name], text=name)
        general_page(d, pages["General"])
        help_page(d, pages["Help"])
        about_page(d, pages["About"])
        tabs.select(pages[tab])
        run_dialog(d)

    def general_page(d, f):
        st = engine.settings
        start = tk.BooleanVar(value=st["check_on_start"])
        game, dll, plug, scr, loader, launcher = (tk.StringVar(value=st[x]) for x in (
            "game", "dlls", "plugins", "scripts", "loader", "launcher"))
        ttk.Label(f, text="Root folder (your launcher's main folder)").pack(anchor="w")
        row = ttk.Frame(f)
        row.pack(fill="x", pady=(2, 12))
        ttk.Entry(row, textvariable=game, width=58, font=font).pack(side="left", fill="x", expand=True, ipady=3)

        def browse():
            if p := pick_folder(d, "Choose your launcher's main folder", game.get()):
                game.set(os.path.normpath(p))
                use_style(detect_style(p))
        ttk.Button(row, text="Browse", command=browse).pack(side="left", padx=(8, 0))

        def use_style(style):
            for key, var in (("dlls", dll), ("plugins", plug), ("scripts", scr), ("loader", loader)):
                var.set(style[key])
        styles = ttk.Frame(f)
        styles.pack(fill="x", pady=(0, 12))
        ttk.Label(styles, text="Folder style").pack(side="left", padx=(0, 8))
        for label, in_bin in (("root/mods (VODKA)", False), ("root/bin/mods (Larp)", True)):
            ttk.Button(styles, text=label, command=lambda b=in_bin: use_style(
                style_folders(expand(game.get()), b))).pack(side="left", padx=(0, 8))
        grid = ttk.Frame(f)
        grid.pack(fill="x")
        for i, (label, var) in enumerate(((".dll mods and file replacements go in", dll), (".asi plugins go in", plug),
                                          ("Lua and Luau scripts go in", scr),
                                          ("Loader files like dinput8.dll go in", loader))):
            grid.columnconfigure(i % 2, weight=1, uniform="half")
            side = (0, 6) if i % 2 == 0 else (6, 0)
            ttk.Label(grid, text=label).grid(row=i // 2 * 2, column=i % 2, sticky="w", padx=side)
            ttk.Entry(grid, textvariable=var, font=font).grid(row=i // 2 * 2 + 1, column=i % 2, sticky="ew",
                                                              ipady=3, padx=side, pady=(2, 10))
        ttk.Label(f, style="Muted.TLabel", justify="left", wraplength=int(520 * k),
                  text="The style is picked for you when you browse to a folder. Use names inside the root "
                       "folder, or full paths. A single . means the root folder itself.").pack(anchor="w")
        ttk.Label(f, text="Launcher that Play opens (a program, or an address like steam://rungameid/123)").pack(
            anchor="w", pady=(12, 0))
        row = ttk.Frame(f)
        row.pack(fill="x", pady=(2, 0))
        ttk.Entry(row, textvariable=launcher, font=font).pack(side="left", fill="x", expand=True, ipady=3)

        def find_program():
            if picked := pick_files(d, "Choose your launcher", game.get()):
                launcher.set(os.path.normpath(picked[0]))
        ttk.Button(row, text="Browse", command=find_program).pack(side="left", padx=(8, 0))
        ttk.Checkbutton(f, text="Check for mod and app updates automatically", variable=start).pack(
            anchor="w", pady=(12, 0))
        ttk.Label(f, style="Muted.TLabel", justify="left", wraplength=int(520 * k),
                  text="When the app opens, every half hour, and when you come back to its window.").pack(anchor="w")
        row = ttk.Frame(f)
        row.pack(fill="x", pady=(12, 0))
        about = tk.StringVar()

        def tell():
            about.set("Rejected by GitHub, add a new one" if TOKEN["rejected"] else "Saved on this PC"
                      if TOKEN["saved"] else "Using GITHUB_TOKEN from your system" if github_token()
                      else "Not set (optional)")

        def edit_token():
            token_dialog(d)
            if d.winfo_exists():
                d.grab_set()
                tell()
        ttk.Button(row, text="GitHub token", command=edit_token).pack(side="left", padx=(0, 10))
        ttk.Label(row, textvariable=about, style="Muted.TLabel").pack(side="left")
        tell()

        if not WINDOWS:
            row = ttk.Frame(f)
            row.pack(fill="x", pady=(8, 0))
            menu_text, menu_info = tk.StringVar(), tk.StringVar()

            def tell_menu():
                here = menu_target() == str(PROGRAM)
                menu_text.set("Remove from app menu" if here else "Add to app menu")
                menu_info.set("In your app menu" if here else "Lets you open and pin it like other apps")

            def change_menu():
                try:
                    (remove_from_menu if menu_target() == str(PROGRAM) else add_to_menu)()
                except AppError as e:
                    messagebox.showerror(APP, str(e), parent=d)
                tell_menu()
            ttk.Button(row, textvariable=menu_text, command=change_menu).pack(side="left", padx=(0, 10))
            ttk.Label(row, textvariable=menu_info, style="Muted.TLabel").pack(side="left")
            tell_menu()

        def ok():
            if game.get() and not expand(game.get()).is_dir():
                messagebox.showerror(APP, "That folder doesn't exist.", parent=d)
                return
            fresh = game.get().strip() and game.get().strip() != st["game"]
            st.update(launcher=launcher.get().strip(), game=game.get().strip(), plugins=plug.get().strip() or "plugins",
                      scripts=scr.get().strip() or "scripts",
                      dlls=dll.get().strip() or "mods", loader=loader.get().strip() or ".", check_on_start=start.get(),
                      style_checked=True)
            engine.save()
            d.destroy()
            offer_move()
            if fresh and not busy["n"] and messagebox.askyesno(
                    APP, "Look for mods you already have in this folder?", parent=root):
                scan()
        ok_cancel(d, f, "Save", ok)

    def help_page(d, f):
        wide = int(560 * k)

        def box(height):
            t = tk.Text(f, height=height, bg=FIELD, fg=TEXT, font=font, wrap="word", relief="flat", bd=0,
                        padx=px(10), pady=px(8), insertbackground=TEXT, selectbackground=SEL, undo=True,
                        highlightthickness=1, highlightbackground=LINE, highlightcolor=ACCENT)
            t.bind("<Tab>", lambda e: (e.widget.tk_focusNext().focus_set(), "break")[1])
            t.pack(fill="x", pady=(4, 0))
            return t
        ttk.Label(f, text="Report a bug", style="Title.TLabel").pack(anchor="w")
        ttk.Label(f, style="Muted.TLabel", justify="left", wraplength=wide,
                  text="Opens a filled-in report on GitHub in your browser. You can read and change it there, and "
                       "nothing is sent until you submit it. You need a free GitHub account.").pack(
            anchor="w", pady=(2, 10))
        ttk.Label(f, text="What happened?").pack(anchor="w")
        what = box(4)
        ttk.Label(f, text="Is it about one mod?").pack(anchor="w", pady=(10, 0))
        nothing, names = "No, or not sure", sorted(engine.mods)
        about = ttk.Combobox(f, values=[nothing, *(n for n in names if not is_local(n))], state="readonly", font=font)
        about.set(nothing)
        about.pack(fill="x", pady=(4, 0))
        ttk.Label(f, style="Muted.TLabel", justify="left", wraplength=wide,
                  text="The report includes the app's log and your mod list. Your token, user name, folder locations "
                       "and the names of private mods are removed.").pack(anchor="w", pady=(10, 0))
        row = ttk.Frame(f)
        row.pack(fill="x", pady=(10, 0))
        send = ttk.Button(row, text="Report on GitHub", style="Main.TButton")
        send.pack(side="left")
        look = ttk.Button(row, text="View or save the log")
        look.pack(side="left", padx=8)
        info = tk.StringVar(value="\n")
        ttk.Label(f, textvariable=info, justify="left", wraplength=wide).pack(anchor="w", pady=(8, 0))

        def with_report(then):
            """Build the report off the UI thread, then use it if the window is still open."""
            if busy["n"]:
                info.set("Wait until the app has finished what it's doing, then try again.\n")
                return
            for b in (send, look):
                b.state(["disabled"])
            info.set("Preparing the log...\n")

            def done(report):
                if d.winfo_exists():
                    for b in (send, look):
                        b.state(["!disabled"])
                    info.set("\n")
                    root.after(10, lambda: d.winfo_exists() and then(report))    # after(), so results keep arriving
            background(lambda: make_report(engine), done)

        def report_bug(report):
            repo = about.get() if about.get() in engine.mods else ""
            url, whole = bug_url(engine, report, what.get("1.0", "end"), repo)
            if whole:
                info.set("Your browser is opening the report. Check it over, then submit it.\n")
            else:
                try:
                    path = save_report(engine, report["text"])
                    info.set(f"The log was too long to fit. The full one is saved as {path.name} in "
                             f"{path.parent.name}. Drag it into the report before you submit it.")
                except AppError as e:
                    info.set(str(e))
            open_long_url(engine, url)
        send.configure(command=lambda: with_report(report_bug))
        look.configure(command=lambda: with_report(lambda report: log_dialog(d, report["text"])))

        tk.Frame(f, bg=LINE, height=1).pack(fill="x", pady=(px(10), px(16)))
        ttk.Label(f, text="Request a feature", style="Title.TLabel").pack(anchor="w")
        ttk.Label(f, text="What would you like the app to do?").pack(anchor="w", pady=(6, 0))
        idea = box(3)
        row = ttk.Frame(f)
        row.pack(fill="x", pady=(10, 0))
        ttk.Button(row, text="Request on GitHub", command=lambda: open_long_url(
            engine, feature_url(engine, idea.get("1.0", "end")))).pack(side="left")
        ttk.Button(row, text="Close", command=d.destroy).pack(side="right")

    def log_dialog(parent, text):
        d, f = dialog("Log")
        d.transient(parent)
        ttk.Label(f, style="Muted.TLabel", text="This is exactly what a report can include.").pack(anchor="w")
        holder = ttk.Frame(f)
        holder.pack(fill="both", expand=True, pady=(8, 0))
        t = tk.Text(holder, width=100, height=26, bg=FIELD, fg=TEXT, font=(code_family, 9), wrap="word",
                    relief="flat", bd=0, padx=px(10), pady=px(8), selectbackground=SEL, highlightthickness=0)
        bar = ttk.Scrollbar(holder, orient="vertical", command=t.yview)
        t.configure(yscrollcommand=bar.set)
        bar.pack(side="right", fill="y")
        t.pack(side="left", fill="both", expand=True)
        t.insert("1.0", text)
        t.configure(state="disabled")
        info = tk.StringVar()
        row = ttk.Frame(f)
        row.pack(fill="x", pady=(12, 0))

        def save():
            try:
                path = save_report(engine, text)
            except AppError as e:
                info.set(str(e))
                return
            info.set(f"Saved in {path.parent.name}")
            open_path(path.parent)

        def copy():
            root.clipboard_clear()
            root.clipboard_append(text)
            info.set("Copied")
        ttk.Button(row, text="Save to a file", style="Main.TButton", command=save).pack(side="left")
        ttk.Button(row, text="Copy", command=copy).pack(side="left", padx=8)
        ttk.Label(row, textvariable=info, style="Muted.TLabel").pack(side="left")
        ttk.Button(row, text="Close", command=d.destroy).pack(side="right")
        run_dialog(d)
        if parent.winfo_exists():
            parent.grab_set()

    def about_page(d, f):
        head = ttk.Frame(f)
        head.pack(fill="x")
        ttk.Label(head, image=icons[0]).pack(side="left", padx=(0, int(14 * k)))
        names = ttk.Frame(head)
        names.pack(side="left")
        ttk.Label(names, text=APP, style="Title.TLabel").pack(anchor="w")
        ttk.Label(names, text=f"Version {VERSION} for {'Windows' if WINDOWS else 'Linux'}",
                  style="Muted.TLabel").pack(anchor="w", pady=(2, 0))
        ttk.Label(f, justify="left", wraplength=int(460 * k),
                  text="Finds, installs and updates GTA 6 mods from GitHub. It only copies files and never runs "
                       "anything it downloads, apart from its own updates.").pack(anchor="w", pady=(16, 0))
        ttk.Label(f, style="Muted.TLabel", justify="left", wraplength=int(460 * k),
                  text=f"Made by {HOME_REPO.split('/')[0]}. Not affiliated with Rockstar Games.").pack(
            anchor="w", pady=(8, 0))
        info = tk.StringVar()
        ttk.Label(f, textvariable=info, justify="left", wraplength=int(520 * k)).pack(anchor="w", pady=(14, 0))
        row = ttk.Frame(f)
        row.pack(fill="x", pady=(10, 0))
        go = ttk.Button(row)
        go.pack(side="left")
        news = ttk.Button(row, text="What's new", command=lambda: open_outside(app_update[0]["url"]))
        ttk.Button(row, text="Close", command=d.destroy).pack(side="right")
        ttk.Button(row, text="Open on GitHub", command=lambda: open_outside("https://github.com/" + HOME_REPO)).pack(
            side="right", padx=8)

        def offer(text=None):
            new = app_update[0]
            if new:
                info.set(text or f"{new['label']} is available.")
                go.configure(text="Update and restart" if app_package() else "Get it on GitHub",
                             style="Main.TButton", command=update)
                news.pack(side="left", padx=8)
            else:
                info.set(text or "The app looks for its own updates while it's open.")
                go.configure(text="Check for app updates", command=check)
            go.state(["!disabled"])

        def check():
            go.state(["disabled"])
            info.set("Checking...")

            def work():
                try:
                    return find_app_update(), "You have the latest version."
                except AppError as e:
                    return None, "The app's GitHub page isn't public or was moved." if "private" in str(e) else f"{e}."

            def done(result):
                if result[0]:
                    events.put(("app", result[0]))
                    app_update[0] = result[0]
                if d.winfo_exists():
                    offer(None if result[0] else result[1])
            background(work, done)

        def update():
            new = app_update[0]
            if not app_package():
                open_outside(new["url"])
                return
            if busy["n"]:
                info.set("Wait until the app has finished what it's doing, then try again.")
                return
            go.state(["disabled"])
            info.set(f"Downloading {new['label']}. The app restarts by itself when it's done.")

            def work():
                try:
                    install_app_update(new, progress)
                except AppError as e:
                    LOG.error("Updating the app: %s", e)
                    return str(e)

            def done(problem):
                if not problem:
                    root.after(10, finish)
                elif d.winfo_exists():
                    offer(problem)
                else:
                    messagebox.showerror(APP, problem, parent=root)
            background(work, done)

        def finish():
            try:
                restart_app()
            except OSError:
                messagebox.showinfo(APP, "The update is installed. Open the app again to use it.", parent=root)
            root.destroy()
            pool.shutdown(wait=False, cancel_futures=True)
        offer()

    tree.bind("<<TreeviewSelect>>", lambda e: (show_notes(), refresh_buttons()))
    tree.bind("<Double-1>", lambda e: selected() and (
        open_folder() if is_local(selected()) else open_outside("https://github.com/" + selected())))

    def close():
        if busy["n"] and not messagebox.askokcancel(APP, "Still working. Close anyway?", parent=root):
            return
        root.destroy()
        pool.shutdown(wait=True, cancel_futures=True)
    root.protocol("WM_DELETE_WINDOW", close)
    root.bind("<FocusIn>", look_again)

    start_log(engine)
    for leftover in engine.data.glob("work-*"):
        shutil.rmtree(leftover, ignore_errors=True)
    if not WINDOWS and (target := menu_target()) and not os.path.exists(target):
        try:
            add_to_menu()       # the app was moved or renamed, so point the entry at it again
        except AppError:
            pass
    refresh()
    dark_title(root)
    root.deiconify()
    root.after(80, pump)
    if not engine.settings["game"]:
        root.after(100, first_run)
    else:
        def begin():
            if engine.settings.get("switching"):
                offer_unfinished()
            elif not engine.settings.get("hunt"):
                offer_move()
            if engine.settings["check_on_start"]:
                check_all()
            if engine.settings.get("hunt"):
                hunt_dialog()
        root.after(300, begin)
    if engine.settings["check_on_start"]:
        checked["at"] = time.time()
        root.after(600, check_app)
    root.after(60_000, every_minute)
    root.after(5000, clear_old_updates)
    allow_drops()
    root.mainloop()


if __name__ == "__main__":
    if sys.version_info < (3, 9):
        sys.exit("Python 3.9 or newer is needed.")
    run_gui(Engine())
