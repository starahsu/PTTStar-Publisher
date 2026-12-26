"""Shared local-stage / independent Publisher platform index contract."""
import hashlib
import stat
import re
import zipfile
from pathlib import Path

INDEX_NAME = "release-artifacts.json"
PLATFORMS = {
    "windows-x64": ("zip",),
    "macos-arm64": ("zip", "dmg"),
    "macos-x64": ("zip", "dmg"),
    "linux-x64": ("tar.gz", "zip"),
    "linux-arm64": ("tar.gz", "zip"),
}


WEBSITE_FILES = ("index.html", "download.html")
WEBSITE_PURGE_URLS = ("https://ptt-star.com/", "https://ptt-star.com/index.html",
                      "https://ptt-star.com/download.html")


# Exact Windows product payload shipped in 4.1.0 Beta 4. The executable's
# directory now also holds the user's profile; never infer release files from
# extensions or publish an arbitrary new name. Update this list explicitly
# when a product dependency is intentionally added.
WINDOWS_QT_CANONICAL_FILES = (
    "PTTStar.exe", "ThirdPartyNotices.txt", "b2u2.bin", "u2b2.bin",
    "libcurl.dll", "LIBEAY32.dll", "ssh.dll", "zlib1.dll",
    "MSVCP140.dll", "MSVCP140_1.dll", "MSVCP140_2.dll", "VCRUNTIME140.dll", "VCRUNTIME140_1.dll",
    "Qt6Core.dll", "Qt6Gui.dll", "Qt6Network.dll", "Qt6OpenGL.dll", "Qt6OpenGLWidgets.dll", "Qt6Widgets.dll",
    "data/geoname_translation.txt", "data/geo_ip.bin", "data/proxy_ip.bin",
    "data/PushUpdated.wav", "data/taiwan_ip_detail.txt", "data/vpn_ip.bin",
    "imageformats/qgif.dll", "imageformats/qico.dll", "imageformats/qjpeg.dll", "imageformats/qwebp.dll",
    "platforms/qwindows.dll", "styles/qmodernwindowsstyle.dll",
    "Qt6WebSockets.dll", "tls/qschannelbackend.dll",
)
WINDOWS_QT_RELEASE_FILES = frozenset(p.casefold() for p in WINDOWS_QT_CANONICAL_FILES)
WINDOWS_V2_BASE_FIXED_FILES = frozenset(("PTTStarUpdate.exe", "libsodium-LICENSE.txt"))
WINDOWS_QT_RELEASE_DIRS = frozenset(p.split("/")[0] for p in WINDOWS_QT_RELEASE_FILES if "/" in p)
WINDOWS_QT_RETIRED_FILES = frozenset({"dwebp.exe", "webpmux.exe",
    "cpprest_2_10.dll", "boost_system-vc141-mt-x64-1_68.dll",
    "boost_date_time-vc141-mt-x64-1_68.dll", "ssleay32.dll"})


def validate_windows_manifest_path(path, version, *, previous_manifest=False, bridge=False):
    key = path.casefold()
    if key in WINDOWS_QT_RELEASE_FILES:
        return
    # The one-time V1 bridge can add only these two fixed base files.
    # Installed V2 state is deliberately not a V1 scatter object.
    if bridge and path in WINDOWS_V2_BASE_FIXED_FILES and version != "DELETED":
        return
    # Retain historical deletion records. An earlier remote
    # manifest may still list those binaries as active; the existing explicit
    # removal confirmation applies before converting them to tombstones.
    if key in WINDOWS_QT_RETIRED_FILES and (version == "DELETED" or previous_manifest):
        return
    raise ValueError(f"Unapproved Windows release path: {path}")


def iter_windows_release_files(release_dir):
    """Inspect only approved root files and approved subdirectories."""
    root = Path(release_dir).resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"Release directory not found: {root}")

    def check_entry(path):
        info = path.lstat()
        # Both symbolic links and Windows junction/reparse entries can point
        # at private data within the release directory, so reject them too.
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError(f"Release path must not be a link: {path.relative_to(root)}")
        return info

    def maybe_file(path):
        rel = path.relative_to(root).as_posix()
        if rel.casefold() in WINDOWS_QT_RELEASE_FILES:
            info = check_entry(path)
            if not stat.S_ISREG(info.st_mode):
                raise ValueError(f"Release path is not a regular file: {rel}")
            yield path, rel, info.st_size

    for entry in root.iterdir():
        if entry.name.casefold() in WINDOWS_QT_RELEASE_DIRS:
            if not stat.S_ISDIR(check_entry(entry).st_mode):
                raise ValueError(f"Release path is not a directory: {entry.name}")
            for path in entry.iterdir():
                yield from maybe_file(path)
        else:
            yield from maybe_file(entry)


def _digest(path):
    sha = hashlib.sha256()
    with Path(path).open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            sha.update(chunk)
    return sha.hexdigest()


def artifact_metadata(platform, version, commit, path):
    path = Path(path)
    return {"platform": platform, "version": version, "commit": commit,
            "filename": path.name, "size": path.stat().st_size,
            "sha256": _digest(path), "format": "tar.gz" if path.name.endswith(".tar.gz")
            else path.suffix[1:]}


def validate_index(index, tag, version, fv, commit, *, allow_dry_run=False,
                   require_windows=True):
    if (not isinstance(index, dict) or index.get("schemaVersion") != 1
            or index.get("tag") != tag or index.get("version") != version
            or index.get("commit") != commit or not re.fullmatch(r"[0-9a-f]{40}", commit)
            or type(index.get("dryRun")) is not bool
            or (index["dryRun"] and not allow_dry_run)):
        raise ValueError("Invalid platform index identity")
    entries = index.get("artifacts")
    if not isinstance(entries, list) or not entries:
        raise ValueError("Missing platform artifacts")
    seen = set()
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError("Invalid artifact entry")
        platform, fmt = entry.get("platform"), entry.get("format")
        if (platform not in PLATFORMS or fmt not in PLATFORMS[platform]
                or platform in seen or entry.get("version") != version
                or entry.get("commit") != commit
                or type(entry.get("size")) is not int or entry["size"] <= 0
                or not re.fullmatch(r"[0-9a-f]{64}", str(entry.get("sha256", "")))):
            raise ValueError("Invalid or duplicate platform artifact")
        expected = (f"PTTStar-{fv}.zip" if platform == "windows-x64"
                    else f"PTTStar-{fv}-{platform}.{fmt}")
        if entry.get("filename") != expected:
            raise ValueError("Invalid artifact filename: " + expected)
        seen.add(platform)
    if require_windows and "windows-x64" not in seen:
        raise ValueError("Missing Windows package")
    return entries


def verify_artifact(entry, path):
    path = Path(path)
    if (path.is_symlink() or not path.is_file()
            or path.stat().st_size != entry["size"] or _digest(path) != entry["sha256"]):
        raise ValueError("Artifact size/hash mismatch: " + entry["filename"])
    # Format sanity only; platform builds must independently prove execution.
    fmt = entry["format"]
    with path.open("rb") as f:
        if fmt == "zip" and not zipfile.is_zipfile(path):
            raise ValueError("Invalid ZIP artifact")
        if fmt == "tar.gz" and f.read(2) != b"\x1f\x8b":
            raise ValueError("Invalid gzip artifact")
        if fmt == "dmg":
            if entry["size"] < 512:
                raise ValueError("Invalid DMG artifact")
            f.seek(-512, 2)
            if f.read(4) != b"koly":
                raise ValueError("Invalid DMG artifact")
