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
import math
import os
import platform
import queue
import re
import shlex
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
from types import SimpleNamespace

APP = "GTA 6 Mod Manager"
VERSION = "0.40.1"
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


REPLIES = {}                        # (path, token) -> (etag, reply, when) from this session
REUSE = threading.local()           # .age: this thread may use replies up to so many seconds old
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
    if old and time.time() - old[2] < getattr(REUSE, "age", 0):
        return old[1]       # the same mod on another launcher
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
                REPLIES[path, token] = (r.headers["ETag"], reply, time.time())
            return reply
    except urllib.error.HTTPError as e:
        note_limit(e.headers)
        if e.code == 304 and old:
            REPLIES[path, token] = (*old[:2], time.time())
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
        raise AppError("Choose your launcher's folder in Launcher settings first.")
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


def choosable(f):
    """Can this file be turned off without the rest of its mod?"""
    return Path(f["path"]).suffix.lower() in PLUGIN_EXT | SCRIPT_EXT | {".dll"}


def file_off(f):
    """Did the user turn off just this file? Not any more if something else gave it its normal name back."""
    return bool(f.get("off")) and (off(f["path"]).is_file() or not Path(f["path"]).is_file())


def place(mod, f):
    """Where a mod's own file is now. While it's off, its normal name can hold the file it replaced."""
    parked = off(f["path"])
    return parked if (not mod["enabled"] or f.get("off")) and switchable(f) and parked.is_file() else actual(f["path"])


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
    """One launcher's mods: all state and file work. Knows nothing about the window."""

    def __init__(self, data=DATA, home=None, name=""):
        self.data = Path(data)
        self.home = Path(home or data)      # what all launchers share, such as the GitHub token
        self.name = name                    # what the user calls this launcher
        self.family = lambda: [self]        # every launcher's engine, see Library
        self.data.mkdir(parents=True, exist_ok=True)
        self.file = self.data / "state.json"
        self.lock = threading.RLock()
        self.settings = {"game": "", "plugins": "plugins", "scripts": "scripts", "dlls": "mods", "loader": ".",
                         "extra": [], "launcher": "", "args": "",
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
            data = (self.home / "github-token.dat").read_bytes()
            TOKEN["saved"] = (windows_crypt(data, False) if WINDOWS else data).decode("ascii")
        except (OSError, ValueError):
            pass    # none saved, or copied from another PC where it can't be unlocked

    def save_token(self, token):
        """Store the token for this user on this PC only. An empty one removes it."""
        path = self.home / "github-token.dat"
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
            return off(path).is_file() or path.is_file() and (
                mod["enabled"] and not f.get("off") or not f.get("original")) or any(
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
                    if actual(p) == (p if self.mods[repo]["enabled"] and not f.get("off") else off(p))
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
            path = place(self.mods[repo], f)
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
            path = place(mod, f)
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

    def used_elsewhere(self, path):
        """Does another launcher manage this file? Only possible outside this launcher's own folder."""
        return expand(self.settings["game"]) not in Path(path).parents and any(
            e.owner_of(path) for e in self.family() if e is not self)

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
                                    if (o := self.owner_of(d, but=plan["repo"]))}
                                   | {f"{Path(d).name} (used by another launcher)" for _, d in plan["items"]
                                      if self.used_elsewhere(d)})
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
                was = old_files.get(key)
                left_off = bool(was and file_off(was))
                spot = off(dest) if left_off else dest      # a file the user turned off stays off
                exists = spot.is_file()
                entry = {"path": str(dest), "sha": sha_file(src), "original": was and was.get("original"),
                         **({"off": True} if left_off else {})}
                current = sha_file(spot) if exists else None
                copy = save_copy(spot)
                if was and previous is not None and copy:
                    previous["files"].append(dict(was, saved=str(copy)))
                if exists and dest.suffix.lower() in CONFIG_EXT and current != entry["sha"] \
                        and (not was or current != was["sha"]):
                    kept.append(dest.name)      # user-edited settings always win
                else:
                    if exists and not was:      # replacing a file that isn't ours
                        entry["original"] = str(copy)
                    copy_into(src, spot)
                record["files"].append(entry)
            for key, f in old_files.items():    # files the new version dropped
                path = off(f["path"]) if file_off(f) else Path(f["path"])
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
        if file_off(f):
            path = off(path)        # the file it replaced is back already
        elif f.get("original") and Path(f["original"]).is_file():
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
            dest, parked = Path(moves[f["path"]]), switchable(f) and (not mod["enabled"] or file_off(f))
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

    # using a mod from another launcher
    def _counterpart(self, path, source):
        """Where a file in another launcher's folders belongs in this one's. None if it's outside them."""
        path, here, there = Path(path), folders(self.settings), folders(source.settings)
        root = there["root"]
        if path.parent == there["loader"] and (
                path.stem.lower() in PROXY_DLLS or path.name.lower() in LOADER_CORE | LOADER_FILES):
            return here["loader"] / path.name
        spots = [(there[n], here[n]) for n in ("mods", "plugins", "scripts") if there[n] != root]
        spots += [(base / d, here[d]) for base in (root, root / "bin") for d in sorted(KNOWN_DIRS)]
        if there["loader"] != root:
            spots.append((there["loader"], here["loader"]))
        spots.append((root, here["root"]))
        inside = [x for x in spots if x[0] in path.parents]
        if not inside:
            return None
        old, new = max(inside, key=lambda x: len(x[0].parts))
        return new / path.relative_to(old)

    def bring(self, source, repo):
        """Add a mod from another launcher, in the version and with the settings files it has there."""
        self._not_hunting()
        theirs, title = source.mods[repo], title_of(repo)
        known = next((r for r in self.mods if r.lower() == repo.lower()), None)
        if known and self.mods[known]["installed"]:
            raise AppError(f"{title} is already on {self.name}.")
        root = folders(source.settings)["root"] if theirs["installed"] else None

        def moved(text):
            """A folder the user picked for this mod, in this launcher instead."""
            at = expand(text)
            if at.is_absolute() and root and root in (at, *at.parents):
                return str(self._counterpart(at / "x", source).parent)
            return text
        mod = dict(self._blank(known or repo), latest=theirs["latest"], pattern=theirs["pattern"],
                   prerelease=theirs["prerelease"], layout=theirs["layout"],
                   folder=moved(theirs["folder"]) if theirs["folder"] else "",
                   rules={k: "path:" + moved(v[5:]) if v.startswith("path:") else v
                          for k, v in theirs.get("rules", {}).items()})
        inst, items, notes = theirs["installed"], [], {}
        for f in inst["files"] if inst else []:
            path = Path(f["path"])
            src = off(path) if switchable(f) and (not theirs["enabled"] or file_off(f)) else path
            if not src.is_file():
                if f.get("loose") or path.suffix.lower() in CONFIG_EXT:
                    continue
                raise AppError(f"{path.name} is missing on {source.name}. Reinstall {title} there first.")
            dest = self._counterpart(path, source)
            if not dest or norm(dest) == norm(path):
                raise AppError(f"{path.name} is in a folder that isn't part of {source.name}, so it can't be copied.")
            items.append((src, dest))
            notes[norm(dest)] = {"sha": f["sha"], **({"loose": True} if f.get("loose") else {})}
        had = self.mods.get(known) if known else None
        with self.lock:
            self.mods[known or repo] = mod
            self.save()
        LOG.info("On the list: %s", repo)
        if not items:
            return f"Added {title} to {self.name}."
        try:
            now = {"id": inst["id"], "label": inst["label"], "date": inst["date"]}
            self.apply({"repo": known or repo, "tmp": Path(tempfile.mkdtemp(prefix="work-", dir=self.data)),
                        "latest": dict(theirs["latest"] or {"kind": "copy"}, **now), "source": True, "mode": "install",
                        "asset": {"id": inst.get("asset_id")}, "ask": [], "entries": [], "items": items,
                        "conflicts": sorted({f"{Path(d).name} (from {title_of(o)})" for _, d in items
                                             if (o := self.owner_of(d, but=known or repo))})})
        except BaseException:
            with self.lock:
                self.mods.pop(known or repo, None)
                if had:
                    self.mods[known] = had
                self.save()
            raise
        with self.lock:
            new = mod["installed"]
            for f in new["files"]:      # settings the user edited there still count as edited
                f.update(notes.get(norm(f["path"]), {}))
            new.update({n: inst[n] for n in ("adopted", "installer", "changed") if n in inst})
            if theirs["skip"]:
                mod["skip"] = theirs["skip"]
            self.save()
        return f"Added {title} to {self.name}."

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
                still_off = set()
                for f in prev["files"]:
                    now = current.get(norm(f["path"]))
                    if file_off(now or f):
                        still_off.add(f["path"])
                    if not (now and self._edited(now)):
                        copy_into(f["saved"], off(f["path"]) if f["path"] in still_off else f["path"])
                for f in cur["files"]:
                    path = off(f["path"]) if file_off(f) else Path(f["path"])
                    if norm(f["path"]) not in keep and path.is_file() and not self._edited(f):
                        self._remove_file(f)
            except OSError as e:
                raise AppError(f"Couldn't finish rolling back. Close the game and try again.\n{e}") from None
            mod.update(installed=dict(prev, files=[
                {**{k: v for k, v in f.items() if k not in ("saved", "off")},
                 **({"off": True} if f["path"] in still_off else {})} for f in prev["files"]]),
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
            self._rename(repo, [f for f in files if not file_off(f)], on)
            mod["enabled"] = on
            self.save()
            return f"{title_of(repo)} {'enabled' if on else 'disabled'}."

    def _rename(self, repo, files, on):
        """Give files their normal names back, or put .disabled behind them. All of them or none."""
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

    def choices(self, repo):
        """The files of a mod that can be turned off one by one. None if there's only one."""
        inst = self.mods[repo]["installed"]
        files = sorted((f for f in inst["files"] if choosable(f)), key=lambda f: (
            [int(x) if x.isdigit() else x for x in re.split(r"([0-9]+)", Path(f["path"]).name.lower())],
            f["path"])) if inst else []
        return files if len(files) > 1 else []

    def set_file(self, repo, path, on):
        """Turn one file of a mod on or off. If the whole mod is off, this counts from when it's on again."""
        with self.lock:
            mod = self.mods[repo]
            f = next((f for f in self.choices(repo) if f["path"] == path), None)
            if not f:
                raise AppError("That file isn't part of the mod any more.")
            if mod["enabled"] and file_off(f) == on:
                self._rename(repo, [f], on)
            if on:
                f.pop("off", None)
            else:
                f["off"] = True
            self.save()
            return f"{Path(path).name} in {title_of(repo)} is {'on' if on else 'off'}."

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
            free = [f for f in files if not self.owner_of(f) and not self.used_elsewhere(f)]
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
                if (now := place(mod, f)).is_file():    # the user replaced these, so note them afresh
                    files.append(dict(f, sha=sha_file(now)) if switchable(f) else f)
            mod.update(previous=None, skip=None, fetched=None, installed={
                "id": latest["id"], "label": latest["label"], "date": latest["date"],
                "asset_id": None, "adopted": True, "files": files})
            self.save()
            return f"{title_of(repo)} is kept as it is." if is_local(repo) else \
                f"{repo} marked as installed at {latest['label']}. You'll be told about newer versions."


# ------------------------------------------------------------ launchers ----

def launcher_name(folder):
    """A readable name for a launcher, going by its folder."""
    name = re.sub(r"[-_]+", " ", Path(folder).name).strip()
    return "VODKA" if name.lower() == "vodka" else name[:40] or "My launcher"


CHECK_EVERY = {"half": AUTO_EVERY, "day": 86400, "open": None, "never": None}    # seconds


class Library:
    """The user's launchers, each with its own Engine, and the settings they share.

    The first launcher keeps its files where versions before 0.40.0 had them, so those lists carry over.
    """

    def __init__(self, data=DATA):
        self.data = Path(data)
        self.data.mkdir(parents=True, exist_ok=True)
        self.file = self.data / "launchers.json"
        self.lock = threading.RLock()
        self.prefs = {"on_play": "open", "open_on": "", "last": "", "check_every": "half", "auto_update": False,
                      "accent": "", "checked": 0}
        self.launchers, self.removed, self.engines = [], [], {}     # launchers: [{"id", "name"}]
        if self.file.exists():
            try:
                saved = json.loads(self.file.read_text("utf-8"))
                self.launchers = [{"id": str(x["id"]), "name": str(x["name"])} for x in saved["launchers"]
                                  if re.fullmatch(r"main|l[0-9a-f]+", x["id"])]
                self.removed = [x for x in saved.get("removed", []) if re.fullmatch(r"main|l[0-9a-f]+", x["id"])]
                self.prefs.update({k: v for k, v in saved["settings"].items() if type(v) is type(self.prefs.get(k))
                                   or k == "checked" and isinstance(v, (int, float))})
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                shutil.copy(self.file, self.data / f"launchers-damaged-{int(time.time())}.json")
                self.launchers, self.removed = [], []
        fresh = not self.launchers
        if fresh:
            self.launchers = [{"id": "main", "name": ""}] + [
                {"id": p.parent.name, "name": ""} for p in sorted(self.data.glob("launchers/l*/state.json"))]
        for x in self.launchers:
            self._open(x)
        if fresh:       # a first start, or the first one with this version
            for x in self.launchers:
                st = self.engines[x["id"]].settings
                self.rename(x["id"], launcher_name(st["game"]) if st["game"] else "My launcher")
            if not self.engines["main"].settings["check_on_start"]:
                self.prefs["check_every"] = "never"
            self.save()
        if self.prefs["check_every"] not in CHECK_EVERY:
            self.prefs["check_every"] = "half"
        if self.prefs["on_play"] not in ("open", "minimize", "close"):
            self.prefs["on_play"] = "open"
        if not re.fullmatch(r"#[0-9a-f]{6}", self.prefs["accent"]):
            self.prefs["accent"] = ""

    def folder(self, key):
        return self.data if key == "main" else self.data / "launchers" / key

    def _open(self, launcher):
        engine = Engine(self.folder(launcher["id"]), self.data, launcher["name"])
        engine.family = lambda: list(self.engines.values())
        self.engines[launcher["id"]] = engine
        return engine

    def save(self):
        with self.lock:
            tmp = self.file.with_suffix(".tmp")
            tmp.write_text(json.dumps({"settings": self.prefs, "launchers": self.launchers,
                                       "removed": self.removed}, indent=1), "utf-8")
            os.replace(tmp, self.file)

    def set(self, **prefs):
        self.prefs.update(prefs)
        self.save()

    def first(self):
        """The launcher to show when the app opens."""
        return next((k for k in (self.prefs["open_on"], self.prefs["last"]) if k in self.engines),
                    self.launchers[0]["id"])

    def rename(self, key, name):
        name = " ".join(name.split())[:40]
        if not name:
            raise AppError("Give the launcher a name.")
        if any(x["name"].lower() == name.lower() and x["id"] != key for x in self.launchers):
            raise AppError(f"You already have a launcher named {name}.")
        next(x for x in self.launchers if x["id"] == key)["name"] = self.engines[key].name = name
        self.save()

    def free_name(self, name, key=None):
        taken = {x["name"].lower() for x in self.launchers if x["id"] != key}
        return next(n for i in range(1, 1000) if (n := name if i == 1 else f"{name} {i}").lower() not in taken)

    def owner(self, folder, but=None):
        """The name of the launcher that already uses this folder, or None."""
        return next((x["name"] for x in self.launchers if x["id"] != but and self.engines[x["id"]].settings["game"]
                     and norm(expand(self.engines[x["id"]].settings["game"])) == norm(folder)), None)

    def add(self, folder):
        """Add the launcher in this folder. One that was removed earlier gets its mods back.
        Returns (id, whether it was here before)."""
        if other := self.owner(folder):
            raise AppError(f"{other} already uses that folder.")
        old = next((x for x in self.removed if norm(x["game"]) == norm(folder)), None)
        key = old["id"] if old else next(k for i in range(10_000) if not self.folder(
            k := f"l{int(time.time()) + i:x}").exists())
        launcher = {"id": key, "name": self.free_name(old["name"] if old else launcher_name(folder))}
        engine = self._open(launcher)
        if not old:
            engine.settings.update(detect_style(folder), game=str(folder), style_checked=True)
            engine.save()
        else:
            self.removed.remove(old)
        self.launchers.append(launcher)
        self.save()
        return key, bool(old)

    def remove(self, key):
        """Take a launcher off the list. Its files and mods stay, and so does our list of them."""
        if len(self.launchers) < 2:
            raise AppError("This is your only launcher. Add another one first.")
        if self.engines[key].settings.get("hunt"):
            raise AppError("You're looking for a broken mod here. Finish or stop that first.")
        launcher = next(x for x in self.launchers if x["id"] == key)
        self.launchers.remove(launcher)
        self.removed.append(dict(launcher, game=str(expand(self.engines[key].settings["game"]))))
        del self.engines[key]
        if self.prefs["open_on"] == key:
            self.prefs["open_on"] = ""
        self.save()

    # pictures
    def icon_file(self, key):
        return self.data / "icons" / f"{key}.png"

    def set_icon(self, key, path):
        """Use a picture, or a program's own icon, for a launcher. None goes back to its letter."""
        file = self.icon_file(key)
        if path is None:
            file.unlink(missing_ok=True)
            return
        try:
            w, h, data = read_icon(path)
            n = min(128, max(w, h))
            data = resample(w, h, data, n)
            file.parent.mkdir(exist_ok=True)
            file.write_bytes(raw_png(n, n, data))
        except (OSError, ValueError, IndexError, struct.error, zlib.error):
            raise AppError("That file has no picture the app can use. Choose a .png, .ico or .exe file.") from None

    def guess_icon(self, key):
        """Take the icon from the launcher's program, if that can be found."""
        engine = self.engines[key]
        try:
            target = engine.settings["launcher"] or find_launcher(engine) or ""
            if target and not is_address(target) and not self.icon_file(key).exists():
                self.set_icon(key, expand(target))
        except (AppError, OSError):
            pass    # it keeps its letter


# ------------------------------------------------------- reading icons ----

def read_png(data):
    """(width, height, RGBA bytes) of an ordinary PNG. Raises ValueError for the unusual kinds."""
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("not a PNG")
    at, body, palette, clear = 8, b"", b"", b""
    w = h = 0
    while at + 8 <= len(data):
        n, kind = struct.unpack(">I4s", data[at:at + 8])
        part = data[at + 8:at + 8 + n]
        at += 12 + n
        if kind == b"IHDR":
            w, h, depth, color, _, _, laced = struct.unpack(">IIBBBBB", part)
            if depth != 8 or laced or color not in (0, 2, 3, 4, 6) or not 0 < w <= 2048 or not 0 < h <= 2048:
                raise ValueError("unusual PNG")
        elif kind == b"PLTE":
            palette = part
        elif kind == b"tRNS":
            clear = part
        elif kind == b"IDAT":
            body += part
        elif kind == b"IEND":
            break
    step = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}[color]
    line = w * step
    raw = zlib.decompressobj().decompress(body, (line + 1) * h)
    if len(raw) < (line + 1) * h:
        raise ValueError("cut short")
    rows, last = bytearray(), bytearray(line)
    for y in range(h):
        how, row = raw[y * (line + 1)], bytearray(raw[y * (line + 1) + 1:(y + 1) * (line + 1)])
        for i in range(line) if how else ():
            a, b = row[i - step] if i >= step else 0, last[i]
            if how == 4:
                c = last[i - step] if i >= step else 0
                pa, pb, pc = abs(b - c), abs(a - c), abs(a + b - 2 * c)
                a = a if pa <= pb and pa <= pc else b if pb <= pc else c
            row[i] = (row[i] + (a if how in (1, 4) else b if how == 2 else (a + b) // 2)) & 255
        rows += row
        last = row
    if color == 6:
        return w, h, bytes(rows)
    out = bytearray(b"\xff" * (w * h * 4))
    if color == 3:
        clear = clear + b"\xff" * 256
        table = palette + bytes(768)
        for n in range(3):
            out[n::4] = bytes(table[p * 3 + n] for p in rows)
        out[3::4] = bytes(clear[p] for p in rows)
    else:
        for n in range(3):
            out[n::4] = rows[n::3] if color == 2 else rows[::step]
        if color == 4:
            out[3::4] = rows[1::2]
    return w, h, bytes(out)


def read_dib(data):
    """The same for the older kind of picture inside icons."""
    head, w, h, _, depth, packed = struct.unpack("<IiiHHI", data[:20])
    h //= 2         # the colours, then a mask of see-through pixels
    if packed or depth not in (8, 24, 32) or not 0 < w <= 512 or not 0 < h <= 512:
        raise ValueError("unusual icon")
    count = (struct.unpack("<I", data[32:36])[0] or 256) if depth == 8 else 0
    colors, start = data[head:head + count * 4], head + count * 4
    line, thin = (w * depth + 31) // 32 * 4, (w + 31) // 32 * 4
    mask, out = start + line * h, bytearray()
    has_alpha = depth == 32 and any(data[start + 3:mask:4])
    for y in range(h - 1, -1, -1):
        for x in range(w):
            p = start + y * line + x * depth // 8
            b, g, r = colors[data[p] * 4:data[p] * 4 + 3] if depth == 8 else data[p:p + 3]
            a = data[p + 3] if has_alpha else 0 if data[mask + y * thin + x // 8] >> (7 - x % 8) & 1 else 255
            out += bytes((r, g, b, a))
    return w, h, bytes(out)


def exe_icons(path):
    """The pictures of a Windows program's own icon, as [(width, bytes)]."""
    with open(path, "rb") as f:
        def read(at, n):
            f.seek(at)
            got = f.read(n)
            if len(got) < n:
                raise ValueError("cut short")
            return got
        if read(0, 2) != b"MZ":
            raise ValueError("not a program")
        pe = struct.unpack("<I", read(60, 4))[0]
        if read(pe, 4) != b"PE\0\0":
            raise ValueError("not a program")
        sections, extra = struct.unpack("<H", read(pe + 6, 2))[0], struct.unpack("<H", read(pe + 20, 2))[0]
        wide = struct.unpack("<H", read(pe + 24, 2))[0] == 0x20b
        rva = struct.unpack("<I", read(pe + 24 + (112 if wide else 96) + 16, 4))[0]
        table = [struct.unpack("<IIII", read(pe + 24 + extra + 40 * i + 8, 16)) for i in range(sections)]

        def place(address):
            for size, start, stored, at in table:
                if start <= address < start + max(size, stored):
                    return at + address - start
            raise ValueError("no such address")
        if not rva:
            raise ValueError("no resources")
        base = place(rva)

        def entries(at):
            named, numbered = struct.unpack("<HH", read(base + at + 12, 4))
            return [struct.unpack("<II", read(base + at + 16 + 8 * i, 8)) for i in range(min(named + numbered, 4096))]

        def content(at):
            """What the first language of a resource holds."""
            for _ in range(3):
                if not at & 0x80000000:
                    break
                at = entries(at & 0x7fffffff)[0][1]
            address, n = struct.unpack("<II", read(base + at, 8))
            return read(place(address), min(n, 4 << 20))
        kinds = dict(entries(0))
        images = dict(entries(kinds[3] & 0x7fffffff)) if 3 in kinds else {}
        if 14 not in kinds:
            raise ValueError("no icon")
        group = content(entries(kinds[14] & 0x7fffffff)[0][1])
        out = []
        for i in range(struct.unpack("<H", group[4:6])[0]):
            entry = group[6 + 14 * i:20 + 14 * i]
            number = struct.unpack("<H", entry[12:14])[0]
            if number in images:
                out.append((entry[0] or 256, content(images[number])))
        return out


def read_icon(path):
    """(width, height, RGBA bytes) from a .png, .ico or .exe file. Nothing in it is run."""
    path = Path(path)
    with open(path, "rb") as f:
        head = f.read(8)
    if head[:2] == b"MZ":
        found = exe_icons(path)
    else:
        if path.stat().st_size > 16 << 20:
            raise ValueError("too big")
        data = path.read_bytes()
        if head[:4] != b"\0\0\1\0":
            return read_png(data)
        found = []
        for i in range(struct.unpack("<H", data[4:6])[0]):
            entry = data[6 + 16 * i:22 + 16 * i]
            n, at = struct.unpack("<II", entry[8:16])
            found.append((entry[0] or 256, data[at:at + n]))
    # The smallest one that's sharp enough first, then the bigger ones, then the rest.
    for _, data in sorted(found, key=lambda x: (x[0] < 64, x[0] if x[0] >= 64 else -x[0])):
        try:
            return read_png(data) if data[:4] == b"\x89PNG" else read_dib(data)
        except (ValueError, IndexError, struct.error, zlib.error):
            continue
    raise ValueError("no usable picture")


def resample(w, h, data, n):
    """Fit a picture in an n by n square, keeping its shape."""
    scale = max(w, h) / n

    def shares(size):
        """For each new pixel, which old ones it's made of and how much of each."""
        out, shift = [], (n - size / scale) / 2
        reach = max(scale, 1) / 2
        for i in range(n):
            mid = (i + .5 - shift) * scale
            a, b = mid - reach, mid + reach
            out.append([(j, part) for j in range(max(0, int(a)), min(size, int(b) + 1))
                        if (part := min(b, j + 1) - max(a, j)) > 0] if mid > 0 and mid < size else [])
        return out
    across, down, rows = shares(w), shares(h), []
    total = 2 * max(scale, 1) / 2
    for y in range(h):
        line = data[y * w * 4:(y + 1) * w * 4]
        row = []
        for part in across:
            r = g = b = a = 0
            for j, much in part:
                alpha = line[j * 4 + 3] * much
                r, g, b, a = r + line[j * 4] * alpha, g + line[j * 4 + 1] * alpha, b + line[j * 4 + 2] * alpha, a + alpha
            row.append((r, g, b, a))
        rows.append(row)
    out = bytearray()
    for part in down:
        for x in range(n):
            r = g = b = a = 0
            for j, much in part:
                p = rows[j][x]
                r, g, b, a = r + p[0] * much, g + p[1] * much, b + p[2] * much, a + p[3] * much
            out += bytes((min(255, round(r / a)), min(255, round(g / a)), min(255, round(b / a)),
                          min(255, round(a / total ** 2)))) if a else b"\0\0\0\0"
    return bytes(out)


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


def raw_png(w, h, data, alpha=True):
    """A PNG from ready-made RGBA or RGB bytes."""
    line = w * (4 if alpha else 3)
    rows = b"".join(b"\0" + data[y * line:(y + 1) * line] for y in range(h))

    def chunk(kind, body):
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 6 if alpha else 2, 0, 0, 0)) \
        + chunk(b"IDAT", zlib.compress(rows, 1)) + chunk(b"IEND", b"")


def round_corners(n, data, r):
    """An n by n RGBA picture with its corners cut round."""
    out = bytearray(data)
    for y in range(n):
        for x in range(n):
            d = box_edge(x + .5, y + .5, n, n, r)
            if d > -.5:
                out[(y * n + x) * 4 + 3] = round(out[(y * n + x) * 4 + 3] * max(0, min(1, .5 - d)))
    return bytes(out)


def sunset(w, h, u):
    """The picture behind a launcher's name: a city in front of a setting sun. u is the size of one unit."""
    dark, city = rgb("#1a1036"), rgb("#241238")
    ground = round(h * .78)
    sky = [(0, rgb("#3b1c6e")), (.55, rgb("#b23a7e")), (.8, rgb("#ff8a5c")), (1.01, rgb("#ff8a5c"))]
    sun, band = rgb("#ffc36b"), rgb("#b23a7e")
    cx, cy, r = w - 224 * u, ground - 71 * u, 74 * u
    houses = []
    for i, tall in enumerate((34, 58, 44, 80, 52, 96, 64, 40, 72, 50, 88, 60, 46, 70, 38, 56)):
        left = w - (544 - 40 * i) * u
        houses.append((round(left), round(left + (30 + i % 3 * 5) * u), round(ground - tall * u)))
    # The left side fades to a plain colour, so the text on it is easy to read.
    solid, end = int(w * .15), int(max(w * .3, min(w * .72, cx - r - 4 * u)))
    out = []
    for y in range(h):
        if y >= ground:
            row = bytearray(bytes(city) * w)
        else:
            at = y / h
            a, b = next((p, q) for p, q in zip(sky, sky[1:]) if at < q[0])
            base = mix(a[1], b[1], (at - a[0]) / (b[0] - a[0]))
            row = bytearray(bytes(base) * w)
            half = r * r - (y + .5 - cy) ** 2
            if half > 0:
                half = half ** .5
                stripe = next((True for n in range(5) if 0 <= y - (cy + (15 * n - 14) * u) < (2 + 1.4 * n) * u), False)
                color, x0, x1 = band if stripe else sun, cx - half, cx + half
                a0, a1 = max(0, int(x0) + 1), min(w, int(x1))
                if a1 > a0 > 0:
                    row[a0 * 3:a1 * 3] = bytes(color) * (a1 - a0)
                    row[(a0 - 1) * 3:a0 * 3] = bytes(mix(base, color, a0 - x0))
                    if a1 < w:
                        row[a1 * 3:(a1 + 1) * 3] = bytes(mix(base, color, x1 - a1))
            for x0, x1, top in houses:
                x0, x1 = max(0, x0), min(w, x1)
                if y >= top and x1 > x0:
                    row[x0 * 3:x1 * 3] = bytes(city) * (x1 - x0)
        row[:solid * 3] = bytes(dark) * solid
        for x in range(solid, end, 4):
            color = mix(dark, tuple(row[x * 3:x * 3 + 3]), (x - solid) / (end - solid))
            n = min(4, end - x)
            row[x * 3:(x + n) * 3] = bytes(color) * n
        out.append(bytes(row))
    return raw_png(w, h, b"".join(out), False)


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
    path = engine.home / "log.txt"
    try:
        if path.exists() and path.stat().st_size > 300_000:
            os.replace(path, engine.home / "log-old.txt")
        out = logging.FileHandler(path, encoding="utf-8", errors="replace")
        out.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%Y-%m-%d %H:%M:%S"))
    except OSError:
        out = logging.NullHandler()
    LOG.addHandler(out)
    LOG.info("Started %s %s (%s) on %s", APP, VERSION, package_name(), system_name())
    for repo in sorted({r for e in engine.family() for r in e.mods}):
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
        folders = [(engine.home, "<app data>"), (PROGRAM.parent, "<app folder>"), (Path.home(), "~")]
        many = len(engine.family()) > 1
        for n, e in enumerate(engine.family(), 1):
            which = f" {n}" if many else ""
            if e.settings["game"]:
                folders.append((expand(e.settings["game"]), f"<launcher folder{which}>"))
            folders += [(Path(x), f"<mod folder{which}.{i}>" if many else f"<mod folder {i}>")
                        for i, x in enumerate(e.settings.get("extra", []), 1)]
            if e.settings["args"] and len(e.settings["args"]) > 3:
                self._add(e.settings["args"], "<launch arguments>")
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
        log = (engine.home / "log.txt").read_text("utf-8", "replace")
    except OSError:
        log = ""
    repos = {r for e in engine.family() for r in e.mods} | set(re.findall(r"^\S+ \S+ INFO On the list: (.+/.+)$", log, re.M))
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
              f"Launchers: {len(engine.family())}, this is about number {engine.family().index(engine) + 1}",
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
        page = engine.home / "open-github.html"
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
        folder = engine.home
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


def is_address(target):
    """steam://rungameid/123 and the like, rather than a program."""
    return bool(re.match(r"[a-z][a-z0-9+.-]+://", target, re.I))


def start_launcher(target, args=""):
    """Open the launcher the user chose: a program, or an address such as steam://rungameid/123."""
    if is_address(target):
        open_outside(target)
        return
    path = expand(target)
    if not path.is_file():
        raise AppError(f"The launcher isn't there any more:\n{path}\n\nChoose it again in Launcher settings.")
    if WINDOWS:
        import ctypes
        kept = {n: os.environ.pop(n) for n in ("TCL_LIBRARY", "TK_LIBRARY") if n in os.environ}
        if FROZEN:      # otherwise the launcher looks for its files in this app's folder first
            ctypes.windll.kernel32.SetDllDirectoryW(None)
        try:
            if sys.version_info >= (3, 10):
                os.startfile(path, arguments=args, cwd=str(path.parent))
            elif args:
                subprocess.Popen(f'"{path}" {args}', cwd=path.parent)
            else:
                os.startfile(path)
        except OSError as e:
            if getattr(e, "winerror", None) != 1223:    # the user said no to Windows' own question
                raise AppError(f"Windows couldn't open the launcher: {e.strerror or e}") from None
        finally:
            os.environ.update(kept)
            if FROZEN:
                ctypes.windll.kernel32.SetDllDirectoryW(ctypes.c_wchar_p(sys._MEIPASS))
        return
    try:
        command = [str(path), *shlex.split(args)]
    except ValueError:
        raise AppError("The launch arguments have a quote that isn't closed. Fix them in Launcher settings.") from None
    if path.suffix.lower() == ".exe":
        if not (wine := shutil.which("wine")):
            raise AppError("Wine isn't installed, so the app can't open a Windows launcher. If you start it with "
                           "Steam, put its address in Launcher settings, such as steam://rungameid/123.")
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


def run_gui(library):
    import tkinter as tk
    from tkinter import colorchooser, filedialog, font as tkfont, messagebox, ttk

    BG, PANEL, FIELD, LINE, SEL = "#120f22", "#1d1833", "#1a1530", "#453a68", "#2d2650"
    RAIL, TEXT, MUTED, DIM = "#0c0a18", "#f4f0fb", "#b9b0d1", "#8074a0"
    ACCENTS = ("#ff7a4d", "#ff6aa6", "#a383ff", "#5b9dff", "#3fbf8f", "#e8a13c")
    COLORS = {"update": "#ffb454", "unsure": "#ffb454", "ok": "#5fd39a", "error": "#ff7676", "gone": "#ff7676", "new": "#c4adff",
              "off": DIM, "unknown": DIM, "skipped": DIM, "got": "#6db3ff"}

    engine = library.engines[library.first()]       # the launcher on screen
    tone, painters = {}, []         # the accent colour's shades, and what to redraw when it changes

    def set_tone(color):
        def shade(back, front, share):
            return "#%02x%02x%02x" % mix(back, front, share)
        c, white, black = rgb(color), (255, 255, 255), (0, 0, 0)
        light = .299 * c[0] + .587 * c[1] + .114 * c[2]
        tone.update(main=color, hover=shade(c, white, .24), press=shade(c, black, .12),
                    ink=shade(c, black, .84) if light > 105 else "#ffffff", ring=shade(c, white, .7),
                    text=shade(c, white, max(.35, min(.8, (190 - light) / (256 - light)))))
    set_tone(library.prefs["accent"] or ACCENTS[0])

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
    root.minsize(int(980 * k), int(600 * k))
    root.configure(bg=BG)
    have = set(tkfont.families())
    family = next((x for x in ("Segoe UI", "Inter", "Noto Sans", "Cantarell", "Ubuntu", "DejaVu Sans")
                   if x in have), "TkDefaultFont")
    code_family = next((x for x in ("Cascadia Mono", "Consolas", "Noto Sans Mono", "DejaVu Sans Mono")
                        if x in have), "Courier")
    font, bold = (family, 10), (family, 10, "bold")
    pictures = {}       # Tk drops images that nothing holds on to

    def picture(name, data):
        if name in pictures:
            pictures[name].configure(data=data)     # shows everywhere it's used already
        else:
            pictures[name] = tk.PhotoImage(data=data)
        return pictures[name]
    icons = [picture(f"icon{n}", icon_png(n)) for n in (64, 32, 16)]
    picture("logo", icon_png(int(40 * k)))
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

    def skin(name, colors, back=BG, wide=160, tall=0):
        """A rounded, stretchable widget background with one picture per state.
        colors() gives {state: (fill, edge)}, with "" for the normal look.

        Tk fills a widget by repeating the picture's middle, so bigger pictures mean fewer steps.
        """
        def paint():
            for state, look in colors().items():
                picture(f"{name}.{state}", rounded(size, size, rad, *look, back=back, wide=int(wide * k), tall=int(tall * k)))
        paint()
        painters.append(paint)
        s.element_create(name, "image", pictures[name + "."],
                         *[(state, pictures[f"{name}.{state}"]) for state in colors() if state],
                         border=rad, padding=0, sticky="nsew", width=size, height=size)
    for prefix, back in (("", BG), ("Card.", PANEL)):
        skin(prefix + "Soft.bg", lambda: {"": (FIELD, LINE), "disabled": ("#17132a", "#2a2445"), "pressed": (SEL, LINE),
                                          "active": ("#352d5c", "#8f80c8"), "focus": (FIELD, "#8f7fc4")}, back)
        skin(prefix + "Main.bg", lambda: {"": (tone["main"],), "disabled": ("#2a2445",), "pressed": (tone["press"],),
                                          "active": (tone["hover"],), "focus": (tone["main"], tone["ring"])}, back)
    skin("Chip.bg", lambda: {"": (BG,), "pressed": (SEL,), "active": ("#2a2349",), "focus": (BG, LINE)})
    skin("ChipOn.bg", lambda: {"": (SEL,), "active": ("#3d3468",), "focus": (SEL, "#8f7fc4")})
    skin("Field.bg", lambda: {"": (FIELD, LINE), "disabled": ("#17132a", "#2a2445"), "focus": (FIELD, "#8f7fc4")}, wide=500)
    skin("CardField.bg", lambda: {"": (FIELD, LINE), "disabled": ("#1b1730", "#2a2445"), "focus": (FIELD, "#8f7fc4")}, PANEL, 500)
    skin("Card.bg", lambda: {"": (PANEL,)}, wide=640, tall=640)

    def button_style(name, bg, picture_name, **options):
        s.layout(name, [(picture_name, {"sticky": "nsew", "children": [
            ("Button.padding", {"sticky": "nsew", "children": [("Button.label", {"sticky": "nsew"})]})]})])
        s.configure(name, background=bg, padding=(int(14 * k), int(7 * k)), width=-8, anchor="center", **options)
        s.map(name, background=[], foreground=[("disabled", DIM)])
    for prefix, bg in (("", BG), ("Card.", PANEL)):
        button_style(prefix + "TButton", bg, prefix + "Soft.bg")
        button_style(prefix + "Main.TButton", bg, prefix + "Main.bg", font=bold)
    button_style("Chip.TButton", BG, "Chip.bg", foreground=MUTED)
    button_style("ChipOn.TButton", BG, "ChipOn.bg")
    for name in ("Chip.TButton", "ChipOn.TButton", "Icon.TButton"):
        s.configure(name, width=0, padding=(int(12 * k), int(7 * k)))
    s.layout("Icon.TButton", s.layout("TButton"))
    s.configure("Icon.TButton", padding=(int(9 * k), int(7 * k)))

    def paint_text():
        for prefix in ("", "Card."):
            s.configure(prefix + "Main.TButton", foreground=tone["ink"])
        s.configure("TProgressbar", background=tone["main"], lightcolor=tone["main"], darkcolor=tone["main"])
    painters.append(paint_text)
    s.layout("Card.TFrame", [("Card.bg", {"sticky": "nsew"})])
    s.configure("Card.TFrame", background=BG)
    s.configure("Inner.TFrame", background=PANEL)
    s.configure("Muted.TLabel", foreground=MUTED)
    s.configure("Title.TLabel", font=(family, 14, "bold"))
    s.configure("Big.TLabel", font=(family, 17, "bold"))
    s.configure("Card.TLabel", background=PANEL)
    s.configure("CardBold.TLabel", background=PANEL, font=bold)
    s.configure("Meta.TLabel", foreground=MUTED, background=PANEL)

    s.layout("TEntry", [("Field.bg", {"sticky": "nsew", "children": [
        ("Entry.padding", {"sticky": "nsew", "children": [("Entry.textarea", {"sticky": "nsew"})]})]})])
    s.layout("Card.TEntry", [("CardField.bg", {"sticky": "nsew", "children": [
        ("Entry.padding", {"sticky": "nsew", "children": [("Entry.textarea", {"sticky": "nsew"})]})]})])
    for name in ("TEntry", "Card.TEntry"):
        s.configure(name, padding=(int(10 * k), int(5 * k)))
        s.map(name, foreground=[("disabled", DIM)])
    s.layout("TCombobox", [("Field.bg", {"sticky": "nsew", "children": [
        ("Combobox.downarrow", {"side": "right", "sticky": "ns"}),
        ("Combobox.padding", {"expand": 1, "sticky": "nsew", "children": [
            ("Combobox.textarea", {"sticky": "nsew"})]})]})])
    s.layout("Card.TCombobox", [("CardField.bg", {"sticky": "nsew", "children": [
        ("Combobox.downarrow", {"side": "right", "sticky": "ns"}),
        ("Combobox.padding", {"expand": 1, "sticky": "nsew", "children": [
            ("Combobox.textarea", {"sticky": "nsew"})]})]})])
    n = int(28 * k)
    s.element_create("Combobox.downarrow", "image", picture("down", png(n, int(16 * k), lambda x, y: (
        *rgb(MUTED), round(255 * max(0, min(1, k - .2 - stroke(x, y, [
            (n / 2 - 4 * k, 6 * k), (n / 2, 10 * k), (n / 2 + 4 * k, 6 * k)]))))))), sticky="")
    for name in ("TCombobox", "Card.TCombobox"):
        s.configure(name, padding=(int(10 * k), int(5 * k)), foreground=TEXT)
        s.map(name, fieldbackground=[], foreground=[])
    for opt, val in (("background", FIELD), ("foreground", TEXT), ("selectBackground", "#4a3a78"),
                     ("selectForeground", TEXT), ("borderWidth", 0), ("font", "TkDefaultFont")):
        root.option_add(f"*TCombobox*Listbox.{opt}", val)

    n, gap = int(18 * k), int(8 * k)
    tick = [(n * .27, n * .52), (n * .44, n * .69), (n * .74, n * .34)]
    spot = [(n / 2, n / 2), (n / 2 + .01, n / 2)]
    for kind, r, mark, wide in (("Check", 5 * k, tick, 2 * k), ("Radio", n / 2, spot, n * .42)):
        def paint(kind=kind, r=r, mark=mark, wide=wide, n=n):
            picture(kind, rounded(n, n, r, FIELD, "#6a5f92", gap))
            picture(kind + "1", rounded(n, n, r, tone["main"], None, gap, mark, tone["ink"], wide))
            picture(kind + "2", rounded(n, n, r, FIELD, tone["main"], gap))
            picture(kind + "Dim", rounded(n, n, r, "#3a3259", None, gap, mark, DIM, wide))
        paint()
        painters.append(paint)
        s.element_create(kind + ".mark", "image", pictures[kind],
                         ("selected", pictures[kind + "1"]), ("active", pictures[kind + "2"]), sticky="")
        base = "T" + kind + "button"
        s.layout(base, [(kind + "button.padding", {"sticky": "nsew", "children": [
            (kind + ".mark", {"side": "left", "sticky": ""}),
            (kind + "button.label", {"side": "left", "sticky": "nsew"})]})])
        s.configure(base, padding=(0, int(3 * k)))
        s.map(base, background=[("active", BG)], foreground=[("disabled", DIM)])

    def paint_switch():
        w, h, r = int(34 * k), int(20 * k), 7 * k
        for name, fill, knob, x in (("on", tone["main"], "#ffffff", w - h / 2), ("off", "#453d66", "#ffffff", h / 2),
                                    ("dim", "#2a2445", "#5b5080", h / 2)):
            back, dot = rgb(fill), rgb(knob)
            picture("switch-" + name, png(w, h, lambda px, py: (
                *mix(back, dot, r + .5 - ((px - x) ** 2 + (py - h / 2) ** 2) ** .5),
                round(255 * max(0, min(1, .5 - box_edge(px, py, w, h, h / 2)))))))
    paint_switch()
    painters.append(paint_switch)
    s.element_create("Switch.mark", "image", pictures["switch-off"], ("selected", pictures["switch-on"]), sticky="")
    s.layout("Switch.TCheckbutton", [("Switch.mark", {"sticky": ""})])
    s.configure("Switch.TCheckbutton", background=PANEL)
    s.map("Switch.TCheckbutton", background=[])

    s.layout("Treeview", [("Treeview.treearea", {"sticky": "nsew"})])
    s.configure("Treeview", background=PANEL, fieldbackground=PANEL, foreground=TEXT,
                rowheight=int(32 * k), borderwidth=0)
    s.configure("Treeview.Heading", background=PANEL, foreground=MUTED, relief="flat", borderwidth=0,
                padding=(int(8 * k), int(7 * k)), font=(family, 9))
    s.map("Treeview.Heading", background=[("active", PANEL)])
    s.map("Treeview", background=[("selected", SEL)], foreground=[])

    thin = int(10 * k)
    clear = picture("clear", png(thin, thin, lambda x, y: (0, 0, 0, 0)))
    s.element_create("Thin.thumb", "image", picture("thumb", rounded(thin, thin * 3, thin / 2, "#51477a", back=PANEL, tall=int(400 * k))),
                     ("disabled", clear), ("active", picture("thumb1", rounded(thin, thin * 3, thin / 2, "#7466a6", back=PANEL, tall=int(400 * k)))),
                     border=(0, thin // 2, 0, thin // 2), padding=0, sticky="nsew",
                     width=thin, height=thin * 3)
    s.layout("Vertical.TScrollbar", [("Vertical.Scrollbar.trough", {"sticky": "ns", "children": [
        ("Thin.thumb", {"expand": 1, "sticky": "nsew"})]})])
    s.configure("Vertical.TScrollbar", troughcolor=PANEL, background=PANEL, bordercolor=PANEL,
                lightcolor=PANEL, darkcolor=PANEL, borderwidth=0, relief="flat")
    s.map("Vertical.TScrollbar", background=[], troughcolor=[])
    s.configure("TProgressbar", troughcolor=PANEL, bordercolor=BG, borderwidth=0, thickness=int(6 * k))
    paint_text()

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
                    if not busy["n"] and (ev[1] or status.get().startswith("Checked at")):
                        say(check_summary(ev[2]))
                    update_quietly()
                elif ev[0] == "app":
                    app_update[0] = ev[1]
                    draw_banner()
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

    # drawing on a canvas
    def px(v):
        return int(v * k)
    GLYPHS = {"plus": [[(8, 3), (8, 13)], [(3, 8), (13, 8)]], "down": [[(4, 6), (8, 10), (12, 6)]],
              "dots": [[(3, 8), (3.01, 8)], [(8, 8), (8.01, 8)], [(13, 8), (13.01, 8)]],
              "play": [[(5, 3), (13, 8), (5, 13), (5, 3)]]}

    def ring(x, y, r, a=0, b=360):
        return [(x + r * math.cos(math.radians(t)), y + r * math.sin(math.radians(t)))
                for t in range(a, b + 1, max(1, (b - a) // 24))]
    GLYPHS["find"] = [ring(7, 7, 4.6), [(10.4, 10.4), (14, 14)]]
    GLYPHS["again"] = [ring(8, 8, 5.4, 0, 310), [(12.2, 1.4), (12.2, 4.2), (9.2, 4.2)]]
    GLYPHS["sliders"] = [[(1, 5), (7.6, 5)], [(12.4, 5), (15, 5)], [(1, 11), (3.6, 11)], [(8.4, 11), (15, 11)],
                         ring(10, 5, 2.2), ring(6, 11, 2.2)]

    def glyph(name, color=TEXT, n=15, pad=0):
        """A small line drawing. pad adds space on the right, for before a button's text."""
        key = f"glyph-{name}-{color}-{n}-{pad}"
        if key not in pictures:
            a, c, u = px(n), rgb(color), px(n) / 16
            wide = max(1.7 * u, 1.25) * (1.5 if name == "dots" else 1)
            picture(key, png(a, a, lambda x, y: (*c, round(255 * max(0, min(1, wide / 2 + .5 - u * min(
                stroke(x / u, y / u, line) for line in GLYPHS[name])))))) if not pad else png(
                    a + px(pad), a, lambda x, y: (*c, 0 if x > a else round(255 * max(0, min(1, wide / 2 + .5 - u * min(
                        stroke(x / u, y / u, line) for line in GLYPHS[name])))))))
        return pictures[key]

    def pill(w, h, r, fill, edge=None):
        """A rounded box with see-through corners."""
        key = f"pill-{w}-{h}-{r}-{fill}-{edge}"
        if key not in pictures:
            small = 2 * int(r) + 4
            picture(key, rounded(min(w, small), min(h, small), r, fill, edge, wide=w, tall=h))
        return pictures[key]

    def blank(w, h):
        """Nothing, for a picture that only shows while the mouse is on it."""
        key = f"blank-{w}-{h}"
        if key not in pictures:
            pictures[key] = tk.PhotoImage(master=root, width=max(1, int(w)), height=max(1, int(h)))
        return pictures[key]
    measures = {f: tkfont.Font(root=root, font=f) for f in (font, bold)}

    def fit(text, face, width):
        """Shorten text to a width."""
        measure = measures.get(face) or measures.setdefault(face, tkfont.Font(root=root, font=face))
        if measure.measure(text) <= width:
            return text
        low, high = 0, len(text)
        while low < high:
            mid = (low + high + 1) // 2
            low, high = (mid, high) if measure.measure(text[:mid].rstrip() + "\u2026") <= width else (low, mid - 1)
        return text[:low].rstrip() + "\u2026" if low else ""

    def under_mouse():
        try:
            return root.winfo_containing(*root.winfo_pointerxy())
        except (KeyError, tk.TclError):     # a menu or a combobox list
            return None

    class Board:
        """A canvas with things to click on."""

        def __init__(self, parent, **options):
            self.c = tk.Canvas(parent, highlightthickness=0, bd=0, **options)
            self.spots, self.over, self.tip = [], None, None
            self.c.bind("<Motion>", self.move)
            self.c.bind("<Leave>", lambda e: self.point(None))
            self.c.bind("<Button-1>", self.click)

        def clear(self):
            self.point(None)
            self.c.delete("all")
            self.spots.clear()

        def spot(self, box, command, item=None, normal=None, hover=None, tip=""):
            self.spots.append({"box": box, "command": command, "item": item, "normal": normal, "hover": hover, "tip": tip})

        def find(self, event):
            x, y = self.c.canvasx(event.x), self.c.canvasy(event.y)
            return next((p for p in reversed(self.spots) if p["box"][0] <= x < p["box"][2]
                         and p["box"][1] <= y < p["box"][3]), None)

        def move(self, event):
            self.point(self.find(event))

        def again(self):
            """Light up what's under the mouse after drawing everything anew."""
            x, y = self.c.winfo_pointerxy()
            if under_mouse() is self.c:
                self.point(self.find(SimpleNamespace(x=x - self.c.winfo_rootx(), y=y - self.c.winfo_rooty())))

        def point(self, spot):
            if spot is self.over:
                return
            if self.over and self.over["item"]:
                self.c.itemconfigure(self.over["item"], image=self.over["normal"])
            if self.tip:
                self.tip.destroy()
                self.tip = None
            self.over = spot
            if spot and spot["item"]:
                self.c.itemconfigure(spot["item"], image=spot["hover"])
            self.c.configure(cursor="hand2" if spot else "")
            if spot and spot["tip"]:
                self.tip = t = tk.Toplevel(root, bg=LINE)
                t.wm_overrideredirect(True)
                tk.Label(t, text=spot["tip"], bg=SEL, fg=TEXT, font=font, padx=px(10), pady=px(5)).pack(padx=1, pady=1)
                t.geometry(f"+{self.c.winfo_rootx() + int(spot['box'][2]) + px(12)}"
                           f"+{self.c.winfo_rooty() + int(spot['box'][1]) + px(6)}")

        def click(self, event):
            spot = self.find(event)
            if spot:
                self.point(None)
                root.after(1, spot["command"])      # after(), so the click is over when a window opens
            return spot

        def button(self, x, y, text, command, main=False, h=32, icon=None, after=None, right=False, w=0, on=True):
            """Draw a button. right means x is its right side. Returns its other side."""
            face, ink = (bold if main else font), (tone["ink"] if main else TEXT) if on else DIM
            extra = sum(px(20) for i in (icon, after) if i)
            w, h = max(w, measures[face].measure(text) + 2 * px(14) + extra), px(h)
            x = x - w if right else x
            look = ((tone["main"],), (tone["hover"],)) if main else ((FIELD, LINE), ("#352d5c", "#8f80c8"))
            if not on:
                look = (("#2a2445",) if main else ("#17132a", "#2a2445"),) * 2
            normal, hover = (pill(w, h, 8 * k, *colors) for colors in look)
            item = self.c.create_image(x, y, image=normal, anchor="nw")
            mid = y + h // 2
            if icon:
                self.c.create_image(x + px(14), mid, image=glyph(icon, ink, 14), anchor="w")
            self.c.create_text(x + px(14) + (px(20) if icon else 0) if icon or after else x + w // 2, mid, text=text,
                               font=face, fill=ink, anchor="w" if icon or after else "center")
            if after:
                self.c.create_image(x + w - px(12), mid, image=glyph(after, ink, 14), anchor="e")
            if on:
                self.spot((x, y, x + w, y + h), command, item, normal, hover)
            return x if right else x + w

    # layout
    rail = Board(root, bg=RAIL, width=px(76), height=1)
    rail.c.pack(side="left", fill="y")
    window = ttk.Frame(root)
    window.pack(side="left", fill="both", expand=True)
    side_pad = px(28)
    foot = ttk.Frame(window, padding=(side_pad, px(6), side_pad, px(10)))
    foot.pack(side="bottom", fill="x")
    status = tk.StringVar()
    bar = ttk.Progressbar(foot, length=px(180))
    ttk.Label(foot, textvariable=status, style="Muted.TLabel").pack(side="left", fill="x")

    def show_progress(share):
        """The bar is only on screen while something is downloading."""
        bar["value"] = 100 * share
        if share and not bar.winfo_ismapped():
            bar.pack(side="right")
        elif not share:
            bar.pack_forget()
    launcher_view, settings_view = ttk.Frame(window), ttk.Frame(window)
    banner = Board(launcher_view, bg="#1a1036", height=px(226))
    banner.c.pack(fill="x")
    stage = ttk.Frame(launcher_view, padding=(side_pad, px(14), side_pad, 0))
    stage.pack(fill="both", expand=True)
    TABS = ("Mods", "Profiles", "Tools", "Launcher settings")
    at = {"tab": "Mods", "page": None, "renew": None, "settings": None, "save": None, "changed": None}     # what's on screen
    wheels = []         # (widget, canvas): the mouse wheel over the widget scrolls the canvas

    def on_wheel(event):
        try:
            under = root.winfo_containing(event.x_root, event.y_root)
        except (KeyError, tk.TclError):     # a menu or a combobox list
            return
        for widget, canvas in reversed(wheels):
            if under and widget.winfo_exists() and (str(under) + ".").startswith(str(widget) + "."):
                if isinstance(under, tk.Text) and under.yview() != (0.0, 1.0):
                    return
                if canvas.yview() != (0.0, 1.0):
                    canvas.yview_scroll(-1 if event.num == 4 or event.delta > 0 else 1, "units")
                return
    for event in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
        root.bind_all(event, on_wheel, add="+")

    def scrolled(parent):
        """A frame that scrolls when it doesn't fit."""
        c = tk.Canvas(parent, bg=BG, highlightthickness=0, bd=0, yscrollincrement=px(24), height=1, width=1)
        side = ttk.Scrollbar(parent, command=c.yview)
        c.pack(side="left", fill="both", expand=True)
        inner = ttk.Frame(c)
        item = c.create_window(0, 0, window=inner, anchor="nw")

        def fitted(_=None):
            c.configure(scrollregion=(0, 0, 1, max(inner.winfo_reqheight(), c.winfo_height())))
            c.itemconfigure(item, width=c.winfo_width())
            if inner.winfo_reqheight() > c.winfo_height() > 1:
                side.pack(side="right", fill="y", padx=(px(8), 0), before=c)
            else:
                side.pack_forget()
        c.configure(yscrollcommand=side.set)
        inner.bind("<Configure>", fitted)
        c.bind("<Configure>", fitted)
        wheels[:] = [x for x in wheels if x[0].winfo_exists()] + [(parent, c)]
        return inner

    # the launchers on the left
    rail_top, reveal = [0], [True]      # the first tile shown, and whether to scroll to the launcher on screen

    def letters(key):
        """One letter, or two when launchers would look the same."""
        def short(name, n):
            words = name.split()
            return ("".join(w[0] for w in words[:2]) if n > 1 and len(words) > 1 else name[:n]).upper()
        names = {x["id"]: x["name"] for x in library.launchers}
        one = short(names[key], 1)
        return one if sum(short(n, 1) == one for n in names.values()) == 1 else short(names[key], 2)

    def launcher_picture(key, n):
        """The launcher's own icon in this size, or None."""
        name = f"launcher-{key}-{n}"
        if name not in pictures:
            pictures[name] = None
            try:
                w, h, data = read_png(library.icon_file(key).read_bytes())
                pictures[name] = tk.PhotoImage(data=raw_png(n, n, round_corners(n, resample(w, h, data, n), n * .28)))
            except (OSError, ValueError, KeyError, struct.error, zlib.error, tk.TclError):
                pass
        return pictures[name]

    def forget_picture(key):
        for name in [x for x in pictures if x.startswith(f"launcher-{key}-")]:
            del pictures[name]

    def draw_tile(board, key, x, y, n, selected=False):
        shot = launcher_picture(key, n)
        if shot:
            return board.c.create_image(x, y, image=shot, anchor="nw")
        item = board.c.create_image(x, y, image=pill(n, n, n * .28, tone["main"] if selected else "#241f3d"), anchor="nw")
        board.c.create_text(x + n // 2, y + n // 2, text=letters(key), font=(family, 13, "bold"),
                            fill=tone["ink"] if selected else MUTED)
        return item

    def draw_rail(_=None):
        rail.clear()
        c, n, step = rail.c, px(46), px(58)
        x, y = (px(76) - n) // 2, px(78)
        c.create_image(px(38), px(36), image=pictures["logo"])
        room = max(1, (c.winfo_height() - y - px(64)) // step)
        keys = [x["id"] for x in library.launchers]
        if len(keys) >= room:       # they scroll, and the + stays in sight
            room = max(1, room - 1)
        if reveal[0]:
            here = keys.index(key_of(engine))
            rail_top[0] = min(max(rail_top[0], here - room + 1), here)
            reveal[0] = c.winfo_height() < px(200)      # not laid out yet
        rail_top[0] = max(0, min(rail_top[0], len(keys) - room))
        for up, more in ((True, rail_top[0] > 0), (False, rail_top[0] + room < len(keys))):
            if more:
                at_y = y - px(9) if up else y + room * step - px(4)
                c.create_line(px(33), at_y + (px(2) if up else -px(2)), px(38), at_y - (px(2) if up else -px(2)),
                              px(43), at_y + (px(2) if up else -px(2)), fill=MUTED, width=max(1, px(2)))
        for key in keys[rail_top[0]:rail_top[0] + room] + [None]:
            if key:
                here = library.engines[key] is engine and not at["settings"]
                edge = px(3)
                lit = blank(n + 2 * edge, n + 2 * edge), pill(n + 2 * edge, n + 2 * edge, 15 * k, "#8f80c8")
                around = c.create_image(x - edge, y - edge, image=lit[0], anchor="nw")
                draw_tile(rail, key, x, y, n, here)
                if here:
                    c.create_image(0, y + n // 2, image=pill(px(4), px(28), 2 * k, tone["main"]), anchor="w")
                waiting = sum(library.engines[key].status(r)[0] == "update" for r in list(library.engines[key].mods))
                if waiting and not here:
                    c.create_image(x + n - px(2), y + px(2), image=pill(px(12), px(12), 6 * k, tone["main"], RAIL))
                name = library.engines[key].name
                rail.spot((x, y, x + n, y + n), lambda key=key: go_to(key), around, *lit, tip=name + (
                    f"  \u00b7  {waiting} update{'s' * (waiting != 1)}" if waiting else ""))
            else:
                look = pill(n, n, 13 * k, RAIL, LINE), pill(n, n, 13 * k, "#352d5c", "#8f80c8")
                item = c.create_image(x, y, image=look[0], anchor="nw")
                c.create_image(x + n // 2, y + n // 2, image=glyph("plus", MUTED, 17))
                rail.spot((x, y, x + n, y + n), lambda: add_launcher(), item, *look, "Add launcher")
            y += step
        y = c.winfo_height() - px(60)
        look = [pill(n, n, 13 * k, SEL if at["settings"] else RAIL), pill(n, n, 13 * k, "#352d5c", "#8f80c8")]
        item = c.create_image(x, y, image=look[0], anchor="nw")
        c.create_image(x + n // 2, y + n // 2, image=glyph("sliders", tone["text"] if at["settings"] else MUTED, 20))
        rail.spot((x, y, x + n, y + n), lambda: show_settings(), item, *look, "Settings")

    def scroll_rail(event):
        rail_top[0] += -1 if event.num == 4 or event.delta > 0 else 1
        draw_rail()
        return "break"
    for event in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
        rail.c.bind(event, scroll_rail)
    rail.c.bind("<Configure>", draw_rail)

    # the top of a launcher's page
    drawn = {"size": None, "later": None}

    def draw_banner():
        banner.clear()
        c, w = banner.c, banner.c.winfo_width()
        h = px(226 if window.winfo_height() >= px(690) else 196)
        if w < 50:
            return
        if drawn["size"] != (w, h):
            c.configure(height=h)
            picture("sunset", sunset(w, h, k))
            drawn["size"] = w, h
        c.create_image(0, 0, image=pictures["sunset"], anchor="nw")
        x, st = side_pad, engine.settings
        big = (family, 26, "bold")
        c.create_text(x, px(24), text=fit(engine.name, big, w * .6), font=big, fill="#ffffff", anchor="nw")
        on, updates = len(engine.active()), sum(engine.status(r)[0] == "update" for r in list(engine.mods))
        about = [f"{on} mod{'s' * (on != 1)} on"] + ([f"{updates} update{'s' * (updates != 1)}"] if updates else []) + (
            [st["game"]] if st["game"] else [])
        c.create_text(x, px(75), text=fit("   \u00b7   ".join(about), font, w * .62), font=font, fill="#d3cae6", anchor="nw")
        x = banner.button(x, px(106), "Play", lambda: play(), True, 42, "play", w=px(120)) + px(10)
        name = engine.current_profile()
        x = banner.button(x, px(106), "Profile: " + fit(name, font, px(150)) if name else "Profiles", lambda x=x: profile_menu(x),
                          h=42, after="down") + px(10)
        banner.button(x, px(106), "Open folder", lambda: open_path(st["game"] and expand(st["game"])), h=42, on=bool(st["game"]))
        if app_update[0]:
            banner.button(w - side_pad, px(22), f"Update app to {app_update[0]['label']}", lambda: show_settings("About"),
                          True, right=True)
        x = side_pad
        for tab in TABS:
            here = tab == at["tab"]
            face = bold if here else font
            wide = measures[face].measure(tab)
            size = wide + px(20), px(30)
            lit = blank(*size), pill(*size, 8 * k, "#3a2b59")
            item = c.create_image(x - px(10), h - px(43), image=lit[0], anchor="nw")
            c.create_text(x, h - px(28), text=tab, font=face, fill="#ffffff" if here else "#ddd4ee", anchor="w")
            if here:
                c.create_rectangle(x, h - px(3), x + wide, h, fill=tone["main"], width=0)
            banner.spot((x - px(12), h - px(46), x + wide + px(12), h), lambda tab=tab: show_tab(tab), item, *lit)
            x += wide + px(26)

    def resized(_):
        if drawn["later"]:
            root.after_cancel(drawn["later"])
        drawn["later"] = root.after(40, draw_banner)
    banner.c.bind("<Configure>", resized)
    window.bind("<Configure>", resized)

    def new_menu():
        return tk.Menu(root, tearoff=0, bg=PANEL, fg=TEXT, activebackground=SEL, activeforeground=TEXT,
                       disabledforeground=DIM, bd=0, font=font, selectcolor=TEXT)

    def pop_up(menu, x, y):
        """Show a menu, with some room around its lines."""
        if "spacer" not in pictures:
            picture("spacer", png(px(8), px(26), lambda x, y: (0, 0, 0, 0)))
        for i in range(menu.index("end") + 1):
            if menu.type(i) != "separator":
                menu.entryconfigure(i, image=pictures["spacer"], compound="left", label=menu.entrycget(i, "label") + "   ")
        menu.tk_popup(int(x), int(y))

    def profile_menu(x):
        menu, here = new_menu(), engine.current_profile()
        chosen = menu.chosen = tk.StringVar(menu, here or "")     # kept with the menu, or the mark disappears
        for name in sorted(engine.profiles(), key=str.lower):
            menu.add_radiobutton(label=name, value=name, variable=chosen, command=lambda name=name: (
                None if name == here or still_busy() else switch_profile(name)))
        if engine.profiles():
            menu.add_separator()
        menu.add_command(label="Manage profiles" if engine.profiles() else "Save the mods that are on as a profile",
                         command=lambda: show_tab("Profiles"))
        pop_up(menu, banner.c.winfo_rootx() + x, banner.c.winfo_rooty() + px(152))

    # the list of mods
    mods_page = ttk.Frame(stage)
    tools = ttk.Frame(mods_page)
    tools.pack(fill="x", pady=(0, px(12)))
    chips, showing = {}, ["all"]

    def show_only(which):
        showing[0] = which
        refresh()
    for which in ("all", "on", "updates"):
        chips[which] = ttk.Button(tools, style="Chip.TButton", command=lambda which=which: show_only(which))
        chips[which].pack(side="left", padx=(0, px(4)))
    update_all_btn = ttk.Button(tools, text="Update all", style="Main.TButton", command=lambda: still_busy() or update_all())
    update_all_btn.pack(side="right")
    add_btn = ttk.Button(tools, text="Add mod", image=glyph("plus", TEXT, 13, 7), compound="left", command=lambda: add_dialog())
    add_btn.pack(side="right", padx=px(8))
    pause_btn = ttk.Button(tools, text="Turn all off", command=lambda: pause_or_resume())
    pause_btn.pack(side="right")
    check_btn = ttk.Button(tools, image=glyph("again", TEXT, 16), style="Icon.TButton", command=lambda: check_all())
    check_btn.pack(side="right", padx=px(8))
    search = ttk.Entry(tools, font=font, width=12)
    search.pack(side="right", fill="x", expand=True, padx=(px(24), 0), ipady=px(2))

    def add_hint(entry, text, icon=None):
        """Grey text in a box until something is typed."""
        hint = tk.Label(entry, text=("  " if icon else "") + text, bg=FIELD, fg=DIM, font=font, bd=0, cursor="xterm",
                        **({"image": glyph(icon, DIM, 14), "compound": "left"} if icon else {}))
        hint.bind("<Button-1>", lambda e: entry.focus_set())

        def show(_=None):
            if entry.winfo_exists():
                if entry.get():
                    hint.place_forget()
                else:
                    hint.place(x=px(11), rely=.5, anchor="w")
        for event in ("<KeyRelease>", "<FocusIn>", "<FocusOut>", "<<Paste>>"):
            entry.bind(event, lambda e: root.after(1, show), add="+")
        show()
        return show
    show_search_hint = add_hint(search, "Search your mods", "find")
    for event in ("<KeyRelease>", "<<Paste>>", "<<Cut>>"):
        search.bind(event, lambda e: root.after(1, lambda: draw_list()), add="+")
    hunt_bar = ttk.Frame(mods_page)
    ttk.Label(hunt_bar, text="You're looking for a broken mod, so some mods are off.").pack(side="left")
    ttk.Button(hunt_bar, text="Continue search", style="Main.TButton", command=lambda: hunt_dialog()).pack(side="right")
    card = ttk.Frame(mods_page, style="Card.TFrame", padding=(0, px(4), 0, px(8)))
    card.pack(fill="both", expand=True)
    heads = tk.Canvas(card, bg=PANEL, height=px(32), highlightthickness=0, bd=0)
    heads.pack(fill="x", padx=px(6))
    under = tk.Frame(card, bg=PANEL)
    under.pack(fill="both", expand=True, padx=px(6))
    table = Board(under, bg=PANEL, height=1, width=1, yscrollincrement=px(25), takefocus=1)
    scroll = ttk.Scrollbar(under, command=table.c.yview)
    table.c.configure(yscrollcommand=lambda *share: (scroll.set(*share), light_row(), place_files()))
    table.c.pack(side="left", fill="both", expand=True)
    wheels.append((under, table.c))
    chosen, rows, ROW = [None], [], px(50)

    def selected():
        return chosen[0] if chosen[0] in engine.mods else None

    def choose(repo, show=True):
        """Mark a mod in the list, and scroll to it."""
        chosen[0] = repo
        draw_list()
        if show and repo in rows and rows:
            top, high = table.c.canvasy(0), table.c.winfo_height()
            y = rows.index(repo) * ROW
            if y < top or y + ROW > top + high:
                table.c.yview_moveto(max(0, y - high // 2) / (len(rows) * ROW))

    def listed():
        """The mods that match the search and the filter, those that need something first."""
        order = {"gone": 0, "update": 1, "unsure": 2, "error": 3, "new": 4}
        words = search.get().lower().split()
        out = [r for r in list(engine.mods) if all(w in title_of(r).lower() for w in words) and (
            showing[0] == "all" or showing[0] == "on" and engine.mods[r]["enabled"] and engine.mods[r]["installed"]
            or showing[0] == "updates" and engine.status(r)[0] == "update")]
        return sorted(out, key=lambda r: (order.get(engine.status(r)[0], 5), r.split("/")[1].lower()))

    def version_of(repo, code):
        m = engine.mods[repo]
        old = m["installed"]["label"] if m["installed"] else ""
        new = m["latest"]["label"] if m["latest"] else ""
        return f"{old} \u2192 {new}" if old and new and old != new and code in (
            "update", "unsure", "got", "skipped") else old or new or "-"

    lit_row = {"item": None}
    files_of = {"repo": None, "was": None, "box": None, "board": None, "side": None}      # the open files list

    def light_row(_=None):
        """Highlight the row under the mouse, or the one whose files are open."""
        if not lit_row["item"]:
            return
        i = rows.index(files_of["repo"]) if files_of["repo"] in rows else -1
        if i < 0 and under_mouse() is table.c:
            i = int(table.c.canvasy(table.c.winfo_pointery() - table.c.winfo_rooty())) // ROW
        shown = 0 <= i < len(rows)
        if shown:
            table.c.coords(lit_row["item"], 0, i * ROW + 1, table.c.winfo_width(), (i + 1) * ROW)
        table.c.itemconfigure(lit_row["item"], state="normal" if shown else "hidden")

    def close_files():
        if files_of["box"]:
            files_of["box"].destroy()
            files_of.update(repo=None, box=None, board=None, side=None)
            light_row()

    def open_files(repo):
        if files_of["was"] == repo:     # this click just closed it
            return
        close_files()
        box = tk.Frame(root, bg="#5a4d85", padx=1, pady=1)
        board = Board(box, bg="#2a2349", width=1, height=1, yscrollincrement=px(20))
        side = ttk.Scrollbar(box, command=board.c.yview)
        board.c.configure(yscrollcommand=side.set)
        board.c.pack(side="left", fill="both", expand=True)
        wheels[:] = [x for x in wheels if x[0].winfo_exists()] + [(box, board.c)]
        files_of.update(repo=repo, box=box, board=board, side=side)
        choose(repo, False)

    def draw_files():
        """Fill the open files list, or close it if its mod isn't on screen any more."""
        repo, board = files_of["repo"], files_of["board"]
        files = engine.choices(repo) if repo in rows else []
        if not files:
            close_files()
            return
        names = [Path(f["path"]).name for f in files]
        names = [n if names.count(n) == 1 else f"{Path(f['path']).parent.name}/{n}" for f, n in zip(files, names)]
        pad, high = px(7), px(40)
        wide = min(px(460), max(px(250), max(map(measures[font].measure, names)) + px(82)))
        note = "" if engine.mods[repo]["enabled"] else "The whole mod is off. These count once it's on."
        if note:
            wide = max(wide, measures[font].measure(note) + px(36))
        c = board.c
        board.clear()
        for i, (f, name) in enumerate(zip(files, names)):
            y, on, size = pad + i * high, not file_off(f), (wide - 2 * pad, high)
            look = blank(*size), pill(*size, 8 * k, "#372f5c")
            item = c.create_image(pad, y, image=look[0], anchor="nw")
            c.create_image(pad + px(10), y + high // 2, image=pictures["switch-on" if on else "switch-off"], anchor="w")
            c.create_text(pad + px(58), y + high // 2, text=fit(name, font, wide - px(82)), font=font,
                          fill=TEXT if on else MUTED, anchor="w")
            board.spot((pad, y, wide - pad, y + high), lambda f=f, on=on: still_busy() or background(
                lambda: engine.set_file(repo, f["path"], not on), say), item, *look)
        tall = 2 * pad + len(files) * high
        if note:
            c.create_text(pad + px(10), tall + px(6), text=note, font=font, fill=MUTED, anchor="w")
            tall += px(24)
        c.configure(scrollregion=(0, 0, wide, tall))
        files_of["size"] = wide, tall
        place_files()
        board.again()

    def place_files():
        """Put the files list under its row, or above it if there's more room there."""
        box, repo = files_of["box"], files_of["repo"]
        if not box or "size" not in files_of or repo not in rows:
            return
        c, (wide, tall) = table.c, files_of["size"]
        y = rows.index(repo) * ROW - int(c.canvasy(0))
        if not -ROW // 2 < y < c.winfo_height() - ROW // 2:     # scrolled away
            root.after_idle(close_files)
            return
        x, top = c.winfo_rootx() - root.winfo_rootx() + files_of["x"], c.winfo_rooty() - root.winfo_rooty() + y
        below, above = root.winfo_height() - top - ROW + px(4) - px(10), top - px(6)
        room = below if tall + 2 <= below or below >= above else above
        h = min(tall + 2, room, px(420))
        if tall + 2 > h:
            files_of["side"].pack(side="right", fill="y", before=files_of["board"].c)
            wide += px(12)
        else:
            files_of["side"].pack_forget()
        box.place(x=min(x, root.winfo_width() - wide - px(10)), y=top + ROW - px(4) if room == below else top + px(4) - h,
                  width=wide + 2, height=h)
        box.lift()

    def clicked(event):
        """A click anywhere else closes the files list."""
        box = files_of["box"]
        inside = box and (str(event.widget) + ".").startswith(str(box) + ".")
        files_of["was"] = files_of["repo"] if box and not inside else None
        if not inside:
            close_files()
    for event in ("<Button-1>", "<Button-3>"):
        root.bind_all(event, clicked, add="+")
    root.bind("<Escape>", lambda e: close_files(), add="+")

    def draw_list(_=None):
        lit_row["item"] = None
        table.clear()
        c, w = table.c, table.c.winfo_width()
        rows[:] = listed()
        if chosen[0] not in rows:
            chosen[0] = None
        choices = {r: files for r in rows if (files := engine.choices(r))}
        name_x, name_w = px(66), max(px(150), int(w * (.31 if choices else .25)))
        version_x = name_x + name_w + px(12)
        version_w = max(px(110), int(w * .16))
        state_x = version_x + version_w + px(12)
        heads.delete("all")
        c.configure(scrollregion=(0, 0, w, max(len(rows) * ROW, c.winfo_height())))
        if len(rows) * ROW > c.winfo_height() > 1:
            scroll.pack(side="right", fill="y")
        else:
            scroll.pack_forget()
            c.yview_moveto(0)
        if not rows:
            close_files()
            lines = ("No mods match", "Try another search or filter.") if engine.mods else (
                "No mods yet", "Press Add mod to get one from GitHub" + (", from another launcher" if len(library.launchers) > 1 else "")
                + " or from your PC.\nYou can also drop files on this window.\n\nAlready have mods in this launcher? "
                  "Open Tools and use Find installed mods.")
            c.create_text(w // 2, px(70), text=lines[0], font=(family, 14, "bold"), fill=TEXT)
            c.create_text(w // 2, px(94), text=lines[1], font=font, fill=MUTED, anchor="n", justify="center", width=w - px(80))
            return
        for x, text in ((px(16), "On"), (name_x, "Mod"), (version_x, "Version"), (state_x, "Status")):
            heads.create_text(x, px(17), text=text, font=(family, 9), fill=MUTED, anchor="w")
        still = busy["n"] or engine.settings.get("hunt")
        if chosen[0]:
            y = rows.index(chosen[0]) * ROW
            c.create_rectangle(0, y, w, y + ROW, fill="#262044", width=0)
        files_w = max((measures[font].measure(f"{len(files)} of {len(files)} files") for files in choices.values()),
                      default=0) + px(48)       # the same for every mod, so they line up
        lit_row["item"] = c.create_rectangle(0, 0, 0, 0, fill="#302950", width=0, state="hidden")
        for i, r in enumerate(rows):
            m, (code, text), y = engine.mods[r], engine.status(r), i * ROW
            mid = y + ROW // 2
            if i and r != chosen[0] and rows[i - 1] != chosen[0]:
                c.create_line(px(12), y, w - px(12), y, fill="#2c2549")
            can = engine.can_switch(r)
            on = can and m["enabled"]
            c.create_image(px(16), mid, image=pictures["switch-on" if on else "switch-off" if can else "switch-dim"], anchor="w")
            if can:
                table.spot((px(8), y, px(58), y + ROW), lambda r=r: act(r, toggle))
            room = name_w
            if r in choices:
                files = choices[r]
                count = sum(not file_off(f) for f in files)
                label = f"{len(files)} files" if count == len(files) else f"{count} of {len(files)} files"
                left = table.button(name_x + name_w, mid - px(15), label, lambda r=r: open_files(r), h=30, after="down",
                                    right=True, w=files_w)
                files_of["x"] = left
                room = left - name_x - px(10)
            c.create_text(name_x, mid, text=fit(title_of(r).split("/")[-1], bold, room), font=bold,
                          fill=TEXT if on or not can else MUTED, anchor="w")
            c.create_text(version_x, mid, text=fit(version_of(r, code), font, version_w), font=font, fill=MUTED, anchor="w")
            # buttons from the right
            x, look = w - px(12), (blank(px(28), px(28)), pill(px(28), px(28), 7 * k, "#51477a"))
            item = c.create_image(x, mid, image=look[0], anchor="e")
            c.create_image(x - px(14), mid, image=glyph("dots", MUTED, 18))
            table.spot((x - px(28), mid - px(14), x, mid + px(14)), lambda r=r, x=x, y=mid: (choose(r, False), more_menu(
                c.winfo_rootx() + x - px(28), c.winfo_rooty() + y + px(18) - int(c.canvasy(0)))), item, *look)
            x, top = x - px(38), mid - px(16)
            label = {"update": "Update", "unsure": "Update", "gone": "Reinstall", "new": "Install"}.get(code)
            if label and (m["latest"] or is_local(r)):
                x = table.button(x, top, label, lambda r=r: act(r, install), True, right=True, on=not still) - px(8)
            if code == "update" and m["latest"]:
                x = table.button(x, top, "What's new", lambda r=r: (choose(r, False), notes_dialog(r)), right=True) - px(8)
            text = {"off": "Off"}.get(code, text.replace(" (disabled)", ", off"))
            c.create_text(state_x, mid, text=fit(text, font, x - state_x - px(4)), font=font, anchor="w",
                          fill=MUTED if code in ("off", "ok", "unknown", "skipped") else COLORS[code])
        if files_of["repo"]:
            draw_files()
        light_row()
        table.again()

    def act(repo, what):
        """Do something with one mod from its row."""
        if still_busy():
            return
        choose(repo, False)
        what()

    def row_click(event, menu=False):
        table.c.focus_set()
        i = int(table.c.canvasy(event.y)) // ROW
        if 0 <= i < len(rows) and (menu or not table.find(event)):
            choose(rows[i], False)
            if menu:
                more_menu(event.x_root, event.y_root)

    def row_key(step):
        if rows:
            at_row = rows.index(chosen[0]) + step if chosen[0] else 0
            choose(rows[max(0, min(len(rows) - 1, at_row))])
        return "break"
    table.c.bind("<Button-1>", row_click, add="+")
    table.c.bind("<Motion>", light_row, add="+")
    table.c.bind("<Leave>", light_row, add="+")
    table.c.bind("<Button-3>", lambda e: row_click(e, True))
    table.c.bind("<Double-1>", lambda e: selected() and not table.find(e) and notes_dialog(selected()))
    for key, step in (("Up", -1), ("Down", 1), ("Prior", -6), ("Next", 6)):
        table.c.bind(f"<{key}>", lambda e, step=step: row_key(step))
    table.c.bind("<space>", lambda e: selected() and engine.can_switch(selected()) and act(selected(), toggle))
    table.c.bind("<Return>", lambda e: selected() and notes_dialog(selected()))
    table.c.bind("<Configure>", draw_list)

    # release notes
    def notes_box(parent, height, back=BG):
        """A text widget for release notes. Returns the function that fills it."""
        box = tk.Frame(parent, bg=back)
        box.pack(fill="both", expand=True)
        notes = tk.Text(box, bg=back, fg="#dcd4ec", font=font, wrap="word", relief="flat", padx=0, pady=0, bd=0,
                        highlightthickness=0, state="disabled", selectbackground="#4a3a78", cursor="arrow", width=72,
                        height=height, spacing2=px(3))
        side = ttk.Scrollbar(box, command=notes.yview)
        notes.configure(yscrollcommand=side.set)
        side.pack(side="right", fill="y", padx=(px(6), 0))
        notes.pack(side="left", fill="both", expand=True)
        for tag, options in {
            "p": dict(spacing3=px(3)), "gap": dict(font=(family, 4)),
            "h1": dict(font=(family, 14, "bold"), foreground=TEXT, spacing1=px(4), spacing3=px(6)),
            "h2": dict(font=(family, 12, "bold"), foreground=TEXT, spacing1=px(6), spacing3=px(5)),
            "h3": dict(font=bold, foreground=TEXT, spacing1=px(4), spacing3=px(4)),
            "quote": dict(lmargin1=px(14), lmargin2=px(14), foreground=MUTED, spacing3=px(3)),
            "pre": dict(font=(code_family, 9), background=PANEL, lmargin1=px(10), lmargin2=px(10), rmargin=px(10),
                        lmargincolor=PANEL, spacing1=px(1), spacing3=px(1)),
            **{f"li{i}": dict(lmargin1=px(6 + 18 * i), lmargin2=px(20 + 18 * i), spacing3=px(4)) for i in range(4)},
            **{f"more{i}": dict(lmargin1=px(20 + 18 * i), lmargin2=px(20 + 18 * i), spacing3=px(4)) for i in range(4)},
            "sign": dict(foreground=tone["text"]), "dim": dict(foreground=MUTED), "bold": dict(font=bold, foreground=TEXT),
            "italic": dict(font=(family, 10, "italic")), "strike": dict(overstrike=True),
            "mono": dict(font=(code_family, 9), background=PANEL, foreground="#ffc2da"),
            "link": dict(foreground="#9cc4ff"),
        }.items():
            try:
                notes.tag_configure(tag, **options)
            except tk.TclError:         # an older Tk without margin colours
                options.pop("lmargincolor", None)
                notes.tag_configure(tag, **options)
        for a, b in (("Enter", "hand2"), ("Leave", "arrow")):
            notes.tag_bind("link", f"<{a}>", lambda e, b=b: notes.configure(cursor=b))

        def write(pieces):
            notes.configure(state="normal")
            for i, (text, tags, link) in enumerate(pieces):
                if tags and tags[0] in ("h1", "h2", "h3"):
                    tags = tuple(t for t in tags if t != "bold")    # headings are bold already
                if link:
                    tags += ("link", f"go{i}")
                    notes.tag_bind(f"go{i}", "<Button-1>",
                                   lambda e, link=link: link() if callable(link) else open_outside(link))
                notes.insert("end", text, tags)
            notes.configure(state="disabled")
        return write

    def notes_dialog(repo):
        """What's new in a mod, and anything out of the ordinary about it."""
        m = engine.mods[repo]
        latest, inst, (code, text) = m["latest"], m["installed"], engine.status(repo)
        name = title_of(repo).split("/")[-1]
        d, f = dialog(name)

        def then(fn):
            def run():
                d.destroy()
                act(repo, fn)
            return run
        ttk.Label(f, text=(f"What's new in {name}" if code == "update" else name)[:60], style="Big.TLabel").pack(anchor="w")
        about = [latest["label"]] if latest and latest["label"] else []
        about.append("from this PC" if is_local(repo) else "by " + repo.split("/")[0])
        if latest and nice_date(latest["date"]):
            about.append(("added " if is_local(repo) else "released ") + nice_date(latest["date"]))
        if inst and not is_local(repo) and (not latest or inst["label"] != latest["label"]):
            about.append(f"you have {inst['label']}" if inst["label"] != "unknown" else "your version is unknown")
        ttk.Label(f, text="   \u00b7   ".join(about), style="Muted.TLabel").pack(anchor="w", pady=(px(4), 0))
        if code != "update":
            ttk.Label(f, text=text, font=bold, wraplength=px(560), justify="left",
                      foreground=MUTED if code in ("off", "unknown", "skipped") else COLORS[code]).pack(anchor="w", pady=(px(8), 0))
        tk.Frame(f, bg=BG, height=px(14)).pack()
        pieces = []
        if code == "skipped":
            pieces += [(f"You skipped {latest['label']}. ", ("p", "dim"), None),
                       ("Offer it again", ("p",), then(unskip)), ("\n", ("p",), None), ("\n", ("gap",), None)]
        if code == "gone":
            whole = inst["gone"] == "all"
            pieces += [(("All" if whole else "Some") + " of this mod's files are gone from your launcher's folders. Press "
                        "Reinstall to put them back, or ", ("p", "dim"), None),
                       ("take it off your list", ("p",), then(forget)) if whole else
                       ("keep it as it is", ("p",), then(lambda: simple(engine.mark_installed))),
                       (".\n", ("p", "dim"), None), ("\n", ("gap",), None)]
        if inst and inst.get("changed"):
            pieces += [("This mod's files changed since you added it.\n" if is_local(repo) else
                        "This mod's files changed since they were installed, and they don't match a version on "
                        "GitHub. Updating replaces them, but you can roll back.\n", ("p", "dim"), None), ("\n", ("gap",), None)]
        if inst and inst.get("download"):
            pieces += [(f"Unpacked to {inst['download']}\n", ("p", "dim"), None), ("\n", ("gap",), None)]
        if latest:
            pieces += render_notes(latest["notes"], repo) or [
                ("The author didn't write any release notes.", ("p", "dim"), None)]
        else:
            pieces.append(("Check for updates to see this mod's release notes.", ("p", "dim"), None))
        notes_box(f, min(20, max(6, sum(len(t) // 70 + t.count("\n") for t, _, _ in pieces) + 4)))(pieces)
        row = ttk.Frame(f)
        row.pack(fill="x", pady=(px(16), 0))
        if not is_local(repo):
            ttk.Button(row, text="Open on GitHub", command=lambda: open_outside(
                latest["url"] if latest and latest["url"] else "https://github.com/" + repo)).pack(side="left")
        label = {"update": "Update", "unsure": "Update", "gone": "Reinstall", "new": "Install"}.get(code)
        if label and (latest or is_local(repo)):
            ttk.Button(row, text=label, style="Main.TButton", command=then(install)).pack(side="right", padx=(px(8), 0))
        ttk.Button(row, text="Close", command=d.destroy).pack(side="right")
        run_dialog(d)

    def refresh():
        """Bring everything on screen up to date."""
        draw_rail()
        draw_banner()
        draw_list()
        refresh_buttons()
        if at["renew"]:
            at["renew"]()

    def refresh_buttons():
        hunting = bool(engine.settings.get("hunt"))
        idle = busy["n"] == 0 and not hunting
        codes = [engine.status(r)[0] for r in list(engine.mods)]
        waiting = codes.count("update")
        for which, count in (("all", len(codes)), ("updates", waiting), (
                "on", sum(bool(m["enabled"] and m["installed"]) for m in list(engine.mods.values())))):
            chips[which].configure(text=f"{which.capitalize()} {count}",
                                   style="ChipOn.TButton" if showing[0] == which else "Chip.TButton")
        check_btn.state(["!disabled" if idle and not busy["checks"] and engine.mods else "disabled"])
        update_all_btn.configure(text=f"Update all ({waiting})" if waiting else "Update all")
        update_all_btn.state(["!disabled" if idle and waiting else "disabled"])
        off, on = engine.paused(), engine.active()
        pause_btn.configure(text="Turn back on" if off else "Turn all off")
        pause_btn.state(["!disabled" if idle and (off or on) else "disabled"])
        if hunting and not hunt_bar.winfo_ismapped():
            hunt_bar.pack(fill="x", pady=(0, px(12)), before=card)
        elif not hunting:
            hunt_bar.pack_forget()

    # moving between pages
    def show_tab(tab):
        if not settled():
            return
        settings_view.pack_forget()
        launcher_view.pack(fill="both", expand=True)
        at.update(tab=tab, settings=None, renew=None, save=None)
        for child in settings_view.winfo_children():
            child.destroy()
        if at["page"]:
            at["page"].destroy()
            at["page"] = None
        if tab == "Mods":
            mods_page.pack(fill="both", expand=True)
        else:
            mods_page.pack_forget()
            at["page"] = ttk.Frame(stage)
            at["page"].pack(fill="both", expand=True)
            {"Profiles": profiles_page, "Tools": tools_page, "Launcher settings": launcher_page}[tab](scrolled(at["page"]))
        refresh()

    def show_settings(tab="General"):
        if not settled():
            return
        launcher_view.pack_forget()
        for child in settings_view.winfo_children():
            child.destroy()
        at.update(settings=tab, renew=None, save=None)
        settings_view.pack(fill="both", expand=True)
        head = ttk.Frame(settings_view, padding=(side_pad, px(22), side_pad, px(12)))
        head.pack(fill="x")
        ttk.Label(head, text="Settings", style="Big.TLabel").pack(anchor="w", pady=(0, px(12)))
        for name in ("General", "Help", "About"):
            ttk.Button(head, text=name, style="ChipOn.TButton" if name == tab else "Chip.TButton",
                       command=lambda name=name: show_settings(name)).pack(side="left", padx=(0, px(4)))
        body = ttk.Frame(settings_view, padding=(side_pad, px(4), side_pad, 0))
        body.pack(fill="both", expand=True)
        f = scrolled(body)
        {"General": general_page, "Help": help_page, "About": about_page}[tab](f, f)
        refresh()

    started = set()     # launchers whose leftovers were looked at since the app opened

    def go_to(key, tab="Mods"):
        """Show another launcher."""
        nonlocal engine
        new = library.engines[key]
        if new is not engine:
            if busy["n"]:
                still_busy()
                return
            if not settled():
                return
            at["save"] = None
            engine = new
            reveal[0] = True
            library.set(last=key)
            chosen[0] = None
            showing[0] = "all"
            search.delete(0, "end")
            show_search_hint()
            table.c.yview_moveto(0)
            if status.get().startswith("Checked at") or not busy["checks"]:
                status.set("")
            show_tab(tab)
            root.after(50, look_in)
        else:
            show_tab(tab if at["settings"] or at["tab"] != "Mods" else "Mods")

    def look_in():
        """What to ask the first time a launcher is shown: unfinished work and misplaced mods."""
        if key_of(engine) in started or busy["n"] or root.grab_current():
            return
        started.add(key_of(engine))
        if engine.settings.get("switching"):
            offer_unfinished()
        elif not engine.settings.get("hunt"):
            offer_move()

    def key_of(e):
        return next(key for key, x in library.engines.items() if x is e)

    def boxed(parent, title, text="", pady=(0, 10)):
        """A row on a card: a name, an explanation, and room on the right for what it's about."""
        f = ttk.Frame(parent, style="Card.TFrame", padding=(px(18), px(14)))
        f.pack(fill="x", pady=(px(pady[0]), px(pady[1])))
        right = ttk.Frame(f, style="Inner.TFrame")
        right.pack(side="right", padx=(px(16), 0))
        ttk.Label(f, text=title, style="CardBold.TLabel").pack(anchor="w")
        if text:
            about = ttk.Label(f, text=text, style="Meta.TLabel", justify="left", wraplength=px(520))
            about.pack(anchor="w", pady=(px(3), 0))
            f.bind("<Configure>", lambda e: about.configure(
                wraplength=max(px(160), min(px(520), e.width - right.winfo_reqwidth() - px(56)))))
        return right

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
        here = engine
        repos = [r for r in here.mods if here.touched(r) or here.awaited(r)]

        def work():
            here.fresh_look()
            for repo in repos:
                before = here.status(repo)
                text = here.inspect(repo)
                if text or here.status(repo) != before:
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

    def folder_first():
        """Most things need the launcher's folder. Says so and returns True while there isn't one."""
        if engine.settings["game"]:
            return False
        messagebox.showinfo(APP, "Choose your launcher's folder first.", parent=root)
        show_tab("Launcher settings")
        return True

    def add_repo(text, parent):
        """Put a GitHub mod on the list. False if that isn't possible."""
        here = engine
        try:
            repo = here.add(text)
        except AppError as e:
            messagebox.showerror(APP, str(e), parent=parent)
            return False
        showing[0] = "all"
        search.delete(0, "end")
        show_search_hint()
        choose(repo)
        say(f"Checking {repo}...")
        background(lambda: here.check(repo), lambda _: say(f"Added {repo}. Press Install to get it."), "checks")
        return True

    def add_dialog():
        if still_busy():
            return
        d, f = dialog("Add a mod")
        wide = px(380)
        tk.Frame(f, bg=BG, width=wide, height=1).pack()
        ttk.Label(f, text="From GitHub", font=bold).pack(anchor="w")
        row = ttk.Frame(f)
        row.pack(fill="x", pady=(px(6), px(18)))
        box = ttk.Entry(row, font=font)
        box.pack(side="left", fill="x", expand=True, ipady=px(2))
        add_hint(box, "Paste a link or owner/name")

        def add(_=None):
            if add_repo(box.get(), d):
                d.destroy()

        def then(fn):
            def run():
                d.destroy()
                root.after(10, fn)
            return run
        ttk.Button(row, text="Add", style="Main.TButton", command=add).pack(side="left", padx=(px(8), 0))
        box.bind("<Return>", add)
        ttk.Label(f, text="From another launcher", font=bold).pack(anchor="w")
        if len(library.launchers) > 1:
            ttk.Button(f, text="Pick from mods you already have", command=then(bring_dialog)).pack(
                fill="x", pady=(px(6), px(18)))
        else:
            ttk.Label(f, text="Press + on the left to add your other launchers. Then you can use the mods you have "
                              "here on them too.", style="Muted.TLabel", wraplength=wide, justify="left").pack(
                anchor="w", pady=(px(4), px(18)))
        ttk.Label(f, text="From your PC", font=bold).pack(anchor="w")
        row = ttk.Frame(f)
        row.pack(fill="x", pady=(px(6), 0))

        def from_pc(pick):
            if folder_first():
                d.destroy()
            elif paths := pick():
                d.destroy()
                add_local(paths)
        ttk.Button(row, text="Choose files", command=lambda: from_pc(lambda: pick_files(
            d, "Choose a packed mod, or the files of one mod", last_place[0]))).pack(side="left", fill="x", expand=True)
        ttk.Button(row, text="Choose a folder", command=lambda: from_pc(lambda: list(filter(None, [pick_folder(
            d, "Choose the mod's folder", last_place[0])])))).pack(side="left", fill="x", expand=True, padx=(px(8), 0))
        ttk.Label(f, text="Packed files like .zip, .7z and .rar work as they are. You can also drop them on the window.",
                  style="Muted.TLabel", wraplength=wide, justify="left").pack(anchor="w", pady=(px(8), 0))
        root.after(150, lambda: box.winfo_exists() and box.focus_set())
        run_dialog(d, add_btn)

    def picker(parent, note, height=8):
        """A searchable list with boxes to tick. Returns the ticked keys, which stay up to date, and the function
        that fills it with rows: (key, text, note, locked)."""
        ticked, rows = set(), []
        find = ttk.Entry(parent, font=font)
        find.pack(fill="x", ipady=px(2), pady=(0, px(8)))
        show_hint = add_hint(find, "Search", "find")
        frame = ttk.Frame(parent)
        frame.pack(fill="both")
        t = ttk.Treeview(frame, columns=("note",), show="tree", height=height, selectmode="browse")
        t.column("#0", width=px(270), anchor="w")
        t.column("note", width=px(note), anchor="e")
        t.tag_configure("dim", foreground=DIM)
        side = ttk.Scrollbar(frame, command=t.yview)
        t.configure(yscrollcommand=side.set)
        side.pack(side="right", fill="y")
        t.pack(side="left", fill="both", expand=True)

        def fill(_=None):
            words = find.get().lower().split()
            t.delete(*t.get_children())
            for i, (key, text, about, locked) in enumerate(rows):
                if all(w in text.lower() for w in words):
                    t.insert("", "end", iid=str(i), text="  " + text, values=(about + "  ",), tags=("dim",) if locked else (),
                             image=pictures["CheckDim" if locked else "Check1" if key in ticked else "Check"])

        def flip(i):
            key, _, _, locked = rows[int(i)]
            if not locked:
                ticked.symmetric_difference_update({key})
                t.item(i, image=pictures["Check1" if key in ticked else "Check"])
                t.event_generate("<<Ticked>>")

        def show(new, on=()):
            rows[:] = new
            ticked.clear()
            ticked.update(on)
            find.delete(0, "end")
            show_hint()
            fill()
            t.event_generate("<<Ticked>>")

        def everything():
            """Tick all that match the search, or untick them if they're ticked already."""
            shown = {rows[int(i)][0] for i in t.get_children() if not rows[int(i)][3]}
            (ticked.difference_update if shown <= ticked else ticked.update)(shown)
            fill()
            t.event_generate("<<Ticked>>")
        for event in ("<KeyRelease>", "<<Paste>>", "<<Cut>>"):
            find.bind(event, lambda e: root.after(1, lambda: t.winfo_exists() and fill()), add="+")
        t.bind("<Button-1>", lambda e: t.identify_row(e.y) and flip(t.identify_row(e.y)))
        t.bind("<space>", lambda e: t.selection() and flip(t.selection()[0]))
        return ticked, show, everything, t

    def copied(problems, text):
        refresh()
        say(text)
        if problems:
            messagebox.showwarning(APP, "Some of it didn't work:\n\n" + "\n\n".join(problems[:6]) + (
                f"\n\nand {len(problems) - 6} more" if len(problems) > 6 else ""), parent=root)

    def bring_dialog():
        """Add mods that another launcher has to this one."""
        if still_busy() or folder_first():
            return
        here, others = engine, [e for e in library.engines.values() if e is not engine]
        d, f = dialog("Add mods from another launcher")
        ttk.Label(f, text=f"Add mods to {here.name}", style="Title.TLabel").pack(anchor="w")
        ttk.Label(f, text="Pick from the mods you use on another launcher. They're copied, so each launcher keeps "
                          "its own.", style="Muted.TLabel", wraplength=px(420), justify="left").pack(
            anchor="w", pady=(px(2), px(12)))
        source = ttk.Combobox(f, values=["From " + e.name for e in others], state="readonly", font=font)
        source.pack(fill="x", pady=(0, px(8)))
        ticked, show, everything, t = picker(f, 160)

        def fill(_=None):
            source.selection_clear()
            e, have = others[source.current()], {r.lower() for r, m in here.mods.items() if m["installed"]}
            show(sorted(((r, title_of(r).split("/")[-1], "Already added" if r.lower() in have else
                          m["installed"]["label"] if m["installed"] else "Not installed", r.lower() in have)
                         for r, m in list(e.mods.items())), key=lambda x: (x[3], x[1].lower())))

        def count(_=None):
            go.configure(text=f"Add {len(ticked)} mod{'s' * (len(ticked) != 1)}")
            go.state(["!disabled" if ticked else "disabled"])

        def add():
            e, wanted = others[source.current()], sorted(ticked, key=str.lower)
            d.destroy()

            def work():
                bad = []
                for r in wanted:
                    events.put(("say", f"Adding {title_of(r)}..."))
                    try:
                        here.bring(e, r)
                    except AppError as problem:
                        bad.append(f"{title_of(r)}: {problem}")
                return bad
            background(work, lambda bad: copied(bad, f"Added {len(wanted) - len(bad)} mod"
                                                     f"{'s' * (len(wanted) - len(bad) != 1)} from {e.name}."))
        row = ttk.Frame(f)
        row.pack(fill="x", pady=(px(14), 0))
        ttk.Button(row, text="Select all", command=everything).pack(side="left")
        go = ttk.Button(row, style="Main.TButton", command=add)
        go.pack(side="right")
        ttk.Button(row, text="Cancel", command=d.destroy).pack(side="right", padx=px(8))
        t.bind("<<Ticked>>", count)
        source.bind("<<ComboboxSelected>>", fill)
        source.current(max(range(len(others)), key=lambda i: len(others[i].mods)))
        fill()
        count()
        run_dialog(d)

    def use_on_dialog():
        """Choose which launchers have this mod."""
        here, repo = engine, selected()
        name = title_of(repo).split("/")[-1]

        def there(key):
            return next((r for r in library.engines[key].mods if r.lower() == repo.lower()), None)
        have = {x["id"]: r for x in library.launchers if (r := there(x["id"]))}
        d, f = dialog("Use on other launchers")
        ttk.Label(f, text=f"Use {name} on"[:50], style="Title.TLabel").pack(anchor="w")
        ttk.Label(f, text="Tick the launchers that should have this mod. Unticking one uninstalls it there.",
                  style="Muted.TLabel", wraplength=px(420), justify="left").pack(anchor="w", pady=(px(2), px(12)))
        ticked, show, _, t = picker(f, 160, min(8, max(4, len(library.launchers))))

        def note(key):
            m = library.engines[key].mods[have[key]] if key in have else None
            return "" if not m else m["installed"]["label"] if m["installed"] else "Not installed"
        count = tk.StringVar()

        def save():
            new = [x["id"] for x in library.launchers if x["id"] in ticked and x["id"] not in have]
            gone = [k for k in have if k not in ticked]
            if gone and not messagebox.askokcancel(APP, f"Uninstall {name} from {', '.join(library.engines[k].name for k in gone)}"
                                                        " and take it off the list there?", parent=d):
                return
            d.destroy()
            if not new and not gone:
                return

            def work():
                bad = []
                for key in new + gone:      # copy it before it's taken off
                    e = library.engines[key]
                    try:
                        if key in have:
                            e.uninstall(have[key], True)
                        else:
                            e.bring(here, repo)
                    except AppError as problem:
                        bad.append(f"{e.name}: {problem}")
                        if key not in have:
                            gone.clear()    # don't take it away when copying it failed
                            break
                return bad
            say(f"Changing where {name} is used...")
            background(work, lambda bad: copied(bad, "" if bad else f"Saved. {name} is on {len(ticked)} "
                                                                    f"launcher{'s' * (len(ticked) != 1)}."))
        row = ttk.Frame(f)
        row.pack(fill="x", pady=(px(14), 0))
        ttk.Label(row, textvariable=count, style="Muted.TLabel").pack(side="left")
        ttk.Button(row, text="Save", style="Main.TButton", command=save).pack(side="right")
        ttk.Button(row, text="Cancel", command=d.destroy).pack(side="right", padx=px(8))
        t.bind("<<Ticked>>", lambda e: count.set(f"{len(ticked)} of {len(library.launchers)} selected"))
        show([(x["id"], x["name"], note(x["id"]), False) for x in library.launchers], have)
        count.set(f"{len(ticked)} of {len(library.launchers)} selected")
        run_dialog(d)

    def choose_local(repo):
        """Choose the files or folder that replace a mod from this PC."""
        if still_busy() or folder_first():
            return
        picked = []
        d, f = dialog("Replace a mod")
        ttk.Label(f, text=f"Choose the new version of {title_of(repo)}", style="Title.TLabel").pack(anchor="w")
        ttk.Label(f, style="Muted.TLabel", justify="left", wraplength=px(440),
                  text="Packed files like .zip, .7z and .rar work as they are. You'll see where everything goes "
                       "before anything is copied.").pack(anchor="w", pady=(4, 16))

        def choose_with(pick):
            if paths := pick():
                picked[:] = paths
                d.destroy()
        row = ttk.Frame(f)
        row.pack(fill="x")
        ttk.Button(row, text="Choose files", style="Main.TButton", command=lambda: choose_with(lambda: pick_files(
            d, "Choose a packed mod, or the files of one mod", last_place[0]))).pack(side="left")
        ttk.Button(row, text="Choose a folder", command=lambda: choose_with(lambda: list(filter(None, [pick_folder(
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
        """Check in the background when it's time: no pop-ups, and the buttons stay usable."""
        every, since = library.prefs["check_every"], time.time() - checked["at"]
        if busy["n"] or busy["checks"] or checked["running"] or root.grab_current():
            return
        if every == "half" and can_check(len({r.lower() for e in library.engines.values() for r in list(e.mods)
                                              if not is_local(r)}), since, focus) \
                or every == "day" and time.time() - library.prefs["checked"] >= CHECK_EVERY["day"] and since > 1800:
            look_over([engine] + [e for e in library.engines.values() if e is not engine])

    def look_over(engines):
        """Quietly check every mod on these launchers, and the app itself."""
        here = engine
        checked.update(at=time.time(), running=True)
        for e in engines:
            e.fresh_look()

        def work():
            changed, found = False, []
            try:
                for e in engines:
                    REUSE.age = 0 if e is here else 600     # a mod on several launchers is asked about once
                    for repo in list(e.mods) if e.settings["game"] else ():
                        if repo not in e.mods:
                            continue
                        before = e.status(repo), e.mods[repo]["latest"]
                        try:
                            text = e.check(repo, quiet=True)
                        except TryLater as problem:
                            if LIMIT["left"] == 0 or "reach" in str(problem):
                                raise       # the rest would fail too
                            continue
                        except KeyError:
                            continue        # taken off the list meanwhile
                        if text and e is here:
                            found.append(text)
                        if repo in e.mods and (text or before != (e.status(repo), e.mods[repo]["latest"])):
                            changed = True
                if new := find_app_update():
                    events.put(("app", new))
                library.set(checked=time.time())
            except AppError as problem:
                LOG.info("Automatic check stopped: %s", problem)
                if changed:
                    events.put(("checked", True, found if here is engine else []))
            except Exception:
                LOG.exception("Automatic check")
            else:
                events.put(("checked", changed, found if here is engine else []))
            finally:
                REUSE.age = 0
                checked["running"] = False
        pool.submit(work)

    tried = set()       # updates that were installed by themselves, or couldn't be

    def update_quietly():
        """Install the updates that need no choices, if the user wants that."""
        if not library.prefs["auto_update"] or busy["n"] or root.grab_current():
            return
        jobs = [(e, r) for e in library.engines.values() if not e.settings.get("hunt") and not e.settings.get("switching")
                for r, m in list(e.mods.items()) if m["enabled"] and e.status(r)[0] == "update"
                and (e.data, r, m["latest"]["id"], m["latest"]["date"]) not in tried]
        if not jobs:
            return
        tried.update((e.data, r, e.mods[r]["latest"]["id"], e.mods[r]["latest"]["date"]) for e, r in jobs)

        def work():
            good, left = 0, 0
            for e, r in jobs:
                try:
                    plan = e.prepare(r, None, progress)
                    if plan["ask"] or plan["conflicts"]:
                        e.discard(plan)
                        left += 1
                        continue
                    e.apply(plan)
                    good += 1
                except Exception as problem:    # it stays on the list as an update, with its button
                    LOG.error("Updating %s on %s by itself: %s", r, e.name, problem)
                    left += 1
            return good, left

        def done(result):
            good, left = result
            say(f"Updated {good} mod{'s' * (good != 1)} automatically." + (
                f" {left} need{'s' * (left == 1)} you to press Update." if left else ""))
        say("Installing mod updates...")
        background(work, done)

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

    def check_all(then=lambda: None):
        here = engine
        repos = list(here.mods)
        if not repos or busy["n"] or busy["checks"]:
            then()
            return
        checked["at"] = time.time()
        here.fresh_look()
        say(f"Checking {len(repos)} mods...")
        left, found = [len(repos)], []

        def one(text):
            left[0] -= 1
            if text:
                found.append(text)
            if not left[0]:
                if here is engine:
                    say(check_summary(found))
                then()
                update_quietly()

        def look(repo):
            try:
                return here.check(repo)
            except KeyError:
                if repo in here.mods:
                    raise       # not just taken off the list meanwhile
        for r in repos:
            background(lambda r=r: look(r), one, "checks")

    def scan():
        if folder_first():      # offers to scan once a folder is saved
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
                choose(repo)
        background(lambda: engine.apply(plan), done)

    def open_path(path):
        if path and Path(path).is_dir():
            open_outside(path)

    def update_all(ask=True):
        repos = [r for r in engine.mods if engine.status(r)[0] == "update"]
        if ask and not messagebox.askokcancel(APP, f"Update {len(repos)} mod{'s' * (len(repos) != 1)}?\n\n" + "\n".join(repos),
                                              parent=root):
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

    def more_menu(x, y):
        repo = selected()
        m, code, local = engine.mods[repo], engine.status(repo)[0], is_local(repo)
        inst, menu = m["installed"], new_menu()

        def item(label, cmd, on=True, free=False):
            """free means it only looks at things, so it's fine while the app is busy."""
            menu.add_command(label=label, command=cmd if free else lambda: still_busy() or cmd(), state="normal" if on else "disabled")
        if len(library.launchers) > 1:
            item("Use on other launchers", use_on_dialog)
            menu.add_separator()
        if m["previous"]:
            item(f"Roll back to {m['previous']['label']}", rollback)
        elif not local:
            item("Roll back", rollback, False)
        if local:
            item("Replace with a newer file", install)
        else:
            item("Reinstall" if inst else "Install", install, m["latest"])
            if code == "skipped":
                item("Stop skipping this update", unskip)
            else:
                item("Skip this update", skip, code in ("update", "unsure"))
        menu.add_separator()
        if not local:
            item("Open on GitHub", lambda: open_outside("https://github.com/" + repo), free=True)
        item("Open its folder", open_folder, inst and (inst["files"] or inst.get("download")), True)
        item("Details", lambda: notes_dialog(repo), free=True)
        if not local:
            menu.add_separator()
            item("Options", options_dialog)
            item("Choose where its files go", lambda: install(ask=True), m["latest"])
            item("I already have the latest installed", lambda: simple(engine.mark_installed), m["latest"] and code != "ok")
        menu.add_separator()
        if not local:
            item("Uninstall", uninstall, inst)
        item("Uninstall and remove from list", forget)
        pop_up(menu, x, y)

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

    def profiles_page(f):
        right = boxed(f, "New profile", "A profile remembers which mods are on. Using one turns those on and all your "
                                        f"other mods off. {engine.name} has its own profiles.")
        box = ttk.Entry(right, font=font, style="Card.TEntry", width=24)
        box.pack(side="left", ipady=px(2))
        add_hint(box, "Name")
        box.bind("<Return>", lambda e: save_new())
        ttk.Button(right, text="Save current mods", style="Card.Main.TButton", command=lambda: save_new()).pack(
            side="left", padx=(px(8), 0))
        holder, shown = ttk.Frame(f), [None]
        holder.pack(fill="x")

        def save(name):
            try:
                engine.save_profile(name)
            except AppError as e:
                messagebox.showinfo(APP, str(e), parent=root)
                return
            box.delete(0, "end")
            box.event_generate("<FocusOut>")
            count = len(engine.active())
            say(f"Saved {name} with the {count} mod{'s' * (count != 1)} that {'are' if count != 1 else 'is'} on now.")
            refresh()

        def save_new():
            name = " ".join(box.get().split())[:40]
            if still_busy():
                return
            if engine.paused():
                messagebox.showinfo(APP, "All your mods are off right now. Press Turn back on first.", parent=root)
            elif name.lower() in map(str.lower, engine.profiles()):
                messagebox.showinfo(APP, "There's already a profile with that name.", parent=root)
            else:
                save(name)

        def save_over(name):
            if not still_busy() and messagebox.askokcancel(
                    APP, f"Replace the mods in {name} with the ones that are on now?", parent=root):
                save(name)

        def delete(name):
            if not still_busy() and messagebox.askokcancel(
                    APP, f"Delete the profile {name}?\n\nYour mods stay as they are.", parent=root):
                engine.delete_profile(name)
                refresh()

        def renew():
            here = engine.current_profile()
            now = [(name, name == here, [title_of(r).split("/")[-1] for r in engine.profile_mods(name)])
                   for name in sorted(engine.profiles(), key=str.lower)]
            if now == shown[0]:
                return
            shown[0] = now
            for child in holder.winfo_children():
                child.destroy()
            for name, used, mods in now:
                right = boxed(holder, name, f"{len(mods)} mod{'s' * (len(mods) != 1)}" + (
                    ": " + ", ".join(mods[:8]) + (f" and {len(mods) - 8} more" if len(mods) > 8 else "") if mods else ""))
                for text, command in (("Delete", delete), ("Save current mods to it", save_over)):
                    ttk.Button(right, text=text, style="Card.TButton", command=lambda c=command, name=name: c(name)).pack(
                        side="right", padx=(px(8), 0))
                use = ttk.Button(right, text="In use" if used else "Use", style="Card.TButton" if used else "Card.Main.TButton",
                                 command=lambda name=name: still_busy() or switch_profile(name))
                use.pack(side="right")
                if used:
                    use.state(["disabled"])
        at["renew"] = renew

    def tools_page(f):
        def tool(title, text, label, command, main=False):
            b = ttk.Button(boxed(f, title, text), text=label, command=command,
                           style="Card.Main.TButton" if main else "Card.TButton")
            b.pack()
            return b
        tool("Find installed mods", "Looks through this launcher's folders for mods you put there yourself, so the app can "
             "update them.", "Find mods", lambda: still_busy() or scan())
        hunt = tool("Find the broken mod", "When the game crashes and you don't know which mod does it. The app turns some "
                    "mods off, you test, and after a few rounds it knows.", "Start", lambda: hunt_dialog())
        share = tool("Share your mod list", "Saves a small file with the names of your GitHub mods, to send to a friend.",
                     "Share", lambda: share_list())
        tool("Open a mod list", "Shows the mods in a file you got from a friend, and installs the ones you pick.",
             "Open a file", lambda: still_busy() or folder_first() or open_list(
                 (pick_files(root, "Choose a mod list", last_place[0]) or [None])[0]))

        def renew():
            hunt.configure(text="Continue search" if engine.settings.get("hunt") else "Start",
                           style="Card.Main.TButton" if engine.settings.get("hunt") else "Card.TButton")
            share.state(["!disabled" if any(m["installed"] for m in list(engine.mods.values())) else "disabled"])
        at["renew"] = renew

    def settled():
        """Ask about unsaved changes before leaving a page. False means stay."""
        if not at["save"] or not at["changed"]():
            return True
        answer = messagebox.askyesnocancel(APP, f"Save your changes to {engine.name}?", parent=root)
        return answer is False or answer is True and at["save"](True)

    def choice(parent, options, value, command):
        """Buttons next to each other, one of them chosen. options: (key, text). Returns the function that marks one."""
        made = {}

        def mark(key):
            for other, b in made.items():
                b.configure(style="Card.Main.TButton" if other == key else "Card.TButton")
        for key, text in options:
            made[key] = ttk.Button(parent, text=text, command=lambda key=key: (mark(key), command(key)))
            made[key].pack(side="left", padx=(px(6) if len(made) > 1 else 0, 0))
        mark(value)
        return mark

    def launcher_page(f):
        st, key = engine.settings, key_of(engine)
        name = tk.StringVar(value=engine.name)
        fields = {x: tk.StringVar(value=st[x]) for x in ("game", "dlls", "plugins", "scripts", "loader", "launcher", "args")}
        card = ttk.Frame(f, style="Card.TFrame", padding=px(18))
        card.pack(fill="x")

        def field(parent, text, var, **where):
            ttk.Label(parent, text=text, style="Meta.TLabel").pack(anchor="w", **where)
            row = ttk.Frame(parent, style="Inner.TFrame")
            row.pack(fill="x", pady=(px(4), px(12)), **where)
            box = ttk.Entry(row, textvariable=var, font=font, style="Card.TEntry")
            box.pack(side="left", fill="x", expand=True, ipady=px(2))
            return row, box

        def pair(parent):
            """Two columns of the same width."""
            row = ttk.Frame(parent, style="Inner.TFrame")
            row.pack(fill="x")
            out = []
            for i in range(2):
                row.columnconfigure(i, weight=1, uniform="half")
                out.append(ttk.Frame(row, style="Inner.TFrame"))
                out[i].grid(row=0, column=i, sticky="new", padx=(0, px(8)) if not i else (px(8), 0))
            return out
        top = ttk.Frame(card, style="Inner.TFrame")
        top.pack(fill="x")
        left = ttk.Frame(top, style="Inner.TFrame")
        left.pack(side="left", padx=(0, px(16)))
        ttk.Label(left, text="Icon", style="Meta.TLabel").pack(anchor="w")
        icon_row = ttk.Frame(left, style="Inner.TFrame")
        icon_row.pack(pady=(px(4), px(12)))
        tile = Board(icon_row, bg=PANEL, width=px(36), height=px(36))
        tile.c.pack(side="left", padx=(0, px(8)))

        def draw_icon():
            forget_picture(key)
            tile.clear()
            draw_tile(tile, key, 0, 0, px(36), True)
            refresh()

        def use_icon(path):
            try:
                library.set_icon(key, path)
            except (AppError, OSError) as e:
                messagebox.showerror(APP, str(e), parent=root)
            draw_icon()

        def own_icon():
            target = fields["launcher"].get().strip() or find_launcher(engine)
            if not target or is_address(target):
                messagebox.showinfo(APP, "Choose the program that Play opens first.", parent=root)
            else:
                use_icon(expand(target))

        def icon_menu():
            menu = new_menu()
            menu.add_command(label="Choose a picture or program", command=lambda: (
                got := pick_files(root, "Choose a .png, .ico or .exe file", fields["game"].get())) and use_icon(got[0]))
            menu.add_command(label="Use the launcher's own icon", command=own_icon)
            menu.add_command(label="Use its first letter", command=lambda: use_icon(None))
            pop_up(menu, change.winfo_rootx(), change.winfo_rooty() + change.winfo_height() + px(4))
        change = ttk.Button(icon_row, text="Change", style="Card.TButton", command=icon_menu)
        change.pack(side="left")
        right = ttk.Frame(top, style="Inner.TFrame")
        right.pack(side="left", fill="x", expand=True)
        field(right, "Name", name)

        row, _ = field(card, "Main folder", fields["game"])

        def style_of():
            return "bin" if fields["plugins"].get().replace("\\", "/").lower().startswith("bin/") else "root"

        def use_style(style):
            for x in ("dlls", "plugins", "scripts", "loader"):
                fields[x].set(style[x])

        def browse():
            if p := pick_folder(root, "Choose your launcher's main folder", fields["game"].get()):
                fields["game"].set(os.path.normpath(p))
                use_style(detect_style(p))
        ttk.Button(row, text="Browse", style="Card.TButton", command=browse).pack(side="left", padx=(px(8), 0))
        left, right = pair(card)
        row, _ = field(left, "What Play opens (a program or a steam:// address)", fields["launcher"])

        def find_program():
            if picked := pick_files(root, "Choose your launcher", fields["game"].get()):
                fields["launcher"].set(os.path.normpath(picked[0]))
        ttk.Button(row, text="Browse", style="Card.TButton", command=find_program).pack(side="left", padx=(px(8), 0))
        _, args_box = field(right, "Launch arguments (optional, such as --skip-launcher --play)", fields["args"])
        args_hint = ttk.Label(card, style="Meta.TLabel", wraplength=px(700), justify="left",
                              text="Play opens a web or Steam address, which can't take launch arguments from here. In Steam, "
                                   "right-click the game, choose Properties and set them under Launch options.")

        def args_state(*_):
            steam = is_address(fields["launcher"].get().strip())
            args_box.state(["disabled" if steam else "!disabled"])
            if steam:
                args_hint.pack(anchor="w", pady=(0, px(12)), before=rule)
            else:
                args_hint.pack_forget()
        rule = tk.Frame(card, bg=LINE, height=1)
        rule.pack(fill="x", pady=(px(4), px(14)))
        args_state()
        fields["launcher"].trace_add("write", args_state)

        row = ttk.Frame(card, style="Inner.TFrame")
        row.pack(fill="x", pady=(0, px(10)))
        ttk.Label(row, text="Where mods go", style="CardBold.TLabel").pack(side="left")
        styles = ttk.Frame(row, style="Inner.TFrame")
        styles.pack(side="right")
        mark = choice(styles, (("root", "Root folders (VODKA)"), ("bin", "Inside bin (Larp)")), style_of(),
                      lambda which: use_style(style_folders(expand(fields["game"].get()), which == "bin")))
        fields["plugins"].trace_add("write", lambda *_: mark(style_of()))
        left, right = pair(card)
        field(left, ".dll mods and file replacements", fields["dlls"])
        field(right, ".asi plugins", fields["plugins"])
        field(left, "Lua and Luau scripts", fields["scripts"])
        field(right, "Loader files like dinput8.dll", fields["loader"])
        ttk.Label(card, style="Meta.TLabel", wraplength=px(700), justify="left",
                  text="Use names inside the main folder, or full paths. A single . means the main folder "
                       "itself.").pack(anchor="w")

        def values():
            blank = {"plugins": "plugins", "scripts": "scripts", "dlls": "mods", "loader": "."}
            return {x: var.get().strip() or blank.get(x, "") for x, var in fields.items()}

        def changed():
            return name.get().strip() != engine.name or any(v != st[x] for x, v in values().items())

        def save(leaving=False):
            new = values()
            if busy["n"]:
                still_busy()
                return False
            if engine.settings.get("hunt") and any(new[x] != st[x] for x in ("game", "dlls", "plugins", "scripts", "loader")):
                still_busy()
                return False
            try:
                if new["game"] and not expand(new["game"]).is_dir():
                    raise AppError("That main folder doesn't exist.")
                if new["game"] and (other := library.owner(expand(new["game"]), key)):
                    raise AppError(f"{other} already uses that folder.")
                library.rename(key, name.get())
            except AppError as e:
                messagebox.showerror(APP, str(e), parent=root)
                return False
            fresh = new["game"] and new["game"] != st["game"]
            st.update(new, style_checked=True)
            engine.save()
            if new["launcher"]:
                library.guess_icon(key)
            name.set(engine.name)
            draw_icon()
            say(f"Saved the settings of {engine.name}.")
            if leaving:
                started.discard(key)    # asks about misplaced mods the next time it's shown
                return True
            offer_move()
            if fresh and not busy["n"] and messagebox.askyesno(
                    APP, "Look for mods you already have in this folder?", parent=root):
                scan()
            return True
        row = ttk.Frame(at["page"])     # under the part that scrolls, so Save is always there
        row.pack(side="bottom", fill="x", pady=(px(12), px(4)), before=at["page"].winfo_children()[0])
        ttk.Button(row, text="Save", style="Main.TButton", command=save).pack(side="right")
        drop = ttk.Button(row, text="Remove launcher", command=lambda: remove_launcher())
        drop.pack(side="left")
        ttk.Label(row, text="Takes it off this app. Your launcher and its files stay." if len(library.launchers) > 1 else
                  "This is your only launcher.", style="Muted.TLabel").pack(side="left", padx=px(12))
        drop.state(["!disabled" if len(library.launchers) > 1 else "disabled"])
        at.update(save=save, changed=changed)
        draw_tile(tile, key, 0, 0, px(36), True)

    def remove_launcher():
        if busy["n"]:
            still_busy()
            return
        name, key = engine.name, key_of(engine)
        if not messagebox.askokcancel(APP, f"Take {name} off this app?\n\nThe launcher and the mods in it stay as they are. "
                                           "If you add its folder again later, its mods and profiles come back.", parent=root):
            return
        try:
            library.remove(key)
        except AppError as e:
            messagebox.showinfo(APP, str(e), parent=root)
            return
        started.discard(key)
        at["save"] = None
        go_to(library.launchers[0]["id"])
        say(f"Removed {name}.")

    def add_launcher():
        if busy["n"]:
            still_busy()
            return
        if not settled() or not (folder := pick_root(root)):
            return
        try:
            key, back = library.add(folder)
        except AppError as e:
            messagebox.showinfo(APP, str(e), parent=root)
            return
        at["save"] = None
        library.guess_icon(key)
        forget_picture(key)
        if not back:
            started.add(key)
        go_to(key)
        if back:
            say(f"{engine.name} is back, with its mods and profiles.")
            return
        say(f"Added {engine.name}.")
        if messagebox.askyesno(APP, f"{engine.name} is added.\n\nLook for mods you already have in its folder?", parent=root):
            scan()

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
                      text="Saves a small file you can send to a friend. They open it in Tools, or drop it on the "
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
        if not path or still_busy() or folder_first():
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
        """Open the launcher, asking once which program it is. Returns whether it opened."""
        st = engine.settings
        if not st["launcher"]:
            found = find_launcher(engine)
            if found and messagebox.askyesno(APP, f"Is this your launcher?\n\n{found}\n\nPlay will open it from now on. "
                                                  "You can change it in Launcher settings.", parent=parent):
                st["launcher"] = found
            else:
                if not found:
                    messagebox.showinfo(APP, "Choose the program you start the game with. Play will open it from now on.",
                                        parent=parent)
                picked = pick_files(parent, "Choose your launcher", st["game"])
                if len(picked) != 1:
                    return False
                st["launcher"] = os.path.normpath(picked[0])
            engine.save()
            library.guess_icon(key_of(engine))
            forget_picture(key_of(engine))
            draw_rail()
        try:
            start_launcher(st["launcher"], st["args"])
            say(f"Opening {engine.name}...")
            return True
        except AppError as e:
            messagebox.showerror(APP, str(e), parent=parent)
            return False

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
        if open_launcher():
            if library.prefs["on_play"] == "minimize":
                root.iconify()
            elif library.prefs["on_play"] == "close":
                root.after(1000, close)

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
        if folder_first():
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

    def run_dialog(d, under=None):
        """Show a window and wait until it's closed. under is the button it belongs to."""
        d.update_idletasks()
        x = root.winfo_rootx() + (root.winfo_width() - d.winfo_reqwidth()) // 2
        y = root.winfo_rooty() + (root.winfo_height() - d.winfo_reqheight()) // 3
        if under:
            x = min(under.winfo_rootx(), root.winfo_rootx() + root.winfo_width() - d.winfo_reqwidth() - side_pad)
            y = under.winfo_rooty() + under.winfo_height() + px(8)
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
        key = key_of(engine)
        library.rename(key, library.free_name(launcher_name(chosen[0]), key))
        library.guess_icon(key)
        forget_picture(key)
        refresh()
        say(f"Using {chosen[0]}")
        if messagebox.askyesno(APP, "Look for mods you already have in this folder?", parent=root):
            scan()

    def token_dialog():
        d, f = dialog("GitHub token")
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

    def general_page(d, f):
        prefs = library.prefs

        def pick_one(parent, options, value, command):
            box = ttk.Combobox(parent, values=[text for _, text in options], state="readonly", font=font,
                               style="Card.TCombobox", width=22)
            box.current(next((i for i, (key, _) in enumerate(options) if key == value), 0))
            box.bind("<<ComboboxSelected>>", lambda e: (box.selection_clear(), command(options[box.current()][0])))
            box.pack()
        choice(boxed(f, "When I press Play", "What this app does once your launcher opens."),
               (("open", "Keep open"), ("minimize", "Minimize"), ("close", "Close")), prefs["on_play"],
               lambda key: library.set(on_play=key))
        pick_one(boxed(f, "Open on", "The launcher you see when the app starts."),
                 [("", "Last one I used"), *((x["id"], x["name"]) for x in library.launchers)], prefs["open_on"],
                 lambda key: library.set(open_on=key))
        pick_one(boxed(f, "Check for updates", "For your mods on every launcher, and for this app."),
                 (("half", "Every half hour"), ("day", "Once a day"), ("open", "When the app opens"), ("never", "Never")),
                 prefs["check_every"], lambda key: library.set(check_every=key))
        auto = tk.BooleanVar(f, prefs["auto_update"])

        def set_auto():
            library.set(auto_update=auto.get())
            update_quietly()
        ttk.Checkbutton(boxed(f, "Install mod updates automatically", "Off by default, because an update can break a mod that "
                              "works. You can still roll back. Mods that are off aren't updated."),
                        variable=auto, style="Switch.TCheckbutton", command=set_auto).pack()

        right = boxed(f, "Accent color", "Used for buttons, switches and the selected launcher.")
        now, n = prefs["accent"] or ACCENTS[0], px(30)
        dots = Board(right, bg=PANEL, height=n, width=(n + px(6)) * (len(ACCENTS) + (now not in ACCENTS)))
        dots.c.pack(side="left", padx=(0, px(8)))

        def use(color):
            library.set(accent="" if color == ACCENTS[0] else color)
            set_tone(color)
            for paint in painters:
                paint()
            show_settings("General")
        for i, color in enumerate(ACCENTS + ((now,) if now not in ACCENTS else ())):
            x = i * (n + px(6))
            if color == now:
                dots.c.create_image(x, 0, image=pill(n, n, n / 2, "#ffffff"), anchor="nw")
                dots.c.create_image(x + px(2), px(2), image=pill(n - 2 * px(2), n - 2 * px(2), n / 2 - px(2), PANEL), anchor="nw")
            dots.c.create_image(x + px(4), px(4), image=pill(n - 2 * px(4), n - 2 * px(4), n / 2 - px(4), color), anchor="nw")
            dots.spot((x, 0, x + n, n), lambda color=color: use(color))

        def custom():
            if picked := colorchooser.askcolor(now, parent=root, title="Accent color")[1]:
                use(picked.lower())
        ttk.Button(right, text="Custom", style="Card.TButton", command=custom).pack(side="left")

        about = tk.StringVar()

        def tell():
            about.set("Rejected by GitHub, add a new one" if TOKEN["rejected"] else "Saved on this PC"
                      if TOKEN["saved"] else "Using GITHUB_TOKEN from your system" if github_token()
                      else "Not set")
        right = boxed(f, "GitHub token", "Optional. Lets the app check more mods each hour.")
        ttk.Label(right, textvariable=about, style="Meta.TLabel").pack(side="left", padx=(0, px(12)))
        ttk.Button(right, text="Change", style="Card.TButton", command=lambda: (token_dialog(), tell())).pack(side="left")
        tell()

        if not WINDOWS:
            menu_text = tk.StringVar()

            def tell_menu():
                menu_text.set("Remove" if menu_target() == str(PROGRAM) else "Add")

            def change_menu():
                try:
                    (remove_from_menu if menu_target() == str(PROGRAM) else add_to_menu)()
                except AppError as e:
                    messagebox.showerror(APP, str(e), parent=root)
                tell_menu()
            ttk.Button(boxed(f, "App menu", "Lets you open and pin this app like your other apps."),
                       textvariable=menu_text, style="Card.TButton", command=change_menu).pack()
            tell_menu()

    def help_page(d, f):
        wide = int(560 * k)

        def box(height):
            t = tk.Text(f, height=height, bg=FIELD, fg=TEXT, font=font, wrap="word", relief="flat", bd=0,
                        padx=px(10), pady=px(8), insertbackground=TEXT, selectbackground=SEL, undo=True,
                        highlightthickness=1, highlightbackground=LINE, highlightcolor="#8f7fc4")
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
        look.configure(command=lambda: with_report(lambda report: log_dialog(report["text"])))

        tk.Frame(f, bg=LINE, height=1).pack(fill="x", pady=(px(10), px(16)))
        ttk.Label(f, text="Request a feature", style="Title.TLabel").pack(anchor="w")
        ttk.Label(f, text="What would you like the app to do?").pack(anchor="w", pady=(6, 0))
        idea = box(3)
        row = ttk.Frame(f)
        row.pack(fill="x", pady=(10, 0))
        ttk.Button(row, text="Request on GitHub", command=lambda: open_long_url(
            engine, feature_url(engine, idea.get("1.0", "end")))).pack(side="left")

    def log_dialog(text):
        d, f = dialog("Log")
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
        ttk.Button(row, text="Open on GitHub", command=lambda: open_outside("https://github.com/" + HOME_REPO)).pack(
            side="right")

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

    def close():
        if busy["n"] and not messagebox.askokcancel(APP, "Still working. Close anyway?", parent=root) or not settled():
            return
        root.destroy()
        pool.shutdown(wait=True, cancel_futures=True)
    root.protocol("WM_DELETE_WINDOW", close)
    root.bind("<FocusIn>", look_again)

    start_log(engine)
    for e in library.engines.values():
        for leftover in e.data.glob("work-*"):
            shutil.rmtree(leftover, ignore_errors=True)
    if not WINDOWS and (target := menu_target()) and not os.path.exists(target):
        try:
            add_to_menu()       # the app was moved or renamed, so point the entry at it again
        except AppError:
            pass
    show_tab("Mods")
    dark_title(root)
    root.deiconify()
    root.after(80, pump)
    every = library.prefs["check_every"]
    due = every in ("half", "open") or every == "day" and time.time() - library.prefs["checked"] >= CHECK_EVERY["day"]

    def begin():
        look_in()
        if due:
            check_all(lambda: look_over([e for e in library.engines.values() if e is not engine]))
        if engine.settings.get("hunt"):
            hunt_dialog()
    root.after(*(300, begin) if engine.settings["game"] else (100, first_run))
    if due:
        checked["at"] = time.time()
        root.after(600, check_app)
    root.after(60_000, every_minute)
    root.after(5000, clear_old_updates)
    allow_drops()
    root.mainloop()


if __name__ == "__main__":
    if sys.version_info < (3, 9):
        sys.exit("Python 3.9 or newer is needed.")
    run_gui(Library())
