from __future__ import annotations

import hashlib
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from darkitten import local_import, zip_extract  # noqa: E402
from darkitten.zip_extract import (  # noqa: E402
    ExtractJob,
    ZipExtractError,
    extract_zip_entries,
)


def make_zip(path: Path, entries: dict[str, bytes]) -> dict[str, zipfile.ZipInfo]:
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    with zipfile.ZipFile(path) as zf:
        return {name: zf.getinfo(name) for name in entries}


def leftovers(folder: Path) -> list[Path]:
    return list(folder.rglob("*.part"))


class AtomicExtractTests(unittest.TestCase):
    def test_existing_truncated_or_tampered_files_are_rewritten(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = root / "a.zip"
            payloads = {
                "short.txt": b"complete-content",
                "same-size.txt": b"abcdef",
                "intact.txt": b"unchanged",
            }
            infos = make_zip(archive, payloads)
            out = root / "out"
            out.mkdir()
            (out / "short.txt").write_bytes(b"partial")
            (out / "same-size.txt").write_bytes(b"ABCDEF")
            (out / "intact.txt").write_bytes(payloads["intact.txt"])

            jobs = [
                ExtractJob(
                    infos["short.txt"], out / "short.txt", "short.txt"
                ),
                ExtractJob(
                    infos["same-size.txt"],
                    out / "same-size.txt",
                    "same-size.txt",
                    expected_sha256=hashlib.sha256(
                        payloads["same-size.txt"]
                    ).hexdigest(),
                ),
                ExtractJob(
                    infos["intact.txt"],
                    out / "intact.txt",
                    "intact.txt",
                    expected_sha256=hashlib.sha256(
                        payloads["intact.txt"]
                    ).hexdigest(),
                ),
            ]
            stats = extract_zip_entries(archive, jobs, threads=1)

            self.assertEqual(
                (out / "short.txt").read_bytes(), payloads["short.txt"]
            )
            self.assertEqual(
                (out / "same-size.txt").read_bytes(), payloads["same-size.txt"]
            )
            self.assertEqual(
                (out / "intact.txt").read_bytes(), payloads["intact.txt"]
            )
            self.assertEqual(stats.added, 2)
            self.assertEqual(stats.skipped, 1)

    def test_failed_replace_leaves_no_final_or_temp_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = root / "a.zip"
            infos = make_zip(archive, {"a.txt": b"hello world"})
            out = root / "out"
            job = ExtractJob(infos["a.txt"], out / "a.txt", "a.txt")

            with mock.patch.object(
                zip_extract.os, "replace", side_effect=OSError("locked")
            ):
                with self.assertRaises(ZipExtractError):
                    extract_zip_entries(archive, [job], threads=1)

            self.assertFalse((out / "a.txt").exists())
            self.assertEqual(leftovers(root), [])

            stats = extract_zip_entries(archive, [job], threads=1)
            self.assertEqual(stats.added, 1)
            self.assertEqual((out / "a.txt").read_bytes(), b"hello world")


class LocalImportAtomicTests(unittest.TestCase):
    def test_copy_zip_member_failure_cleans_temp(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = root / "a.zip"
            make_zip(archive, {"a.txt": b"payload"})
            destination = root / "out" / "a.txt"
            destination.parent.mkdir()
            with zipfile.ZipFile(archive) as zf:
                info = zf.getinfo("a.txt")
                with mock.patch.object(
                    local_import.os, "replace", side_effect=OSError("locked")
                ):
                    with self.assertRaises(OSError):
                        local_import._copy_zip_member(zf, info, destination)
                self.assertFalse(destination.exists())
                self.assertEqual(leftovers(root), [])
                local_import._copy_zip_member(zf, info, destination)
            self.assertEqual(destination.read_bytes(), b"payload")

    def test_atomic_copy_file_failure_cleans_temp(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.bin"
            source.write_bytes(b"data")
            destination = root / "destination.bin"
            with mock.patch.object(
                local_import.os, "replace", side_effect=OSError("locked")
            ):
                with self.assertRaises(OSError):
                    local_import._atomic_copy_file(source, destination)
            self.assertFalse(destination.exists())
            self.assertEqual(leftovers(root), [])
            local_import._atomic_copy_file(source, destination)
            self.assertEqual(destination.read_bytes(), b"data")


if __name__ == "__main__":
    unittest.main()
