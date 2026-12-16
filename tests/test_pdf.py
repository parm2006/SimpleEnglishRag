import tempfile
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import uuid

import pymupdf

from ser.ingest.handlers.pdf import extract_pdf_file


class PdfExtractionTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "source_file.pdf"
        with pymupdf.open() as doc:
            doc.new_page()
            doc.new_page()
            doc.set_metadata({"title": "Original PDF Title"})
            doc.save(self.path)

    def parse_with(self, text="Extracted body", num_pages=2, installed=True):
        with patch("ser.ingest.handlers.pdf.models") as models, patch("ser.ingest.handlers.pdf.LiteParse") as parser:
            models.list.return_value = [SimpleNamespace(name="ocria-nano", complete=installed)]
            parser.return_value.parse.return_value = SimpleNamespace(text=text, num_pages=num_pages)
            result = extract_pdf_file(self.path)
            parser.assert_called_once_with(ocr_backend="ocria-nano", output_format="markdown", max_pages=2, quiet=True)
            parser.return_value.parse.assert_called_once_with(self.path.resolve())
            if installed:
                models.pull.assert_not_called()
            else:
                models.pull.assert_called_once_with("ocria-nano")
            return result

    def test_preserves_identity_metadata_and_breadcrumb_title(self):
        doc = self.parse_with()
        self.assertEqual(doc.title, "Original PDF Title")
        self.assertEqual(doc.url, self.path.resolve().as_uri())
        self.assertEqual(doc.page_id, str(uuid.uuid5(uuid.NAMESPACE_URL, doc.url)))
        self.assertEqual(doc.source_type, "pdf")
        self.assertEqual(doc.text, "# Original PDF Title\n\nExtracted body")

    def test_downloads_missing_model(self):
        self.assertEqual(self.parse_with(text="# Parsed title", installed=False).text, "# Parsed title")

    def test_rejects_empty_or_incomplete_extraction(self):
        with self.assertRaisesRegex(ValueError, "No readable text"):
            self.parse_with(text="  ")
        with self.assertRaisesRegex(RuntimeError, "1 of 2 pages"):
            self.parse_with(num_pages=1)


if __name__ == "__main__":
    unittest.main()
