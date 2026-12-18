"""FundsIndia report parsing and Net Worth synchronization tests."""
import asyncio
import io
import unittest
from unittest.mock import patch

from fastapi import HTTPException, UploadFile
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from starlette.datastructures import Headers

import fundsindia
from database import Base
from models import User, WealthAsset


CSV_REPORT = b"""FundsIndia Holdings Report\nAs on 18-Dec-2026\nScheme Name,Folio No,Units,Current NAV,Invested Amount,Current Value\nExample Equity Fund,12345,10.5,120.00,1000.00,1260.00\nExample Debt Fund,67890,20,50.00,900.00,1000.00\nGrand Total,,,,1900.00,2260.00\n"""


class FundsIndiaTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(self.engine)
        self.db = sessionmaker(bind=self.engine, autoflush=False)()
        self.db.add(User(id=1, email="one@example.test"))
        self.db.commit()

    def tearDown(self):
        self.db.close()
        self.engine.dispose()

    def upload(self):
        return UploadFile(
            io.BytesIO(CSV_REPORT),
            filename="fundsindia-holdings.csv",
            headers=Headers({"content-type": "text/csv"}),
        )

    def test_report_parser_finds_header_and_ignores_total(self):
        holdings = fundsindia.parse_fundsindia_report(
            CSV_REPORT, "fundsindia-holdings.csv"
        )
        self.assertEqual(len(holdings), 2)
        self.assertEqual(holdings[0]["scheme_name"], "Example Equity Fund")
        self.assertEqual(holdings[0]["current_value"], 1260)
        self.assertEqual(holdings[1]["invested_value"], 900)

    def test_import_creates_one_asset_and_reimport_updates_it(self):
        with patch.object(
            fundsindia, "_inr_to_jpy_rate", return_value=(1.7, "2026-12-18")
        ):
            first = asyncio.run(
                fundsindia.import_fundsindia_report(self.upload(), self.db, 1)
            )
            second = asyncio.run(
                fundsindia.import_fundsindia_report(self.upload(), self.db, 1)
            )
        self.assertEqual(first["asset_id"], second["asset_id"])
        self.assertEqual(second["total_invested_value"], 1900)
        self.assertEqual(second["total_current_value"], 2260)
        self.assertEqual(second["total_current_value_jpy"], 3842)
        self.assertEqual(self.db.query(WealthAsset).count(), 1)

    def test_import_is_blocked_when_consolidated_cas_exists(self):
        self.db.add(WealthAsset(
            user_id=1,
            category="Mutual Funds",
            asset_name="Indian Mutual Fund Portfolio",
            institution="CAMS/KFintech CAS",
            current_value=1000,
            currency="JPY",
            source_type="cas_pdf",
        ))
        self.db.commit()
        with self.assertRaises(HTTPException) as error:
            asyncio.run(
                fundsindia.import_fundsindia_report(self.upload(), self.db, 1)
            )
        self.assertEqual(error.exception.status_code, 409)


if __name__ == "__main__":
    unittest.main()
