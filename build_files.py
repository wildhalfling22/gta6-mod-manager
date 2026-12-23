"""Makes the files the build scripts need: python build_files.py FOLDER

Writes icon.png (Linux), icon.ico and version.txt (Windows) into FOLDER, and downloads 7-Zip into
FOLDER/7zip so the app can open .7z and .rar files.
"""
import hashlib
import platform
import runpy
import shutil
import struct
import subprocess
import sys
import tarfile
import urllib.request
from pathlib import Path

app = runpy.run_path(str(Path(__file__).with_name("gta6_mod_manager.pyw")), run_name="build")
out = Path(sys.argv[1])
out.mkdir(parents=True, exist_ok=True)

SIZES = (16, 24, 32, 48, 64, 128, 256)
images = [app["icon_png"](n) for n in SIZES]
(out / "icon.png").write_bytes(images[-1])

# An .ico is a small table of sizes followed by the PNGs themselves. A size of 0 means 256.
ico, at = struct.pack("<HHH", 0, 1, len(SIZES)), 6 + 16 * len(SIZES)
for n, image in zip(SIZES, images):
    ico += struct.pack("<BBBBHHII", n % 256, n % 256, 0, 0, 1, 32, len(image), at)
    at += len(image)
(out / "icon.ico").write_bytes(ico + b"".join(images))

numbers = tuple(([int(x) for x in app["VERSION"].split(".")] + [0] * 4)[:4])
(out / "version.txt").write_text(f"""VSVersionInfo(
  ffi=FixedFileInfo(filevers={numbers}, prodvers={numbers}),
  kids=[
    StringFileInfo([StringTable("040904B0", [
      StringStruct("FileDescription", {app["APP"]!r}),
      StringStruct("ProductName", {app["APP"]!r}),
      StringStruct("FileVersion", {app["VERSION"]!r}),
      StringStruct("ProductVersion", {app["VERSION"]!r}),
      StringStruct("OriginalFilename", "GTA6ModManager.exe")])]),
    VarFileInfo([VarStruct("Translation", [1033, 1200])])
  ]
)
""", "utf-8")

# 7-Zip, from its author's GitHub page. The checksums make sure it's exactly the version that was tested.
SEVEN_ZIP = "https://github.com/ip7z/7zip/releases/download/26.06/"
SUMS = {
    "7z2606-linux-x64.tar.xz": "2b539cf067b2ad48e1baa5093dbaa8818b73542d1222a0ffde9dc5f2922ea62e",
    "7z2606-x64.exe": "9b697f65ecc2d9b0152f5ee96d72dde522a7827690349d9307935dacf40f42ec",
    "7zr.exe": "e80db2dad715a6c5adabe292d31ed54e11f4e9b99ca349827b50573b175891bc",
}


def fetch(name):
    file = out / name
    if not file.is_file() or hashlib.sha256(file.read_bytes()).hexdigest() != SUMS[name]:
        with urllib.request.urlopen(SEVEN_ZIP + name, timeout=60) as r:
            file.write_bytes(r.read())
    if hashlib.sha256(file.read_bytes()).hexdigest() != SUMS[name]:
        sys.exit(f"{name} isn't the file that was expected, so the build was stopped.")
    return file


if platform.machine().lower() not in ("amd64", "x86_64"):
    sys.exit("This builds on 64-bit Intel and AMD PCs only.")
box = out / "7zip"
shutil.rmtree(box, ignore_errors=True)
box.mkdir()
if sys.platform == "win32":
    # The installer is itself a 7-Zip file, which the small 7zr.exe can open.
    subprocess.run([fetch("7zr.exe"), "e", "-y", f"-o{box}", fetch("7z2606-x64.exe"),
                    "7z.exe", "7z.dll", "License.txt"], check=True, stdout=subprocess.DEVNULL)
else:
    with tarfile.open(fetch("7z2606-linux-x64.tar.xz")) as t:
        for name in ("7zzs", "License.txt"):
            with t.extractfile(name) as src, open(box / name, "wb") as dest:
                shutil.copyfileobj(src, dest)
    (box / "7zzs").chmod(0o755)
