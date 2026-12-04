#!/usr/bin/env python3
"""Repackage verified ThumbGen release archives as wheels (Python 3.11+)."""

import argparse
import base64
import csv
from email.message import EmailMessage
import hashlib
import io
import json
from pathlib import Path, PurePosixPath
import posixpath
import re
import stat
import struct
import tarfile
import tempfile
import tomllib
import zipfile

HERE = Path(__file__).resolve().parent
ROOT = "ThumbGen/"
LIB = ROOT + "lib/"
PACKAGE = "thumbgen_cli"
LINUX_TAGS = ("manylinux_2_17_x86_64", "manylinux2014_x86_64")
SYSTEM_LIBS = {
    "ld-linux-x86-64.so.2", "libc.so.6", "libdl.so.2", "libm.so.6",
    "libpthread.so.0", "librt.so.1",
}


def verify_archives(sums: Path, *archives: Path) -> None:
    hashes = {}
    for line in sums.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        match = re.fullmatch(r"([0-9a-fA-F]{64}) [ *](.+)", line)
        if not match:
            raise ValueError(f"Invalid SHA256SUMS entry: {line!r}")
        digest, name = match.groups()
        if name in hashes:
            raise ValueError(f"Duplicate SHA256SUMS entry: {name}")
        hashes[name] = digest.lower()
    for path in archives:
        if path.name not in hashes:
            raise ValueError(f"Missing SHA256SUMS entry for {path.name}")
        with path.open("rb") as archive:
            actual = hashlib.file_digest(archive, "sha256").hexdigest()
        if actual != hashes[path.name]:
            raise ValueError(f"SHA-256 mismatch for {path.name}")


def checked_name(raw: str, seen: set[str], *, windows: bool = False) -> str:
    name = raw.removesuffix("/")
    path = PurePosixPath(name)
    if (not path.parts or path.parts[0] != "ThumbGen" or ".." in path.parts
            or any(c in name for c in "\\:\x00") or path.as_posix() != name):
        raise ValueError(f"Unexpected archive path: {raw!r}")
    key = name.casefold() if windows else name
    if key in seen:
        raise ValueError(f"Duplicate archive path: {raw!r}")
    seen.add(key)
    return name


def read_windows(path: Path) -> dict[str, bytes]:
    files = {}
    seen = set()
    with zipfile.ZipFile(path) as archive:
        for member in archive.infolist():
            name = checked_name(member.orig_filename, seen, windows=True)
            if member.is_dir():
                continue
            if name == "ThumbGen" or stat.S_IFMT(member.external_attr >> 16) not in (0, stat.S_IFREG):
                raise ValueError(f"Unsupported ZIP member: {name}")
            files[name] = archive.read(member)
    return files


def elf_needed(data: bytes) -> set[str]:
    """Read DT_NEEDED through program headers, including for stripped ELF files."""
    if len(data) < 64 or data[:7] != b"\x7fELF\x02\x01\x01":
        raise ValueError("Expected little-endian ELF64")
    _, machine, _, _, phoff, _, _, _, phentsize, phnum, *_ = struct.unpack_from(
        "<HHIQQQIHHHHHH", data, 16,
    )
    if machine != 62 or phentsize != 56 or phoff + phnum * phentsize > len(data):
        raise ValueError("Invalid ELF64 x86-64 program headers")
    loads = []
    dynamic = None
    for index in range(phnum):
        kind, _, offset, address, _, size, _, _ = struct.unpack_from(
            "<IIQQQQQQ", data, phoff + index * phentsize,
        )
        if kind in (1, 2) and offset + size > len(data):
            raise ValueError("ELF segment extends past the file")
        if kind == 1:  # PT_LOAD
            loads.append((offset, address, size))
        elif kind == 2:  # PT_DYNAMIC
            dynamic = (offset, size)
    if dynamic is None:
        return set()

    needed = []
    address = size = None
    offset, length = dynamic
    for tag, value in struct.iter_unpack("<qQ", data[offset:offset + length]):
        if tag == 0:  # DT_NULL
            break
        if tag == 1:  # DT_NEEDED
            needed.append(value)
        elif tag == 5:  # DT_STRTAB
            address = value
        elif tag == 10:  # DT_STRSZ
            size = value
    else:
        raise ValueError("Unterminated ELF dynamic segment")
    if not needed:
        return set()
    if address is None or size is None:
        raise ValueError("Missing ELF dynamic string table")
    for offset, start, length in loads:
        if start <= address and address + size <= start + length:
            table = offset + address - start
            break
    else:
        raise ValueError("ELF string table is outside file-backed segments")

    names = set()
    for index in needed:
        end = data.find(b"\0", table + index, table + size)
        if end <= table + index:
            raise ValueError("Invalid ELF dependency name")
        name = data[table + index:end].decode("ascii")
        if "/" in name or "\\" in name:
            raise ValueError(f"ELF dependency must be a SONAME: {name}")
        names.add(name)
    return names


def is_library(name: str) -> bool:
    return name.startswith(LIB) and "/" not in name[len(LIB):] and ".so" in name[len(LIB):]


def resolve_library(name: str, files: dict[str, bytes], links: dict[str, str]) -> bytes:
    seen = set()
    while name in links:
        if name in seen:
            raise ValueError(f"Library symlink cycle at {name}")
        seen.add(name)
        name = links[name]
    if name not in files:
        raise ValueError(f"Missing bundled ELF dependency: {name}")
    return files[name]


def read_linux(path: Path) -> dict[str, bytes]:
    files = {}
    links = {}
    seen = set()
    with tarfile.open(path, "r:gz") as archive:
        for member in archive:
            name = checked_name(member.name, seen)
            if member.isdir():
                continue
            if name != "ThumbGen" and member.isfile():
                with archive.extractfile(member) as stream:
                    files[name] = stream.read()
            elif member.issym() and is_library(name):
                target = posixpath.normpath(posixpath.join(LIB, member.linkname))
                if (member.linkname.startswith("/") or "\\" in member.linkname
                        or not is_library(target)):
                    raise ValueError(f"Library symlink outside {LIB}: {name} -> {member.linkname}")
                links[name] = target
            else:
                raise ValueError(f"Unsupported tar member: {name}")

    executable = ROOT + "bin/thumbgen"
    if executable not in files:
        raise ValueError(f"Missing runtime executable: {executable}")
    libraries = {name for name in files if is_library(name)}
    needed = set()
    for name in sorted(libraries | {executable}):
        try:
            needed.update(elf_needed(files[name]))
        except (ValueError, struct.error) as error:
            raise ValueError(f"{name}: {error}") from error
    for name in sorted(links):
        resolve_library(name, files, links)

    resolved = {}
    for soname in sorted(needed):
        name = LIB + soname
        if name in libraries or name in links or soname not in SYSTEM_LIBS:
            resolved[name] = resolve_library(name, files, links)
    for name in libraries:
        del files[name]
    files.update(resolved)
    # The original inventory references paths that the wheel replaces.
    # RECORD verifies the new layout.
    files.pop(ROOT + "SHA256SUMS", None)
    return files


def verify_runtime(files: dict[str, bytes], version: str, executable: str, commit: str | None = None) -> None:
    for name in (executable, "DEPENDENCIES.json", "LICENSE", "NOTICE", "README.txt"):
        if ROOT + name not in files:
            raise ValueError(f"Missing runtime member: {ROOT}{name}")
    metadata = json.loads(files[ROOT + "DEPENDENCIES.json"])
    if not isinstance(metadata, dict):
        raise ValueError("DEPENDENCIES.json must contain an object")
    actual = metadata.get("version")
    if actual != version:
        raise ValueError(f"DEPENDENCIES.json version {actual!r} does not match {version}")
    if commit is not None and metadata.get("commit") != commit:
        raise ValueError(f"DEPENDENCIES.json commit {metadata.get('commit')!r} does not match {commit} ({executable})")


def wheel_metadata(project: dict, version: str) -> bytes:
    metadata = EmailMessage()
    metadata["Metadata-Version"] = "2.1"
    metadata["Name"] = project["name"]
    metadata["Version"] = version
    metadata["Summary"] = project["description"]
    metadata["Requires-Python"] = project["requires-python"]
    metadata["License"] = project["license"]["text"]
    metadata["Keywords"] = ",".join(project["keywords"])
    for classifier in project["classifiers"]:
        metadata["Classifier"] = classifier
    for title, url in project["urls"].items():
        metadata["Project-URL"] = f"{title}, {url}"
    metadata["Description-Content-Type"] = "text/markdown"
    headers = metadata.as_bytes(policy=metadata.policy.clone(max_line_length=0))
    return headers + (HERE / project["readme"]).read_text(encoding="utf-8").encode("utf-8")


def write_wheel(path: Path, version: str, platforms: tuple[str, ...], files: dict[str, bytes]) -> None:
    project = tomllib.loads((HERE / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    dist = f"{PACKAGE}-{version}.dist-info/"
    tags = "".join(f"Tag: py3-none-{platform}\n" for platform in platforms)
    scripts = "".join(f"{name} = {entry}\n" for name, entry in project["scripts"].items())
    members = {
        f"{PACKAGE}/{source.name}": source.read_text(encoding="utf-8").encode("utf-8")
        for source in (HERE / "src" / PACKAGE).glob("*.py")
    }
    members.update({
        dist + "WHEEL": ("Wheel-Version: 1.0\nGenerator: thumbgen-wheel-builder\n"
                         + "Root-Is-Purelib: false\n" + tags).encode("ascii"),
        dist + "METADATA": wheel_metadata(project, version),
        dist + "entry_points.txt": ("[console_scripts]\n" + scripts).encode("utf-8"),
        **{dist + "licenses/" + name: files[ROOT + name] for name in ("LICENSE", "NOTICE")},
    })
    runtime_prefix = f"{PACKAGE}/_runtime/"
    members.update({runtime_prefix + name: content for name, content in files.items()})
    executable_paths = {
        runtime_prefix + name for name in files
        if name in {ROOT + "bin/thumbgen", ROOT + "bin/thumbgen.exe"} or is_library(name)
    }

    record = io.StringIO(newline="")
    writer = csv.writer(record, lineterminator="\n")
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as wheel:
        for name in sorted(members, key=lambda name: (name.startswith(dist), name)):
            data = members[name]
            write_member(wheel, name, data, 0o100755 if name in executable_paths else 0o100644)
            digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).decode("ascii").rstrip("=")
            writer.writerow((name, f"sha256={digest}", len(data)))
        writer.writerow((dist + "RECORD", "", ""))
        write_member(wheel, dist + "RECORD", record.getvalue().encode("utf-8"), 0o100644)


def write_member(wheel: zipfile.ZipFile, name: str, data: bytes, mode: int) -> None:
    info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
    info.create_system = 3
    info.external_attr = mode << 16
    wheel.writestr(info, data, compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)


def build_wheels(
    version: str, windows_zip: Path, linux_tar: Path, sha256sums: Path, output_dir: Path,
    *, commit: str | None = None,
) -> tuple[Path, Path]:
    version = version.removeprefix("v")
    if not re.fullmatch(r"(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}", version):
        raise ValueError("Version must be X.Y.Z, optionally prefixed with v")
    if commit is not None and not re.fullmatch(r"[0-9a-fA-F]{40}", commit):
        raise ValueError("Commit must be a 40-hex SHA")
    verify_archives(sha256sums, windows_zip, linux_tar)
    windows = read_windows(windows_zip)
    verify_runtime(windows, version, "bin/thumbgen.exe", commit)
    linux = read_linux(linux_tar)
    verify_runtime(linux, version, "bin/thumbgen", commit)

    output_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output_dir) as temp:
        paths = []
        for platforms, files in ((("win_amd64",), windows), (LINUX_TAGS, linux)):
            name = f"{PACKAGE}-{version}-py3-none-{'.'.join(platforms)}.whl"
            stage = Path(temp) / name
            write_wheel(stage, version, platforms, files)
            paths.append((stage, output_dir / name))
        for staged, destination in paths:
            staged.replace(destination)
    return paths[0][1], paths[1][1]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", required=True)
    parser.add_argument("--commit", help="Verify both archives were built from this 40-hex commit SHA")
    parser.add_argument("--windows-zip", required=True, type=Path)
    parser.add_argument("--linux-tar", required=True, type=Path)
    parser.add_argument("--sha256sums", required=True, type=Path)
    parser.add_argument("--output-dir", required=True, type=Path)
    try:
        for wheel in build_wheels(**vars(parser.parse_args())):
            print(wheel)
    except (OSError, ValueError, tarfile.TarError, zipfile.BadZipFile) as error:
        parser.exit(1, f"Wheel build failed: {error}\n")


if __name__ == "__main__":
    main()
