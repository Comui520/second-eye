import hashlib
import io
import json
import zipfile

import httpx
import pytest

from goodprice.media import tools


def archive(files):
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as bundle:
        for name, value in files.items():
            bundle.writestr(name, value)
    return output.getvalue()


def source(data):
    return {"version": "fixture", "artifacts": [{"url": "https://downloads.example/tools.zip",
        "sha256": hashlib.sha256(data).hexdigest(), "format": "zip"}], "source_url": "https://source.example/fixture"}


def fixture_zip():
    return archive({"release/bin/ffmpeg.exe": b"ffmpeg", "release/bin/ffprobe.exe": b"ffprobe",
        "release/bin/avcodec.dll": b"library", "release/LICENSE.txt": b"license text"})


def installer(tmp_path, data, *, profile=None, progress=None):
    requests = []

    def respond(request):
        requests.append(request.url)
        return httpx.Response(200, content=data)

    def factory(**kwargs):
        return httpx.Client(transport=httpx.MockTransport(respond), **kwargs)
    destination = tmp_path / "app" / "media-tools"
    path = tools.install_tools(destination, tmp_path / "cache", profile=profile or source(data),
        client_factory=factory, progress=progress)
    return destination, path, requests


@pytest.mark.parametrize("system, machine, expected", [
    ("Windows", "AMD64", "windows-x86_64"), ("Windows", "ARM64", "windows-arm64"),
    ("Linux", "x86_64", "linux-x86_64"), ("Linux", "aarch64", "linux-arm64"),
    ("Darwin", "x86_64", "macos-x86_64"), ("Darwin", "arm64", "macos-arm64"),
])
def test_platform_selection_is_explicit(system, machine, expected):
    assert tools.platform_key(system, machine) == expected


def test_unsupported_platform_does_not_guess_binary_architecture():
    with pytest.raises(tools.MediaToolsError, match="不支持"):
        tools.platform_key("Linux", "mips64")


def test_install_keeps_both_tools_libraries_and_upstream_license(tmp_path):
    updates = []
    destination, path, requests = installer(tmp_path, fixture_zip(), progress=lambda **values: updates.append(values))
    assert path == destination / "bin"
    assert (path / "ffmpeg.exe").read_bytes() == b"ffmpeg"
    assert (path / "ffprobe.exe").read_bytes() == b"ffprobe"
    assert (path / "avcodec.dll").read_bytes() == b"library"
    assert any(p.read_text() == "license text" for p in (destination / "notices").rglob("LICENSE.txt"))
    assert "https://source.example/fixture" in (destination / "SOURCES.txt").read_text()
    assert len(requests) == 1 and updates


def test_valid_install_reuses_files_without_network(tmp_path):
    data = fixture_zip()
    destination, _, _ = installer(tmp_path, data)

    def deny(**kwargs):
        raise AssertionError("unnecessary download")

    assert tools.install_tools(destination, tmp_path / "cache", profile=source(data), client_factory=deny) == destination / "bin"


def test_corrupt_install_is_repaired_from_verified_cache(tmp_path):
    data = fixture_zip()
    destination, path, _ = installer(tmp_path, data)
    (path / "ffprobe.exe").write_bytes(b"corrupt")

    def deny(**kwargs):
        raise AssertionError("cached archive should be reused")

    tools.install_tools(destination, tmp_path / "cache", profile=source(data), client_factory=deny)
    assert (path / "ffprobe.exe").read_bytes() == b"ffprobe"


def test_hash_failure_never_installs_downloaded_code(tmp_path):
    expected = source(fixture_zip())
    with pytest.raises(tools.MediaToolsError, match="校验"):
        installer(tmp_path, b"wrong response", profile=expected)
    assert not (tmp_path / "app" / "media-tools").exists()


@pytest.mark.parametrize("name", ["release/../escape.exe", "/tmp/escape.exe", "release/C:/escape.exe", "release\\..\\escape.exe"])
def test_archive_paths_cannot_escape_staging_directory(tmp_path, name):
    data = archive({"release/bin/ffmpeg.exe": b"one", "release/bin/ffprobe.exe": b"two", name: b"escape"})
    with pytest.raises(tools.MediaToolsError, match="路径"):
        installer(tmp_path, data)
    assert not (tmp_path / "escape.exe").exists()


def test_incomplete_package_preserves_previous_working_install(tmp_path):
    destination, path, _ = installer(tmp_path, fixture_zip())
    bad = archive({"release/bin/ffmpeg.exe": b"new", "release/LICENSE.txt": b"notice"})
    with pytest.raises(tools.MediaToolsError, match="ffprobe"):
        installer(tmp_path, bad)
    assert (path / "ffmpeg.exe").read_bytes() == b"ffmpeg"
    assert (path / "ffprobe.exe").read_bytes() == b"ffprobe"
    assert json.loads((destination / "installed.json").read_text())["version"] == "fixture"


def test_installer_refuses_to_replace_unmanaged_directory(tmp_path):
    destination = tmp_path / "app" / "media-tools"
    destination.mkdir(parents=True)
    (destination / "keep.txt").write_text("user data")
    with pytest.raises(tools.MediaToolsError, match="已有"):
        installer(tmp_path, fixture_zip())
    assert (destination / "keep.txt").read_text() == "user data"


def test_posix_managed_validity_checks_executable_permission(tmp_path, monkeypatch):
    from pathlib import Path

    data = fixture_zip()
    destination, path, _ = installer(tmp_path, data)
    original_access = tools.os.access
    with monkeypatch.context() as patcher:
        patcher.setattr(tools.platform, "system", lambda: "Linux")
        patcher.setattr(tools.os, "access", lambda filename, mode: False if Path(filename) == path / "ffprobe.exe" else original_access(filename, mode))
        assert tools.installation_valid(destination, profile=source(data)) is False
    if tools.os.name != "nt":
        (path / "ffprobe.exe").chmod(0o644)
        assert not tools.installation_valid(destination, profile=source(data))
        tools.install_tools(destination, tmp_path / "cache", profile=source(data))
        assert tools.installation_valid(destination, profile=source(data))


def test_incompatible_staged_upgrade_preserves_previous_tools(tmp_path):
    destination, path, _ = installer(tmp_path, fixture_zip())
    replacement = archive({"next/bin/ffmpeg.exe": b"incompatible", "next/bin/ffprobe.exe": b"incompatible"})

    def client(**kwargs):
        return httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, content=replacement)), **kwargs)

    def reject(staging):
        assert staging != path
        assert (staging / "ffmpeg.exe").read_bytes() == b"incompatible"
        raise tools.MediaToolsError("新工具无法运行")

    with pytest.raises(tools.MediaToolsError, match="无法运行"):
        tools.install_tools(destination, tmp_path / "cache", profile=source(replacement), client_factory=client, validator=reject)
    assert (path / "ffmpeg.exe").read_bytes() == b"ffmpeg"
    assert (path / "ffprobe.exe").read_bytes() == b"ffprobe"
