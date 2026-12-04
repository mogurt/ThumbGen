import base64
import csv
from email import policy
from email.parser import BytesParser
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import platform
import struct
import subprocess
import sys
import tarfile
import tempfile
import unittest
import zipfile

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "python"
RUNTIME = "thumbgen_cli/_runtime/ThumbGen/"
SMOKE = Path(__file__).with_name("smoke_pypi_wheel.py")
ARCHIVE_DIR = os.environ.get("THUMBGEN_RELEASE_ARCHIVE_DIR")
BUILDER_SPEC = importlib.util.spec_from_file_location("build_wheels", SOURCE / "build_wheels.py")
builder = importlib.util.module_from_spec(BUILDER_SPEC)
BUILDER_SPEC.loader.exec_module(builder)


def elf_fixture(*needed):
    """Make the ELF headers, load segment and dynamic table needed by the reader."""
    strings = bytearray(b"\0")
    entries = []
    for name in needed:
        entries.append((1, len(strings)))
        strings.extend(name.encode("ascii") + b"\0")
    address = 0x400000
    dynamic_offset = 64 + 2 * 56
    strings_offset = dynamic_offset + (len(entries) + 3) * 16
    size = strings_offset + len(strings)
    entries += [(5, address + strings_offset), (10, len(strings)), (0, 0)]
    ident = b"\x7fELF\x02\x01\x01" + b"\0" * 9
    header = struct.pack("<HHIQQQIHHHHHH", 3, 62, 1, 0, 64, 0, 0, 64, 56, 2, 0, 0, 0)
    load = struct.pack("<IIQQQQQQ", 1, 5, 0, address, address, size, size, 4096)
    dynamic_size = strings_offset - dynamic_offset
    dynamic = struct.pack("<IIQQQQQQ", 2, 4, dynamic_offset, address + dynamic_offset,
                          address + dynamic_offset, dynamic_size, dynamic_size, 8)
    table = b"".join(struct.pack("<qQ", tag, value) for tag, value in entries)
    return ident + header + load + dynamic + table + strings


def assert_record(test, wheel):
    record, = [name for name in wheel.namelist() if name.endswith(".dist-info/RECORD")]
    rows = list(csv.reader(io.StringIO(wheel.read(record).decode("utf-8"))))
    test.assertCountEqual([name for name, _, _ in rows], wheel.namelist())
    for name, digest, size in rows:
        if name == record:
            test.assertEqual((digest, size), ("", ""))
            continue
        contents = wheel.read(name)
        expected = base64.urlsafe_b64encode(hashlib.sha256(contents).digest()).rstrip(b"=").decode()
        test.assertEqual((digest, size), ("sha256=" + expected, str(len(contents))), name)


def assert_entry_points(test, wheel, version):
    entry_points = f"thumbgen_cli-{version}.dist-info/entry_points.txt"
    test.assertEqual(
        wheel.read(entry_points),
        b"[console_scripts]\nthumbgen = thumbgen_cli._cli:main\nthumbgen-mcp = thumbgen_cli._mcp:main\n",
    )
    test.assertIn("thumbgen_cli/_mcp.py", wheel.namelist())
    test.assertIn("thumbgen_cli/mcp.py", wheel.namelist())


class SyntheticWheels(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.windows = self.directory / "windows.zip"
        self.linux = self.directory / "linux.tar.gz"
        self.sums = self.directory / "SHA256SUMS"
        self.dist = self.directory / "dist"

    def make_archives(self, *, windows_version="1.2.3", linux_version="1.2.3", needed="libOpenImageIO.so.3.2",
                      target="./libOpenImageIO.so.3.2.1", windows_commit="a" * 40, linux_commit="a" * 40):
        self.common = {
            "LICENSE": b"license\n",
            "NOTICE": b"notice\n",
            "README.txt": b"readme\n",
            "DEPENDENCIES.json": json.dumps({"version": windows_version, "commit": windows_commit}).encode(),
            "licenses/codec/LICENSE": b"codec license\n",
            "provenance/source.json": b"{}\n",
            "share/ThumbGen/default.txt": b"settings\n",
        }
        with zipfile.ZipFile(self.windows, "w") as zip_archive:
            for name, data in {**self.common, "bin/thumbgen.exe": b"MZ", "bin/codec.dll": b"MZ"}.items():
                zip_archive.writestr("ThumbGen/" + name, data)
        self.library = elf_fixture("libjpeg.so.8", "libc.so.6")
        with tarfile.open(self.linux, "w:gz") as tar_archive:
            for name, data in {
                **self.common,
                "DEPENDENCIES.json": json.dumps({"version": linux_version, "commit": linux_commit}).encode(),
                "bin/thumbgen": elf_fixture(needed, "libm.so.6"),
                "lib/libOpenImageIO.so.3.2.1": self.library,
                "lib/libjpeg.so.8": elf_fixture("libc.so.6"),
            }.items():
                item = tarfile.TarInfo("ThumbGen/" + name)
                item.size = len(data)
                tar_archive.addfile(item, io.BytesIO(data))
            item = tarfile.TarInfo("ThumbGen/lib/libOpenImageIO.so.3.2")
            item.type = tarfile.SYMTYPE
            item.linkname = target
            tar_archive.addfile(item)
        self.sums.write_text("".join(
            f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {path.name}\n"
            for path in (self.windows, self.linux)
        ), encoding="utf-8")

    def build(self, dest=None):
        return builder.build_wheels("v1.2.3", self.windows, self.linux, self.sums, dest or self.dist)

    def test_platform_wheels_and_deterministic_record(self):
        self.make_archives()
        windows, linux = self.build()
        self.assertEqual(windows.name, "thumbgen_cli-1.2.3-py3-none-win_amd64.whl")
        self.assertEqual(linux.name, "thumbgen_cli-1.2.3-py3-none-manylinux_2_17_x86_64.manylinux2014_x86_64.whl")
        for path, rebuilt in zip((windows, linux), self.build(self.directory / "rebuilt")):
            self.assertEqual(path.read_bytes(), rebuilt.read_bytes())
            with zipfile.ZipFile(path) as wheel:
                assert_record(self, wheel)
                for name, data in self.common.items():
                    self.assertEqual(wheel.read(RUNTIME + name), data)
                dist_info = "thumbgen_cli-1.2.3.dist-info/"
                for name in ("LICENSE", "NOTICE"):
                    self.assertEqual(wheel.read(dist_info + "licenses/" + name), self.common[name])
                metadata = BytesParser(policy=policy.default).parsebytes(wheel.read(dist_info + "METADATA"))
                self.assertEqual(metadata["Metadata-Version"], "2.1")
                self.assertEqual(metadata["Name"], "thumbgen-cli")
                self.assertEqual(metadata["Version"], "1.2.3")
                self.assertEqual(metadata["License"], "Apache-2.0")
                self.assertEqual(metadata["Requires-Python"], ">=3.9")
                self.assertIsNone(metadata["Requires-Dist"])
                self.assertEqual(metadata["Description-Content-Type"], "text/markdown")
                self.assertEqual(metadata.get_payload(), (SOURCE / "README.md").read_text(encoding="utf-8"))
                assert_entry_points(self, wheel, "1.2.3")
                wheel_info = BytesParser(policy=policy.default).parsebytes(wheel.read(dist_info + "WHEEL"))
                self.assertEqual(wheel_info["Root-Is-Purelib"], "false")
                platforms = ("win_amd64",) if path == windows else builder.LINUX_TAGS
                self.assertEqual(wheel_info.get_all("Tag"), [f"py3-none-{tag}" for tag in platforms])
                self.assertEqual(wheel.getinfo("thumbgen_cli/_api.py").external_attr >> 16, 0o100644)

        with zipfile.ZipFile(linux) as wheel:
            self.assertEqual(wheel.read(RUNTIME + "lib/libOpenImageIO.so.3.2"), self.library)
            self.assertNotIn(RUNTIME + "lib/libOpenImageIO.so.3.2.1", wheel.namelist())
            self.assertEqual(wheel.getinfo(RUNTIME + "bin/thumbgen").external_attr >> 16, 0o100755)
            libraries = {name for name in wheel.namelist() if name.startswith(RUNTIME + "lib/")}
            self.assertEqual(libraries, {RUNTIME + "lib/libOpenImageIO.so.3.2", RUNTIME + "lib/libjpeg.so.8"})
            for name in libraries:
                self.assertEqual(wheel.getinfo(name).external_attr >> 16, 0o100755)

    def test_both_checksums_are_verified_before_archive_is_opened(self):
        self.make_archives()
        self.windows.write_bytes(b"not a zip")
        self.sums.write_text(
            f"{hashlib.sha256(self.windows.read_bytes()).hexdigest()}  {self.windows.name}\n"
            f"{'0' * 64}  {self.linux.name}\n",
            encoding="utf-8",
        )
        with self.assertRaisesRegex(ValueError, "SHA-256 mismatch for linux"):
            self.build()
        self.assertFalse(self.dist.exists())

    def test_wrong_release_version_is_rejected(self):
        for platform in ("windows", "linux"):
            with self.subTest(platform=platform):
                self.make_archives(**{f"{platform}_version": "1.2.4"})
                with self.assertRaisesRegex(ValueError, "DEPENDENCIES.json version"):
                    self.build()

    def test_commit_matches_both_archives(self):
        self.make_archives()
        command = [
            sys.executable, str(SOURCE / "build_wheels.py"), "--version", "1.2.3", "--commit", "a" * 40,
            "--windows-zip", str(self.windows), "--linux-tar", str(self.linux),
            "--sha256sums", str(self.sums), "--output-dir", str(self.dist),
        ]
        result = subprocess.run(command, capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(list(self.dist.glob("*.whl"))), 2)

    def test_commit_mismatch_in_either_archive_rejects_both_wheels(self):
        for system in ("windows", "linux"):
            with self.subTest(platform=system):
                self.make_archives(**{f"{system}_commit": "b" * 40})
                with self.assertRaisesRegex(ValueError, "DEPENDENCIES.json commit .* does not match"):
                    builder.build_wheels("v1.2.3", self.windows, self.linux, self.sums, self.dist, commit="a" * 40)
                self.assertFalse(self.dist.exists())

    def test_commit_rejects_non_full_sha(self):
        with self.assertRaisesRegex(ValueError, "Commit must be a 40-hex SHA"):
            builder.build_wheels("v1.2.3", self.windows, self.linux, self.sums, self.dist, commit="abc123")

    def test_missing_non_system_needed_library_is_rejected(self):
        self.make_archives(needed="libstdc++.so.6")
        with self.assertRaisesRegex(ValueError, r"Missing bundled ELF dependency: .*libstdc\+\+\.so\.6"):
            self.build()

    def test_library_symlink_escape_is_rejected(self):
        self.make_archives(target="../bin/thumbgen")
        with self.assertRaisesRegex(ValueError, "Library symlink outside"):
            self.build()


@unittest.skipUnless(ARCHIVE_DIR, "Set THUMBGEN_RELEASE_ARCHIVE_DIR to the release assets")
class RealReleaseWheels(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        archive_dir = Path(ARCHIVE_DIR)
        cls.version = os.environ.get("THUMBGEN_RELEASE_VERSION", "").removeprefix("v")
        if not cls.version:
            cls.version = next(
                (version for version in ("0.1.9", "0.1.8")
                 if (archive_dir / f"thumbgen-{version}-windows-x64.zip").is_file()
                 and (archive_dir / f"thumbgen-{version}-linux-x86_64-glibc217.tar.gz").is_file()),
                "",
            )
        if not cls.version:
            raise ValueError(f"No v0.1.8 or v0.1.9 archive pair in {archive_dir}")
        cls.linux_tar = archive_dir / f"thumbgen-{cls.version}-linux-x86_64-glibc217.tar.gz"
        temporary = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temporary.cleanup)
        cls.directory = Path(temporary.name)
        cls.windows, cls.linux = builder.build_wheels(
            f"v{cls.version}", archive_dir / f"thumbgen-{cls.version}-windows-x64.zip",
            cls.linux_tar, archive_dir / "SHA256SUMS", cls.directory,
        )

    def test_installed_host_wheel(self):
        if platform.machine().lower() not in {"amd64", "x86_64"} or not (
            sys.platform == "win32" or sys.platform.startswith("linux")
        ):
            self.skipTest("The release has x86-64 wheels for Windows and glibc Linux")
        windows = os.name == "nt"
        environment = self.directory / "venv"
        env = {key: value for key, value in os.environ.items()
               if key not in {"PYTHONPATH", "THUMBGEN_BINARY"}}
        subprocess.run([sys.executable, "-m", "venv", str(environment)],
                       check=True, timeout=120, env=env)
        python = environment / ("Scripts/python.exe" if windows else "bin/python")
        wheel = self.windows if windows else self.linux
        subprocess.run([str(python), "-m", "pip", "install", "--no-index", "--no-deps", str(wheel)],
                       check=True, timeout=120, env=env, cwd=self.directory)
        subprocess.run([str(python), str(SMOKE), "--version", self.version],
                       check=True, timeout=120, env=env, cwd=self.directory)

    def test_real_release_record_and_dependency_closure(self):
        with zipfile.ZipFile(self.windows) as windows:
            assert_record(self, windows)
            assert_entry_points(self, windows, self.version)
        with zipfile.ZipFile(self.linux) as linux, tarfile.open(self.linux_tar, "r:gz") as original:
            assert_record(self, linux)
            assert_entry_points(self, linux, self.version)
            names = set(linux.namelist())
            libs = {name for name in names if name.startswith(RUNTIME + "lib/")}
            expected = set()
            executable = RUNTIME + "bin/thumbgen"
            self.assertEqual(linux.getinfo(executable).external_attr >> 16, 0o100755)
            for name in libs | {executable}:
                for needed in builder.elf_needed(linux.read(name)) - builder.SYSTEM_LIBS:
                    expected.add(RUNTIME + "lib/" + needed)
            self.assertEqual(libs, expected)
            for name in libs:
                self.assertEqual(linux.getinfo(name).external_attr >> 16, 0o100755)
                original_name = "ThumbGen/" + name.removeprefix(RUNTIME)
                self.assertEqual(linux.read(name), original.extractfile(original_name).read())
            for member in original.getmembers():
                if member.issym() and member.name.startswith("ThumbGen/lib/"):
                    link = RUNTIME + member.name.removeprefix("ThumbGen/")
                    target = RUNTIME + "lib/" + member.linkname
                    self.assertIn(link, libs)
                    self.assertNotIn(target, libs)


if __name__ == "__main__":
    unittest.main()
