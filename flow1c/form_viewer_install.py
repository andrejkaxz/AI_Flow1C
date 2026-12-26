"""Install and verify the project-local Windows Form Viewer release."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import platform
import re
import sys
import urllib.request
import zipfile
from pathlib import Path

from flow1c import storage
from flow1c.errors import WorkflowError


EXECUTABLE = "1c-form-viewer.exe"
MAX_ARCHIVE_BYTES = 8 * 1024 * 1024
MAX_EXECUTABLE_BYTES = 16 * 1024 * 1024


def supported_platform() -> bool:
    return sys.platform == "win32" and platform.machine().lower() in {"amd64", "x86_64"}


def release(product_root: Path) -> dict[str, str]:
    entry = storage.read_json(product_root / "config/form-viewer.json")
    if not isinstance(entry, dict):
        raise WorkflowError("Form Viewer release manifest is missing.")
    version = entry.get("version")
    if not isinstance(version, str) or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
        raise WorkflowError("Invalid Form Viewer version in the release manifest.")
    if not re.fullmatch(
        r"https://github\.com/alonehobo/BslEdit/releases/download/v[0-9.]+/"
        + re.escape(f"1c-form-viewer-native-{version}-win-x64.zip"),
        str(entry.get("url", "")),
    ):
        raise WorkflowError("Form Viewer must use the official BslEdit Windows release.")
    for field in ("archive_sha256", "executable_sha256"):
        if not re.fullmatch(r"[a-f0-9]{64}", str(entry.get(field, ""))):
            raise WorkflowError(f"Invalid Form Viewer {field}.")
    return entry


def checked_path(root: Path, relative: Path) -> Path:
    """Keep local tools and output inside their roots, rejecting reparse points."""
    target = root / relative
    if not storage.path_is_within(target, root):
        raise WorkflowError("Form Viewer path is outside its configured root.")
    current = root
    for part in relative.parts:
        current /= part
        if (current.exists() or current.is_symlink()) and storage.is_reparse_or_symlink(current):
            raise WorkflowError("Form Viewer does not follow symbolic links or junctions.")
    return target


def installation(product_root: Path, entry: dict[str, str]) -> Path:
    return checked_path(
        product_root, Path(".tools") / f"1c-form-viewer-{entry['version']}" / EXECUTABLE
    )


def verified_executable(target: Path, entry: dict[str, str]) -> bool:
    return (
        target.is_file()
        and target.stat().st_size <= MAX_EXECUTABLE_BYTES
        and storage.sha256(target) == entry["executable_sha256"]
    )


def ensure(product_root: Path, *, check: bool = False, offline: bool = False) -> dict[str, str]:
    if not supported_platform():
        return {"state": "NOT_SUPPORTED", "detail": "Form Viewer requires Windows x64."}
    entry = release(product_root)
    target = installation(product_root, entry)
    if verified_executable(target, entry):
        return {"state": "CURRENT", "detail": f"Form Viewer {entry['version']} verified."}
    if check or offline:
        return {"state": "UNAVAILABLE", "detail": "Run online Flow1C bootstrap -Profile analysis."}
    with urllib.request.urlopen(entry["url"], timeout=25) as response:
        archive = response.read(MAX_ARCHIVE_BYTES + 1)
    if len(archive) > MAX_ARCHIVE_BYTES or hashlib.sha256(archive).hexdigest() != entry["archive_sha256"]:
        raise WorkflowError("Form Viewer release archive failed SHA-256 verification.")
    with zipfile.ZipFile(io.BytesIO(archive)) as package:
        info = package.getinfo(EXECUTABLE)
        if info.file_size > MAX_EXECUTABLE_BYTES:
            raise WorkflowError("Form Viewer executable exceeds the size limit.")
        binary = package.read(info)
        if hashlib.sha256(binary).hexdigest() != entry["executable_sha256"]:
            raise WorkflowError("Form Viewer executable failed SHA-256 verification.")
        license_path = checked_path(product_root, target.parent.relative_to(product_root) / "LICENSE")
        storage.atomic_write_bytes(license_path, package.read("app/LICENSE"))
    try:
        storage.atomic_write_bytes(target, binary)
    except PermissionError:
        if not verified_executable(target, entry):
            raise
    return {"state": "INSTALLED", "detail": f"Form Viewer {entry['version']} installed in .tools."}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--offline", action="store_true")
    args = parser.parse_args()
    try:
        result = ensure(Path(__file__).resolve().parents[1], check=args.check, offline=args.offline)
    except (OSError, KeyError, ValueError, WorkflowError, zipfile.BadZipFile) as exc:
        result = {"state": "UNAVAILABLE", "detail": str(exc)}
    print(json.dumps(result, ensure_ascii=True))
    return int(result["state"] == "UNAVAILABLE")


if __name__ == "__main__":
    raise SystemExit(main())
