"""Synthetic, non-personal regression cases for the two CAMS/KFintech layouts."""
from decimal import Decimal
import unittest
from cas_parser import CasParseError, parse_cas_text

HEADER = "Folio No. ISIN Scheme Name Cost Value Unit Balance NAV Date NAV Market Value Registrar"
# PDF text puts the numeric columns on the first line of each holding.
SUMMARY = f"""
Consolidated Account Summary
{HEADER}
(INR) (INR) (INR)
10001/0INF000A01AA1 A001 - Example Small Cap Fund 1,000.000 10.000 16-Dec-2026 100.123 1,001.23 KFINTECH
Direct Plan - Growth (Non Demat)
10002/0 INF000A01AA1 A001 - Example Small Cap Fund 1,000.000 10.000 16-Dec-2026 100.123 1,001.23 KFINTECH
Direct Plan - Growth (Non Demat)
10003 INF000A01AA2 B002 - Example Large Cap Fund 0.000 0.000 16-Dec-2026 100.01 0.00 CAMS
Growth (Non-Demat)
Total 2,000.00 2,002.45
Loads and Fees
"""
DETAILED = """
Folio No: 10001/0
A001 - Example Small Cap Fund (ISIN: INF000A01AA1)
Direct Plan - Growth
Opening Unit Balance: 0.000
01-Dec-2026 Purchase 1,000.00 10.000
Closing Unit Balance: 10.000
NAV on 16-Dec-2026: INR 100.123
Valuation on 16-Dec-2026: INR 1,001.23
Cost Value: INR 1,000.00
Folio No: 10002/0
A001 - Example Small Cap Fund (ISIN: INF000A01AA1)
Direct Plan - Growth
Opening Unit Balance: 10.000
Closing Unit Balance: 10.000
NAV: 100.123
Cost Value: 1,000.00
Folio No: 10003
B002 - Example Large Cap Fund (ISIN: INF000A01AA2)
Closing Unit Balance: 0.000
NAV: 100.01
Valuation: 0.00
"""


class CasParserTests(unittest.TestCase):
    def test_summary_multiline_and_rounding(self):
        result = parse_cas_text(SUMMARY)
        self.assertEqual(result.statement_format, "summary")
        self.assertEqual(len(result.schemes), 2)
        self.assertEqual(result.total_current_value, Decimal("2002.45"))
        self.assertEqual(result.holdings_market_value, Decimal("2002.46"))
        self.assertEqual(result.total_invested_value, Decimal("2000.00"))
        self.assertIn("Direct Plan - Growth", result.schemes[0]["scheme_name"])
        self.assertNotIn("folio", result.schemes[0])

    def test_repeated_row_deduplicated(self):
        row = SUMMARY.splitlines()[4:6]
        repeated = SUMMARY.replace("Total ", "\n".join(row) + "\nTotal ")
        self.assertEqual(len(parse_cas_text(repeated).schemes), 2)

    def test_material_mismatch_is_rejected(self):
        with self.assertRaises(CasParseError):
            parse_cas_text(SUMMARY.replace("2,002.45", "9,002.45"))

    def test_missing_summary_total_rejected(self):
        with self.assertRaises(CasParseError):
            parse_cas_text(SUMMARY.replace("Total 2,000.00 2,002.45", ""))

    def test_detailed_same_isin_different_folios(self):
        result = parse_cas_text(DETAILED)
        self.assertEqual(result.statement_format, "detailed")
        self.assertEqual(len(result.schemes), 2)
        self.assertEqual(result.total_current_value, Decimal("2002.46"))
        self.assertEqual(result.total_invested_value, Decimal("2000.00"))
        self.assertIn("Direct Plan - Growth", result.schemes[0]["scheme_name"])
        self.assertEqual(result.schemes[0]["nav"], 100.123)

    def test_missing_cost_is_not_partial_total(self):
        result = parse_cas_text(DETAILED.replace("Cost Value: 1,000.00", ""))
        self.assertIsNone(result.total_invested_value)

    def test_missing_valuation_does_not_borrow_next_folio(self):
        text = DETAILED.replace("NAV on 16-Dec-2026: INR 100.123", "").replace("Valuation on 16-Dec-2026: INR 1,001.23", "")
        with self.assertRaises(CasParseError):
            parse_cas_text(text)

    def test_detailed_duplicate_folio(self):
        result = parse_cas_text(DETAILED + DETAILED)
        self.assertEqual(len(result.schemes), 2)


if __name__ == "__main__":
    unittest.main()
