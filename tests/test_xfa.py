"""Tests for XFA (XML Forms Architecture) detection, editing, and persistence."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

import pymupdf

from emberleaf.document import PdfDocument
from emberleaf.xfa import XfaDocument, detect_xfa_packets, is_dynamic_xfa_pdf

SAMPLE_TEMPLATE = b"""<?xml version="1.0" encoding="UTF-8"?>
<template xmlns="http://www.xfa.org/schema/xfa-template/3.3/">
  <subform name="root" layout="tb">
    <subform name="ApplicantSection">
      <draw name="SectionHeading">
        <font weight="bold"/>
        <value><text>Applicant Details</text></value>
      </draw>
      <field name="CompanyName">
        <ui><textEdit/></ui>
        <caption><value><text>Company Name</text></value></caption>
        <assist><toolTip>Enter the legal sponsor name</toolTip></assist>
      </field>
      <field name="Notes">
        <ui><textEdit multiLine="1"/></ui>
        <caption><value><text>Notes</text></value></caption>
      </field>
      <field name="Pathway">
        <ui><choiceList/></ui>
        <caption><value><text>Submission Pathway</text></value></caption>
        <items>
          <text>Traditional 510(k)</text>
          <text>Special 510(k)</text>
          <text>De Novo</text>
        </items>
        <items save="1">
          <text>TRAD</text>
          <text>SPEC</text>
          <text>DENOVO</text>
        </items>
      </field>
      <field name="IsSterile">
        <ui><checkButton/></ui>
        <caption><value><text>Device is provided sterile</text></value></caption>
        <items><integer>1</integer><integer>0</integer></items>
      </field>
      <exclGroup name="Authority">
        <caption><value><text>Regulatory Authority</text></value></caption>
        <field name="OptFDA">
          <ui><checkButton shape="round"/></ui>
          <caption><value><text>US FDA</text></value></caption>
          <items><text>1</text></items>
        </field>
        <field name="OptHC">
          <ui><checkButton shape="round"/></ui>
          <caption><value><text>Health Canada</text></value></caption>
          <items><text>2</text></items>
        </field>
      </exclGroup>
      <subform name="Devices">
        <subform name="Device">
          <occur min="1" max="-1"/>
          <field name="TradeName">
            <ui><textEdit/></ui>
            <caption><value><text>Trade Name</text></value></caption>
          </field>
          <field name="ModelNumber">
            <ui><textEdit/></ui>
            <caption><value><text>Model Number</text></value></caption>
          </field>
        </subform>
      </subform>
    </subform>
  </subform>
</template>
"""

SAMPLE_DATASETS = b"""<xfa:datasets xmlns:xfa="http://www.xfa.org/schema/xfa-data/1.0/">
  <xfa:data>
    <root>
      <ApplicantSection>
        <CompanyName>Acme Medical</CompanyName>
        <Notes/>
        <Pathway>TRAD</Pathway>
        <IsSterile>0</IsSterile>
        <Authority>1</Authority>
        <Devices>
          <Device>
            <TradeName>CardioView</TradeName>
            <ModelNumber>CV-100</ModelNumber>
          </Device>
        </Devices>
      </ApplicantSection>
    </root>
  </xfa:data>
</xfa:datasets>
"""


def _make_synthetic_xfa_pdf(dest: Path, *, dynamic: bool = True) -> Path:
    doc = pymupdf.open()
    page = doc.new_page()
    if dynamic:
        page.insert_text(
            (72, 72),
            "Please wait...\nIf this message is not eventually replaced by the proper "
            "contents of the document, your PDF viewer may not be able to display "
            "this type of document.",
        )

    tmpl_xref = doc.get_new_xref()
    doc.update_object(tmpl_xref, "<< >>")
    doc.update_stream(tmpl_xref, SAMPLE_TEMPLATE)

    ds_xref = doc.get_new_xref()
    doc.update_object(ds_xref, "<< >>")
    doc.update_stream(ds_xref, SAMPLE_DATASETS)

    acro_xref = doc.get_new_xref()
    doc.update_object(
        acro_xref,
        f"<< /Fields [] /XFA [ (template) {tmpl_xref} 0 R (datasets) {ds_xref} 0 R ] >>",
    )

    cat = doc.pdf_catalog()
    doc.xref_set_key(cat, "AcroForm", f"{acro_xref} 0 R")
    if dynamic:
        doc.xref_set_key(cat, "NeedsRendering", "true")

    doc.save(str(dest), garbage=0, deflate=True)
    doc.close()
    return dest


class TestXfaSupport(unittest.TestCase):
    def test_non_xfa_pdf_not_detected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "plain.pdf"
            raw = pymupdf.open()
            raw.new_page()
            raw.save(str(p))
            raw.close()

            doc = PdfDocument(p)
            try:
                self.assertFalse(doc.has_xfa)
                self.assertFalse(doc.is_dynamic_xfa)
                self.assertIsNone(doc.xfa())
            finally:
                doc.close()

    def test_parse_edit_save_and_reload_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pdf_path = _make_synthetic_xfa_pdf(Path(tmp) / "form.pdf", dynamic=True)
            save_as_path = Path(tmp) / "form_saved.pdf"

            doc = PdfDocument(pdf_path)
            try:
                self.assertTrue(doc.has_xfa)
                self.assertTrue(doc.is_dynamic_xfa)
                xfa = doc.xfa()
                self.assertIsNotNone(xfa)
                assert xfa is not None

                self.assertEqual(len(xfa.sections), 1)
                sec = xfa.sections[0]
                self.assertEqual(sec.title, "Applicant Section")

                company = (("root", 0), ("ApplicantSection", 0), ("CompanyName", 0))
                pathway = (("root", 0), ("ApplicantSection", 0), ("Pathway", 0))
                sterile = (("root", 0), ("ApplicantSection", 0), ("IsSterile", 0))
                authority = (("root", 0), ("ApplicantSection", 0), ("Authority", 0))
                dev_group = (("root", 0), ("ApplicantSection", 0), ("Devices", 0), ("Device", 0))
                dev1_trade = (
                    ("root", 0), ("ApplicantSection", 0), ("Devices", 0), ("Device", 1), ("TradeName", 0)
                )

                self.assertEqual(xfa.get_value(company), "Acme Medical")
                self.assertEqual(xfa.get_value(pathway), "TRAD")
                self.assertEqual(xfa.get_value(sterile), "0")
                self.assertEqual(xfa.get_value(authority), "1")

                # Verify dropdown display/save pairs
                pathway_field = xfa.find_field(pathway)
                self.assertIsNotNone(pathway_field)
                assert pathway_field is not None
                self.assertEqual(
                    [(o.label, o.value) for o in pathway_field.options],
                    [
                        ("Traditional 510(k)", "TRAD"),
                        ("Special 510(k)", "SPEC"),
                        ("De Novo", "DENOVO"),
                    ],
                )

                # Mutate values & add a repeating Device instance
                self.assertTrue(doc.set_xfa_field_value(company, "BioNova Diagnostics"))
                self.assertTrue(doc.set_xfa_field_value(pathway, "DENOVO"))
                self.assertTrue(doc.set_xfa_field_value(sterile, "1"))
                self.assertTrue(doc.set_xfa_field_value(authority, "2"))
                self.assertEqual(doc.add_xfa_instance(dev_group), 1)
                self.assertTrue(doc.set_xfa_field_value(dev1_trade, "CardioView Pro"))
                self.assertTrue(doc.dirty)

                # Attach an embedded file
                doc.add_embedded_file("cover_letter.txt", b"FDA Cover Letter", "Cover letter")
                self.assertEqual(len(doc.embedded_files()), 1)

                # Save As (triggers garbage=3 full rewrite & xref renumbering)
                doc.save(save_as_path)
                self.assertFalse(doc.dirty)
            finally:
                doc.close()

            # Reopen and verify all XFA values, repeating row, and attachment survived
            doc2 = PdfDocument(save_as_path)
            try:
                self.assertTrue(doc2.has_xfa)
                xfa2 = doc2.xfa()
                self.assertIsNotNone(xfa2)
                assert xfa2 is not None
                self.assertEqual(xfa2.get_value(company), "BioNova Diagnostics")
                self.assertEqual(xfa2.get_value(pathway), "DENOVO")
                self.assertEqual(xfa2.get_value(sterile), "1")
                self.assertEqual(xfa2.get_value(authority), "2")
                self.assertEqual(xfa2.get_value(dev1_trade), "CardioView Pro")
                self.assertEqual(doc2.get_embedded_file("cover_letter.txt"), b"FDA Cover Letter")

                # Test removing repeating instance and removing attachment
                self.assertTrue(doc2.remove_xfa_instance((("root", 0), ("ApplicantSection", 0), ("Devices", 0), ("Device", 1))))
                self.assertTrue(doc2.remove_embedded_file("cover_letter.txt"))
                self.assertEqual(doc2.embedded_files(), [])
            finally:
                doc2.close()

    def test_xml_export_and_import(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pdf_path = _make_synthetic_xfa_pdf(Path(tmp) / "form.pdf")
            doc = PdfDocument(pdf_path)
            try:
                company = (("root", 0), ("ApplicantSection", 0), ("CompanyName", 0))
                doc.set_xfa_field_value(company, "Exported Sponsor LLC")
                xml_bytes = doc.export_xfa_data()

                doc.set_xfa_field_value(company, "Temporary Name")
                self.assertEqual(doc.xfa().get_value(company), "Temporary Name")

                populated = doc.import_xfa_data(xml_bytes)
                self.assertGreater(populated, 0)
                self.assertEqual(doc.xfa().get_value(company), "Exported Sponsor LLC")
            finally:
                doc.close()

    def test_real_fda_estar_if_available(self) -> None:
        estar_env = os.environ.get("EMBERLEAF_TEST_ESTAR_PDF")
        if not estar_env or not Path(estar_env).is_file():
            self.skipTest("Set EMBERLEAF_TEST_ESTAR_PDF to run against an FDA eSTAR PDF.")

        with tempfile.TemporaryDirectory() as tmp:
            out_path = Path(tmp) / "estar_filled.pdf"
            doc = PdfDocument(estar_env)
            try:
                self.assertTrue(doc.has_xfa)
                self.assertTrue(doc.is_dynamic_xfa)
                xfa = doc.xfa()
                self.assertIsNotNone(xfa)
                assert xfa is not None
                self.assertGreaterEqual(len(xfa.sections), 20)
                self.assertGreaterEqual(len(xfa.all_fields()), 400)

                fname = (("root", 0), ("AdministrativeInformation", 0), ("ApplicantInformation", 0), ("ADTextField140", 0))
                company = (("root", 0), ("AdministrativeInformation", 0), ("ApplicantInformation", 0), ("ADTextField210", 0))
                country = (("root", 0), ("AdministrativeInformation", 0), ("ApplicantInformation", 0), ("ADDropDownList270", 0))

                self.assertTrue(doc.set_xfa_field_value(fname, "Alex"))
                self.assertTrue(doc.set_xfa_field_value(company, "MedTech Labs"))
                self.assertTrue(doc.set_xfa_field_value(country, "USA"))
                doc.add_embedded_file("test_510k_summary.pdf", b"%PDF-1.4\n%%EOF\n", "510(k) Summary")

                doc.save(out_path)
            finally:
                doc.close()

            reopened = PdfDocument(out_path)
            try:
                xfa2 = reopened.xfa()
                self.assertIsNotNone(xfa2)
                assert xfa2 is not None
                self.assertEqual(xfa2.get_value(fname), "Alex")
                self.assertEqual(xfa2.get_value(company), "MedTech Labs")
                self.assertEqual(xfa2.get_value(country), "USA")
                self.assertEqual(len(reopened.embedded_files()), 1)
            finally:
                reopened.close()


if __name__ == "__main__":
    unittest.main()
