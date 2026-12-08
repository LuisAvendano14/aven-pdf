import base64
import io
import sys
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from pypdf import PdfReader, PdfWriter
from pypdf.constants import UserAccessPermissions

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import aven_pdf


def make_pdf(protected=True):
    writer = PdfWriter()
    for _ in range(3):
        writer.add_blank_page(width=300, height=300)
    writer.add_metadata({"/Title": "Documento de prueba"})
    writer.add_outline_item("Primera página", 0)
    if protected:
        writer.encrypt("clave-prueba", "propietario-prueba",
                       permissions_flag=UserAccessPermissions.PRINT,
                       algorithm="AES-256")
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


class ProtectedPdfTests(unittest.TestCase):
    def setUp(self):
        self.request = {"_raw": make_pdf(), "password": "clave-prueba"}

    def assert_protected(self, data, pages):
        reader = PdfReader(io.BytesIO(data))
        self.assertTrue(reader.is_encrypted)
        self.assertEqual(reader.decrypt("clave-prueba"), 1)
        self.assertEqual(reader.trailer["/Encrypt"]["/V"], 5)
        self.assertEqual(reader.user_access_permissions, UserAccessPermissions.PRINT)
        self.assertEqual(reader.metadata.title, "Documento de prueba")
        self.assertEqual(len(reader.pages), pages)
        self.assertTrue(reader.outline)

    def test_page_operations_preserve_protection_and_structure(self):
        other = base64.b64encode(make_pdf(protected=False)).decode()
        cases = [
            (aven_pdf.api_rotate, {"pages": "1"}, 3),
            (aven_pdf.api_reorder, {"order": [2, 1, 0]}, 3),
            (aven_pdf.api_extract, {"pages": "1"}, 1),
            (aven_pdf.api_insert_pdf, {"at": 1, "other": other}, 6),
        ]
        for operation, args, pages in cases:
            with self.subTest(operation=operation.__name__):
                result = operation({**self.request, **args})
                data = result.get("_raw_out") or base64.b64decode(result["pdf"])
                self.assert_protected(data, pages)

    def test_split_preserves_protection_in_each_pdf(self):
        result = aven_pdf.api_split({**self.request, "n": 2})
        with zipfile.ZipFile(io.BytesIO(base64.b64decode(result["zip"]))) as archive:
            files = archive.namelist()
            self.assertEqual(len(files), 2)
            for item, count in zip(files, (2, 1)):
                reader = PdfReader(io.BytesIO(archive.read(item)))
                self.assertTrue(reader.is_encrypted)
                self.assertEqual(reader.decrypt("clave-prueba"), 1)
                self.assertEqual(reader.trailer["/Encrypt"]["/V"], 5)
                self.assertEqual(reader.user_access_permissions, UserAccessPermissions.PRINT)
                self.assertEqual(len(reader.pages), count)

    def test_reconstructed_pdf_handles_all_permission_bits(self):
        origin = PdfWriter()
        origin.add_blank_page(width=300, height=300)
        origin.encrypt("clave-prueba", "propietario-prueba", algorithm="AES-256")
        raw = io.BytesIO()
        origin.write(raw)
        source = PdfReader(io.BytesIO(raw.getvalue()))
        source.decrypt("clave-prueba")
        with aven_pdf.pymupdf.open() as doc:
            doc.new_page()
            result = aven_pdf._save_keep(doc, {"_raw": raw.getvalue(),
                                            "password": "clave-prueba"},
                                         new_document=True)
        restored = PdfReader(io.BytesIO(result))
        self.assertEqual(restored.decrypt("clave-prueba"), 1)
        self.assertEqual(restored.trailer["/Encrypt"]["/V"], 5)
        # MuPDF normalizes the reserved bits; the defined access bits must match.
        defined = 0b111100111100
        self.assertEqual(int(restored.user_access_permissions) & defined,
                         int(source.user_access_permissions) & defined)

    def test_combining_keeps_protection_when_password_is_known(self):
        # Regulación 1.36: combinar NO se bloquea si la contraseña es la
        # conocida; el resultado sale protegido con esa clave y permisos.
        # Solo se detiene cuando la contraseña no abre el archivo.
        protected = base64.b64encode(self.request["_raw"]).decode()
        plain = make_pdf(protected=False)
        result = aven_pdf.api_merge({"pdfs": [protected],
                                     "password": "clave-prueba"})
        data = result.get("_raw_out") or base64.b64decode(result["pdf"])
        self.assert_protected(data, 3)
        result = aven_pdf.api_insert_pdf({"_raw": plain, "other": protected,
                                          "password": "clave-prueba", "at": 0})
        self.assert_protected(base64.b64decode(result["pdf"]), 6)
        with self.assertRaisesRegex(ValueError, "contraseña"):
            aven_pdf.api_merge({"pdfs": [protected], "password": "mala"})
        with self.assertRaisesRegex(ValueError, "contraseña"):
            aven_pdf.api_insert_pdf({"_raw": plain, "other": protected,
                                     "password": "mala", "at": 0})
        plain_b64 = base64.b64encode(plain).decode()
        self.assertEqual(aven_pdf.api_merge({"pdfs": [plain_b64, plain_b64]})["pages"], 6)

    def test_unavailable_encryption_stops_the_export(self):
        with patch.object(PdfWriter, "encrypt", side_effect=RuntimeError("error de prueba")):
            with self.assertRaisesRegex(RuntimeError, "error de prueba"):
                aven_pdf.api_extract({**self.request, "pages": "1"})


if __name__ == "__main__":
    unittest.main()
