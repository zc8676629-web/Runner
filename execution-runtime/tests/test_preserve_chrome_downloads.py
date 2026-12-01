import importlib.util
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location(
    "preserve_chrome_downloads", Path(__file__).parents[1] / "tools/preserve_chrome_downloads.py"
)
module = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(module)


class PreserveChromeDownloadsTests(unittest.TestCase):
    def test_history_only_reads_matching_downloads_and_locked_fallback(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "History"
            conn = sqlite3.connect(path)
            conn.execute(
                "CREATE TABLE downloads(id INTEGER, target_path TEXT, current_path TEXT, state INTEGER)"
            )
            conn.executemany(
                "INSERT INTO downloads VALUES(?,?,?,?)",
                [
                    (1, "/tmp/playwright-artifacts-abc/a", "/tmp/playwright-artifacts-abc/a", 1),
                    (2, "/Users/example/Downloads/private.pdf", "", 1),
                ],
            )
            conn.commit()
            conn.close()
            before = path.read_bytes()
            real = module.query_history
            calls = []

            def locked_first(candidate, filename=None):
                calls.append(candidate)
                if candidate == path:
                    raise sqlite3.OperationalError("database is locked")
                return real(candidate, filename)

            with patch.object(module, "query_history", side_effect=locked_first):
                rows, info = module.read_history(path)
            self.assertEqual([row["id"] for row in rows], [1])
            self.assertEqual(info["method"], "private_db_wal_shm_copy_readonly")
            self.assertEqual(path.read_bytes(), before)
            self.assertFalse(calls[-1].exists())

    def test_original_name_no_extension_guess(self):
        source = Path("/tmp/playwright-artifacts-abc/566de9f8-4cdb-429c-b6cc-97ec8dfaf872")
        name, provenance = module.original_name([{"target_path": str(source)}], source)
        self.assertEqual(name, source.name)
        self.assertIn("unknown", provenance)
        name, provenance = module.original_name([{"suggested_filename": "报告.xlsx"}], source)
        self.assertEqual(name, "报告.xlsx")
        self.assertEqual(provenance, "History.suggested_filename")
        self.assertLessEqual(len(module.safe_name("测" * 200).encode()), 180)

    def test_exact_filename_query_does_not_match_other_personal_downloads(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "History"
            conn = sqlite3.connect(path)
            conn.execute(
                "CREATE TABLE downloads(id INTEGER, target_path TEXT, current_path TEXT, state INTEGER)"
            )
            conn.executemany(
                "INSERT INTO downloads VALUES(?,?,?,?)",
                [
                    (
                        1,
                        "/Users/example/Downloads/test_%_中文.xlsx",
                        "/Users/example/Downloads/test_%_中文.xlsx",
                        1,
                    ),
                    (2, "/Users/example/Downloads/test_A_中文.xlsx", "", 1),
                    (3, "/Users/example/Downloads/private.pdf", "", 1),
                ],
            )
            conn.commit()
            conn.close()
            rows, _ = module.read_history(path, filename="test_%_中文.xlsx")
            self.assertEqual([r["id"] for r in rows], [1])
            with self.assertRaises(ValueError):
                module.query_history(path, filename="../private.pdf")

    def test_immutable_copy_and_growth_detection(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            src = root / "original"
            src.write_bytes(b"complete xlsx content")
            expected = module.signature(src)
            out = root / "out"
            result = module.preserve_file(src, out, expected, "report.xlsx")
            self.assertEqual(result["status"], "preserved")
            self.assertEqual(Path(result["destination"]).read_bytes(), src.read_bytes())
            self.assertEqual(module.preserve_file(src, out, expected, "report.xlsx"), result)
            src.write_bytes(b"growing")
            self.assertEqual(
                module.preserve_file(src, out, expected, "report.xlsx")["status"],
                "changed_before_copy",
            )
            self.assertEqual(Path(result["destination"]).read_bytes(), b"complete xlsx content")

    def test_leaf_symlink_is_not_regular_and_parent_alias_is_normalized(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            file = root / "file"
            file.write_bytes(b"test")
            (root / "leaf").symlink_to(file)
            (root / "parent").symlink_to(root, target_is_directory=True)
            self.assertIsNone(module.signature(root / "leaf"))
            self.assertEqual(module.canonical_source(root / "parent/file"), file.resolve())


if __name__ == "__main__":
    unittest.main()
