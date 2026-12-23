"""Makes the files the build scripts need: python build_files.py FOLDER

Writes icon.png (Linux), icon.ico and version.txt (Windows) into FOLDER.
"""
import runpy
import struct
import sys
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
