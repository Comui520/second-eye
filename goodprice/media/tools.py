"""Pinned, application-local media tools shared by runtime and release builds."""
import argparse
import hashlib
import json
import os
import platform
import re
import shutil
import stat
import subprocess
import tarfile
import tempfile
import threading
import zipfile
from pathlib import Path, PurePosixPath

import httpx

MAX_DOWNLOAD = 256 * 1024**2
MAX_UNPACKED = 1024**3
_INSTALL_LOCK = threading.Lock()


class MediaToolsError(RuntimeError):
    pass


def platform_key(system=None, machine=None):
    system = (system or platform.system()).lower()
    machine = (machine or platform.machine()).lower()
    system = {"darwin": "macos"}.get(system, system)
    machine = {"amd64": "x86_64", "x64": "x86_64", "aarch64": "arm64"}.get(machine, machine)
    if system not in {"windows", "linux", "macos"} or machine not in {"x86_64", "arm64"}:
        raise MediaToolsError("不支持当前系统或架构的自动下载，请自行安装 FFmpeg/ffprobe")
    return f"{system}-{machine}"


def source_profile(key=None):
    sources = json.loads(Path(__file__).with_name("tool_sources.json").read_text(encoding="utf-8"))
    return sources[key or platform_key()]


def _hash(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _relative(name):
    path = PurePosixPath(name)
    if path.is_absolute() or "\\" in name or ":" in name or ".." in path.parts:
        raise MediaToolsError("工具包包含不安全的文件路径")
    return path


def _cancelled(cancel):
    if cancel is not None and cancel.is_set():
        raise MediaToolsError("工具下载已取消")


def _emit(progress, **values):
    if progress:
        progress(**values)


def _download(artifact, cache, client_factory, proxy, progress, cancel):
    digest = artifact["sha256"]
    if not re.fullmatch(r"[0-9a-f]{64}", digest) or not artifact["url"].startswith("https://"):
        raise MediaToolsError("工具下载清单缺少可信版本或校验值")
    cached = cache / digest
    if cached.is_file() and _hash(cached) == digest:
        return cached
    for attempt in range(2):
        _cancelled(cancel)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(dir=cache, suffix=".part", delete=False) as output:
                temporary = Path(output.name)
                with client_factory(proxy=proxy or None, follow_redirects=True,
                        timeout=httpx.Timeout(30, read=60)) as client:
                    with client.stream("GET", artifact["url"]) as response:
                        response.raise_for_status()
                        total = int(response.headers.get("content-length", "0"))
                        if total > MAX_DOWNLOAD:
                            raise MediaToolsError("工具包超过下载大小上限")
                        received = 0
                        for chunk in response.iter_bytes(1024**2):
                            _cancelled(cancel)
                            received += len(chunk)
                            if received > MAX_DOWNLOAD:
                                raise MediaToolsError("工具包超过下载大小上限")
                            output.write(chunk)
                            _emit(progress, phase="downloading", downloaded_bytes=received, total_bytes=total)
            if _hash(temporary) != digest:
                raise MediaToolsError("FFmpeg 下载校验失败，未安装，请重试")
            temporary.replace(cached)
            return cached
        except httpx.HTTPError:
            if attempt == 1:
                raise MediaToolsError("工具下载失败，请检查网络或代理后重试") from None
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
    raise MediaToolsError("工具下载失败")  # pragma: no cover


def _selected(name, index):
    path = _relative(name)
    filename = path.name
    if filename.lower() in {"ffmpeg", "ffprobe", "ffmpeg.exe", "ffprobe.exe"} or filename.lower().endswith(".dll"):
        return Path("bin") / filename
    if filename.upper().startswith(("LICENSE", "COPYING")) or filename.lower().startswith("readme"):
        return Path("notices") / str(index) / filename
    return None


def _extract(archive, format_name, staging, index, cancel):
    total, seen = 0, set()

    def copy(name, size, stream, symlink=False):
        nonlocal total
        _cancelled(cancel)
        relative = _selected(name, index)
        total += size
        if total > MAX_UNPACKED:
            raise MediaToolsError("工具包解压大小超过上限")
        if relative is None:
            return
        if symlink or str(relative).casefold() in seen or (staging / relative).exists():
            raise MediaToolsError("工具包包含重复或不安全的文件路径")
        seen.add(str(relative).casefold())
        target = staging / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        with stream() as source, target.open("wb") as output:
            shutil.copyfileobj(source, output, 1024**2)
        if relative.parts[0] == "bin":
            target.chmod(0o755)

    try:
        if format_name == "zip":
            with zipfile.ZipFile(archive) as bundle:
                for info in bundle.infolist():
                    _relative(info.filename)
                    if not info.is_dir():
                        copy(info.filename, info.file_size, lambda info=info: bundle.open(info),
                             stat.S_ISLNK(info.external_attr >> 16))
        elif format_name == "tar.xz":
            with tarfile.open(archive, "r:xz") as bundle:
                for info in bundle:
                    _relative(info.name)
                    if info.isfile():
                        copy(info.name, info.size, lambda info=info: bundle.extractfile(info))
                    elif _selected(info.name, index) is not None and not info.isdir():
                        raise MediaToolsError("工具包包含不安全的文件路径")
        else:
            raise MediaToolsError("不支持的工具包格式")
    except (zipfile.BadZipFile, tarfile.TarError, EOFError):
        raise MediaToolsError("工具包损坏，请重新下载") from None


def _installed(destination, profile):
    try:
        record = json.loads((destination / "installed.json").read_text(encoding="utf-8"))
        if record["artifacts"] != [a["sha256"] for a in profile["artifacts"]] or not record["files"]:
            return False
        for name, digest in record["files"].items():
            relative = _relative(name)
            path = destination / Path(*relative.parts)
            if path.is_symlink() or not path.is_file() or _hash(path) != digest:
                return False
        return _complete_pair(destination / "bin", executable=platform.system() != "Windows")
    except (OSError, ValueError, KeyError, TypeError, MediaToolsError):
        return False


def _complete_pair(directory, executable=False):
    return all(any((directory / (name + suffix)).is_file() and
                   (not executable or os.access(directory / (name + suffix), os.X_OK)) for suffix in ("", ".exe"))
               for name in ("ffmpeg", "ffprobe"))


def validate_tools(directory=None):
    for name in ("ffmpeg", "ffprobe"):
        binary = (next((directory / (name + suffix) for suffix in ("", ".exe")
                       if (directory / (name + suffix)).is_file()), None)
                  if directory is not None else shutil.which(name))
        if binary is None:
            raise MediaToolsError("工具包缺少 ffmpeg 或 ffprobe")
        try:
            subprocess.run([str(binary), "-version"], check=True, timeout=15,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
        except (OSError, subprocess.SubprocessError):
            raise MediaToolsError("视频工具无法运行，请检查系统版本、架构或应用运行权限") from None


def installation_valid(destination, profile=None):
    return _installed(Path(destination), profile or source_profile())


def install_tools(destination, cache_dir, *, profile=None, client_factory=None, proxy="", progress=None, cancel=None, validator=None):
    profile = profile or source_profile()
    client_factory = client_factory or httpx.Client
    destination, cache_dir = Path(destination), Path(cache_dir)
    if destination.is_symlink() or destination.resolve() == destination.resolve().parent:
        raise MediaToolsError("工具安装目录无效")
    destination, cache_dir = destination.resolve(), cache_dir.resolve()
    with _INSTALL_LOCK:
        if _installed(destination, profile):
            if validator:
                validator(destination / "bin")
            return destination / "bin"
        if destination.exists() and any(destination.iterdir()) and not (destination / "installed.json").is_file():
            raise MediaToolsError("已有自定义工具目录，未覆盖；请使用其他安装目录")
        destination.parent.mkdir(parents=True, exist_ok=True)
        cache_dir.mkdir(parents=True, exist_ok=True)
        archives = [_download(a, cache_dir, client_factory, proxy, progress, cancel) for a in profile["artifacts"]]
        with tempfile.TemporaryDirectory(prefix=".media-tools-", dir=destination.parent) as folder:
            staging, previous = Path(folder) / "new", Path(folder) / "previous"
            staging.mkdir()
            _emit(progress, phase="installing")
            for index, (artifact, archive) in enumerate(zip(profile["artifacts"], archives, strict=True)):
                _extract(archive, artifact["format"], staging, index, cancel)
            if not _complete_pair(staging / "bin"):
                raise MediaToolsError("工具包缺少 ffmpeg 或 ffprobe，保留现有安装")
            license_root = Path(__file__).with_name("licenses")
            if license_root.is_dir():
                shutil.copytree(license_root, staging / "notices" / "ffmpeg", dirs_exist_ok=True)
            notice = ["FFmpeg media tools", f"Version: {profile['version']}",
                "FFmpeg is a separate upstream project; its notices and license terms apply.",
                f"License: {profile.get('license', 'see upstream notices')}",
                f"Source: {profile.get('source_url', 'https://ffmpeg.org/')}",
                f"Build information: {profile.get('build_source_url', profile.get('source_url', ''))}"]
            notice.extend(a["url"] for a in profile["artifacts"])
            (staging / "SOURCES.txt").write_text("\n".join(notice) + "\n", encoding="utf-8")
            files = {p.relative_to(staging).as_posix(): _hash(p) for p in staging.rglob("*") if p.is_file()}
            (staging / "installed.json").write_text(json.dumps({"version": profile["version"],
                "artifacts": [a["sha256"] for a in profile["artifacts"]], "files": files}, indent=2), encoding="utf-8")
            _cancelled(cancel)
            if validator:
                validator(staging / "bin")
            _cancelled(cancel)
            # Both resolved targets are direct children of the explicitly selected parent.
            if not Path(folder).resolve().is_relative_to(destination.parent) or destination == destination.parent:
                raise MediaToolsError("工具安装目录无效")
            if destination.exists():
                destination.rename(previous)
            try:
                staging.rename(destination)
            except OSError:
                if previous.exists():
                    previous.rename(destination)
                raise
        return destination / "bin"


def activate_tools(data_root):
    directory = Path(data_root) / "media-tools" / "bin"
    paths = os.environ.get("PATH", "").split(os.pathsep)
    managed = (directory.parent / "installed.json").is_file()
    valid = not managed or installation_valid(directory.parent)
    if managed and not valid:
        paths = [p for p in paths if p and Path(p).resolve() != directory.resolve()]
        os.environ["PATH"] = os.pathsep.join(paths)
    if valid and _complete_pair(directory):
        os.environ["PATH"] = os.pathsep.join(dict.fromkeys([str(directory.resolve()), *paths]))
    return bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


def main():
    parser = argparse.ArgumentParser(description="Download verified FFmpeg/ffprobe into an application-local directory")
    parser.add_argument("--destination", type=Path, required=True)
    parser.add_argument("--cache", type=Path)
    parser.add_argument("--platform", choices=[f"{s}-{a}" for s in ("windows", "linux", "macos") for a in ("x86_64", "arm64")])
    parser.add_argument("--proxy", default="")
    args = parser.parse_args()
    try:
        native = platform_key()
        path = install_tools(args.destination, args.cache or args.destination.parent / "media-downloads",
            profile=source_profile(args.platform or native), proxy=args.proxy,
            validator=validate_tools if (args.platform or native) == native else None)
    except (MediaToolsError, OSError) as exc:
        parser.exit(1, f"FFmpeg installation failed: {exc}\n")
    print(path)


if __name__ == "__main__":
    main()
