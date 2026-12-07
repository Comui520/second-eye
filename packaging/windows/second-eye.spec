# Build with scripts/build-windows.ps1 so browser and media paths are explicit.
import os
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, collect_submodules, copy_metadata

root = Path(SPECPATH).parent.parent
browser_root = Path(os.environ["SECOND_EYE_BROWSER_ROOT"]).resolve()
media_root = os.environ.get("SECOND_EYE_MEDIA_TOOLS_ROOT")
if not media_root:
    raise RuntimeError("Media tools are required; use scripts/build-windows.ps1 to prepare the pinned bundle")
browser_folders = sorted(browser_root.glob("chromium-*"))
if not browser_folders or not all(folder.is_dir() for folder in browser_folders):
    raise RuntimeError("BrowserRoot must contain the installed Playwright chromium-* directory")

datas = collect_data_files("goodprice") + copy_metadata("good-price")
datas += [(str(folder), "browser/" + folder.name) for folder in browser_folders]
datas += [(str(root / "LICENSE"), ".")]
if media_root:
    media_root = Path(media_root).resolve()
    for tool in ("ffmpeg.exe", "ffprobe.exe"):
        if not (media_root / "bin" / tool).is_file():
            raise RuntimeError(f"MediaToolsRoot/bin/{tool} is missing")
    datas.append((str(media_root), "media-tools"))
# Playwright's bundled hook collects its Node driver. Browser bytes are supplied
# separately above to keep its cache out of the writable user-data directory.
hiddenimports = [
    "uvicorn.loops.asyncio", "uvicorn.protocols.http.h11_impl", "uvicorn.lifespan.on",
    "sqlalchemy.dialects.sqlite",
]
hiddenimports += collect_submodules("typesafe_sdk")
datas += copy_metadata("typesafe-sdk")

analysis = Analysis(
    [str(root / "packaging" / "windows" / "entrypoint.py")],
    pathex=[str(root)], binaries=[], datas=datas, hiddenimports=hiddenimports,
    hookspath=[], runtime_hooks=[], excludes=["pytest", "ruff"],
    noarchive=False,
)
archive = PYZ(analysis.pure)
executable = EXE(
    archive, analysis.scripts, [], exclude_binaries=True,
    name="SecondEye", debug=False, bootloader_ignore_signals=False,
    strip=False, upx=False, console=False, disable_windowed_traceback=False,
)
collection = COLLECT(executable, analysis.binaries, analysis.datas,
                     strip=False, upx=False, name="SecondEye")
