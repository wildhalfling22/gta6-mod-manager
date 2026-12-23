"""Prints the notes for a release: python release_notes.py 0.10.0

They come from that version's section in CHANGELOG.md, followed by what each download is for.
"""
import re
import sys
from pathlib import Path

DOWNLOADS = """## Downloads

| File | For |
|---|---|
| `GTA6ModManager.exe` | Windows. Nothing to install, just double-click it. |
| `GTA6ModManager-x86_64.AppImage` | Linux. Make it executable and open it. |
| `GTA6ModManager-linux.tar.gz` | Linux, if your system can't open AppImages. Extract it and run `GTA6ModManager` inside. |

The `.exe` isn't signed, so Windows may warn you the first time. Choose **More info > Run anyway**.
"""

version = sys.argv[1]
text = Path(__file__).with_name("CHANGELOG.md").read_text("utf-8")
found = re.search(rf"^## {re.escape(version)}[ \t]*\n(.*?)(?=^## |\Z)", text, re.M | re.S)
if not found or not found[1].strip():
    sys.exit(f"CHANGELOG.md has no notes for {version}. Add a \"## {version}\" section first.")
sys.stdout.reconfigure(encoding="utf-8")
print(f"## What's new\n\n{found[1].strip()}\n\n{DOWNLOADS}", end="")
