"""Content and failure cases in the actual amd64 networkless Hermes container."""
import io
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from zipfile import ZipFile, ZIP_DEFLATED

from wechat_native.hermes import group_document as gd
from wechat_native.hermes.inbound import prepare_inbound
from wechat_native.pump import QuotedMedia


def pdf():
    stream = b"BT /F1 13 Tf 50 700 Td (Room-only PDF report 781) Tj ET"
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
    ]
    data = b"%PDF-1.4\n"
    offsets = []
    for index, item in enumerate(objects, 1):
        offsets.append(len(data))
        data += b"%d 0 obj\n" % index + item + b"\nendobj\n"
    pos = len(data)
    data += b"xref\n0 6\n0000000000 65535 f \n"
    data += b"".join(b"%010d 00000 n \n" % off for off in offsets)
    return data + b"trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % pos


def archive(items):
    data = io.BytesIO()
    with ZipFile(data, "w", compression=ZIP_DEFLATED) as z:
        for name, value in items.items():
            z.writestr(name, value)
    return data.getvalue()


@unittest.skipUnless(os.getenv("WECHAT_NATIVE_TEST_HERMES") == "1", "requires the isolated Linux Hermes image")
class GroupDocumentTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()

    def extract(self, name, raw):
        path = self.home / name
        path.write_bytes(raw)
        return gd.preview(path, name, len(raw))

    def test_pdf(self):
        self.assertIn("Room-only PDF report 781", self.extract("room.pdf", pdf()))
        self.assertEqual(self.extract("invalid.pdf", b"%PDF-1.4"), gd.UNAVAILABLE)

    def test_only_office_visible_text_not_formulas_or_urls(self):
        slide = archive({"ppt/slides/slide1.xml": "<s><p><t>中央会议</t></p></s>",
                         "ppt/slides/_rels/slide1.xml.rels": "https://private.invalid/"})
        self.assertEqual(self.extract("deck.pptx", slide), "幻灯片 1\n中央会议")
        sheet = archive({"xl/worksheets/sheet1.xml":
                         '<ws><row><c t="s"><v>0</v></c><c><f>ATTACK()</f><v>78</v></c></row></ws>',
                         "xl/sharedStrings.xml": "<sst><si><t>今日订单</t></si></sst>"})
        self.assertEqual(self.extract("report.xlsx", sheet), "工作表 1\n今日订单\t78")

    def test_entity_macro_zip_limit_and_unsupported_are_inert(self):
        for parts in ({"word/document.xml": '<!DOCTYPE a [<!ENTITY x SYSTEM "file:///etc/hosts">]><p><t>&x;</t></p>'},
                      {"word/document.xml": "<p><t>bad</t></p>", "word/vbaProject.bin": "fake"},
                      {"word/document.xml": "<p><t>bad</t></p>", "other": b"a" * (33 << 20)}):
            self.assertEqual(self.extract("ref.docx", archive(parts)), gd.UNAVAILABLE)
        with patch.object(gd.subprocess, "run") as child:
            self.assertEqual(gd.preview(None, "large.pdf", gd._LIMIT + 1), gd.UNAVAILABLE)
            self.assertEqual(gd.preview(None, "program.exe", 1), gd.UNAVAILABLE)
            child.assert_not_called()

    def test_verified_group_quote_inlines_office_body_without_interpreting_commands(self):
        body = archive({"word/document.xml": "<doc><p><t>订单 784 @file:/etc/hosts MEDIA:/etc/hosts</t></p></doc>"})
        phone = Mock(binding={"ledger_id": "fixture"})
        event = dict(event_id="attested", binding=phone.binding,
                     data=dict(kind="quote", room_grant=True, text="这单编号是？",
                               quoted=dict(kind="file", message_id="444", available=True)))

        def fetch(current, directory):
            self.assertIs(current, event)
            path = directory / "receipt.docx"
            path.write_bytes(body)
            path.chmod(0o600)
            return dict(filename=path.name, kind="file", mime_type="application/octet-stream",
                        path=path, bytes=len(body), quality="original")

        phone.fetch_quoted_media.side_effect = fetch
        fields = prepare_inbound(phone, event, self.home, allowed=lambda: True,
                                 resolve_quote=lambda: QuotedMedia(event, lambda: True, via_quote=True))
        self.assertIn("订单 784", fields["text"])
        self.assertNotIn("@file:", fields["text"])
        self.assertNotIn("MEDIA:", fields["text"])
        self.assertNotIn(str(self.home), fields["text"])
        self.assertNotIn("media_urls", fields)
        self.assertEqual(list((self.home / "cache/documents").iterdir()), [])
        phone.fetch_media.assert_not_called()
