"""Makes clip-cutter.zip, the file people download from the site."""
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
FILES = ["start.bat", "launch.ps1", "server.py", "index.html", "requirements.txt", "README.md"]

with zipfile.ZipFile(ROOT / "clip-cutter.zip", "w", zipfile.ZIP_DEFLATED) as archive:
    for name in FILES:
        archive.write(ROOT / name, f"clip-cutter/{name}")
print("Made clip-cutter.zip")
