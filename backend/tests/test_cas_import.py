"""Exercise CAS import and the real Net Worth models using an isolated SQLite DB."""
import asyncio
import io
import unittest
from unittest.mock import patch

from fastapi import UploadFile, HTTPException
from starlette.datastructures import Headers
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import mutual_funds
from database import Base
from models import User, WealthAsset, NetWorthSnapshot
from networth import get_net_worth_summary
from test_cas_parser import SUMMARY, DETAILED


class CasImportTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(self.engine)
        self.db = sessionmaker(bind=self.engine, autoflush=False)()
        self.db.add_all([User(id=1, email="one@example.test"), User(id=2, email="two@example.test")])
        self.db.commit()

    def tearDown(self):
        self.db.close()
        self.engine.dispose()

    def import_text(self, text, user_id=1):
        file = UploadFile(io.BytesIO(b"%PDF-synthetic"), filename="sample.pdf",
                          headers=Headers({"content-type": "application/pdf"}))
        with patch.object(mutual_funds, "_extract_pdf", return_value=text), patch.object(
            mutual_funds, "_inr_to_jpy_rate", return_value=(1.7, "2026-12-16")
        ):
            return asyncio.run(mutual_funds.import_cas(file, "", self.db, user_id))

    def test_reimport_replaces_and_updates_net_worth(self):
        first = self.import_text(SUMMARY)
        second = self.import_text(SUMMARY)
        self.assertEqual(first["asset_id"], second["asset_id"])
        self.assertEqual(second["total_current_value"], 2002.45)
        self.assertEqual(second["holdings_market_value"], 2002.46)
        self.assertEqual(second["total_current_value_jpy"], 3404.17)
        self.assertEqual(self.db.query(WealthAsset).count(), 1)
        self.assertEqual(self.db.query(NetWorthSnapshot).count(), 1)
        self.db.rollback()  # close the read transaction before the next upload
        detailed = self.import_text(DETAILED)
        self.assertEqual(first["asset_id"], detailed["asset_id"])
        wealth = get_net_worth_summary(self.db, 1)
        self.assertEqual(wealth.total_assets, detailed["total_current_value_jpy"])
        self.assertEqual(wealth.allocation[0].category, "Mutual Funds")
        self.assertEqual(len(wealth.assets), 1)
        self.assertEqual(wealth.history[-1].total_assets, wealth.total_assets)

    def test_user_isolation_and_invalid_import(self):
        first = self.import_text(SUMMARY)
        other = self.import_text(DETAILED, user_id=2)
        self.assertNotEqual(first["asset_id"], other["asset_id"])
        with self.assertRaises(HTTPException) as error:
            self.import_text(SUMMARY.replace("2,002.45", "9,002.45"))
        self.assertEqual(error.exception.status_code, 422)
        self.assertEqual(self.db.query(WealthAsset).count(), 2)
        wealth = get_net_worth_summary(self.db, 1)
        self.assertEqual(wealth.total_assets, first["total_current_value_jpy"])

    def test_pdfium_is_used_when_pdfplumber_cannot_open_cas(self):
        with patch.object(
            mutual_funds,
            "_extract_pdf_with_pdfplumber",
            side_effect=ValueError("unsupported encryption"),
        ), patch.object(
            mutual_funds,
            "_extract_pdf_with_pdfium",
            return_value=SUMMARY,
        ) as fallback:
            self.assertEqual(mutual_funds._extract_pdf(b"%PDF-test", "secret"), SUMMARY)
            fallback.assert_called_once_with(b"%PDF-test", "secret")

    def test_wrong_pdf_password_has_specific_error(self):
        with patch.object(
            mutual_funds,
            "_extract_pdf_with_pdfplumber",
            side_effect=ValueError("document is encrypted; password required"),
        ), patch.object(
            mutual_funds,
            "_extract_pdf_with_pdfium",
            side_effect=ValueError("incorrect password"),
        ):
            with self.assertRaises(HTTPException) as error:
                mutual_funds._extract_pdf(b"%PDF-test", "wrong")
        self.assertEqual(error.exception.status_code, 422)
        self.assertEqual(error.exception.detail, "The CAS PDF password is incorrect")


if __name__ == "__main__":
    unittest.main()
