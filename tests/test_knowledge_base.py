import os
import runpy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

os.environ.setdefault("DATABASE_URL", "postgresql://unit-test:unit-test@localhost/unit-test")

from app import db


ROOT = Path(__file__).resolve().parents[1]
KNOWLEDGE_BASE = ROOT / "knowledge_base"
EXPECTED_CATEGORIES = {
    "cricket-bats",
    "cricket-balls",
    "batting-equipment",
    "wicketkeeping-equipment",
    "cricket-clothing",
    "cricket-footwear",
    "cricket-accessories",
    "cricket-training-equipment",
    "ground-and-match-equipment",
    "cricket-kits-and-wholesale",
}


def load_parser():
    connection = MagicMock()
    connection.__enter__.return_value = connection
    context = MagicMock()
    context.__enter__.return_value = connection
    with (
        patch.object(db, "connect", return_value=context),
        patch.object(Path, "glob", return_value=[]),
    ):
        return runpy.run_path(str(ROOT / "scripts" / "seed_knowledge_base.py"))["parse"]


parse = load_parser()


def connection_with(rows):
    connection = MagicMock()
    connection.__enter__.return_value = connection
    connection.execute.return_value.fetchall.return_value = rows
    return connection


class KnowledgeBaseTests(unittest.TestCase):
    def test_parser_uses_h2_headings_and_preserves_duplicate_titles(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "sample.md"
            path.write_text(
                "# Sample\n"
                "Preamble is not a section.\n"
                "## Care\n"
                "Dry naturally.\n"
                "### Not a section\n"
                "Still part of care.\n"
                "## Care\n"
                "Follow maker instructions.\n"
                "##malformed\n"
                "Still part of the second care section.\n",
                encoding="utf-8",
            )

            self.assertEqual(
                parse(path),
                [
                    ("sample", "Care", "Dry naturally.\n### Not a section\nStill part of care."),
                    (
                        "sample",
                        "Care",
                        "Follow maker instructions.\n##malformed\nStill part of the second care section.",
                    ),
                ],
            )

    def test_seed_ingests_all_ten_categories_using_the_existing_upsert(self) -> None:
        fixtures = sorted(
            path for path in KNOWLEDGE_BASE.glob("*.md") if path.stem in EXPECTED_CATEGORIES
        )
        original_glob = Path.glob
        connection = MagicMock()
        connection.__enter__.return_value = connection
        context = MagicMock()
        context.__enter__.return_value = connection

        def glob(path, pattern):
            if path == Path("knowledge_base") and pattern == "*.md":
                return fixtures
            return original_glob(path, pattern)

        with (
            patch.object(db, "connect", return_value=context),
            patch.object(Path, "glob", autospec=True, side_effect=glob),
            patch("builtins.print"),
        ):
            runpy.run_path(str(ROOT / "scripts" / "seed_knowledge_base.py"))

        self.assertGreater(connection.execute.call_count, len(EXPECTED_CATEGORIES))
        first_query, first_parameters = connection.execute.call_args_list[0].args
        self.assertIn("insert into knowledge_base", first_query)
        self.assertIn("on conflict (section, title) do update", first_query)
        self.assertEqual(
            {call.args[1][0] for call in connection.execute.call_args_list},
            EXPECTED_CATEGORIES,
        )
        self.assertIn(first_parameters[0], EXPECTED_CATEGORIES)

    def test_all_ten_category_files_are_ingestable_and_contain_no_catalog_facts(self) -> None:
        paths = sorted(KNOWLEDGE_BASE.glob("*.md"))
        category_paths = [path for path in paths if path.stem in EXPECTED_CATEGORIES]
        self.assertEqual({path.stem for path in category_paths}, EXPECTED_CATEGORIES)

        for path in category_paths:
            with self.subTest(category=path.stem):
                rows = parse(path)
                self.assertTrue(rows)
                self.assertTrue(all(section == path.stem for section, _, _ in rows))
                content = "\n".join(entry for _, _, entry in rows)
                self.assertNotRegex(content, r"(?i)\bNPR\s*[\d,]|\bRs\.?\s*[\d,]|\$\s*[\d,]")
                self.assertNotRegex(content, r"(?i)\bSKU\s*[:#]\s*[A-Z0-9-]+")
                self.assertNotRegex(content, r"(?i)\b\d+\s+(?:in stock|units available)\b")

    def test_list_sections_returns_database_sections_in_sorted_order(self) -> None:
        connection = connection_with(
            [{"section": "cricket-balls"}, {"section": "cricket-bats"}]
        )

        with patch("app.db.connect", return_value=connection):
            result = db.list_sections()

        self.assertEqual(result, ["cricket-balls", "cricket-bats"])
        self.assertIn("select distinct section", connection.execute.call_args.args[0])

    def test_get_section_returns_database_content_in_id_order(self) -> None:
        entries = [
            {"title": "Purpose", "content": "Equipment overview."},
            {"title": "Care", "content": "Follow maker instructions."},
        ]
        connection = connection_with(entries)

        with patch("app.db.connect", return_value=connection):
            result = db.get_section("cricket-bats")

        self.assertEqual(result, entries)
        query, parameters = connection.execute.call_args.args
        self.assertIn("where section = %s order by id", query)
        self.assertEqual(parameters, ("cricket-bats",))


if __name__ == "__main__":
    unittest.main()
