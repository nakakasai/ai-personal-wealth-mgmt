"""Synthetic Sharekhan holdings payload tests with no account data."""
import unittest

from sharekhan_equities import (
    _holding_rows,
    _normalize_holding,
    _normalize_request_token,
)


class SharekhanHoldingTests(unittest.TestCase):
    def test_callback_token_padding_is_restored(self):
        self.assertEqual(_normalize_request_token("YWJjZA"), "YWJjZA==")
        self.assertEqual(_normalize_request_token("YWJjK2RlZg%3D%3D"), "YWJjK2RlZg==")
        self.assertEqual(_normalize_request_token("YWJj ZA"), "YWJj+ZA=")

    def test_nested_holdings_are_found_and_normalized(self):
        payload = {
            "data": {
                "holdings": [
                    {
                        "companyName": "Example Industries",
                        "tradingSymbol": "EXAMPLE",
                        "totalQty": "12",
                        "avgPrice": "100.50",
                        "ltp": "110.25",
                        "isin": "INE000000001",
                    }
                ]
            }
        }
        rows = _holding_rows(payload)
        self.assertEqual(len(rows), 1)
        holding = _normalize_holding(rows[0])
        self.assertEqual(holding["quantity"], 12)
        self.assertEqual(holding["invested_value"], 1206.0)
        self.assertEqual(holding["current_value"], 1323.0)
        self.assertTrue(holding["live_price_available"])

    def test_missing_quote_uses_labelled_cost_basis(self):
        holding = _normalize_holding(
            {
                "scripName": "Example Bank",
                "holdingQty": 5,
                "averagePrice": 250,
            }
        )
        self.assertEqual(holding["current_value"], 1250)
        self.assertIsNone(holding["last_price"])
        self.assertFalse(holding["live_price_available"])

    def test_sharekhan_dpsr_field_names(self):
        holding = _normalize_holding(
            {
                "scrip": "EXAMPLEBANK",
                "exchange": "NSE",
                "aval": "8",
                "holdPrice": "125.50",
                "holdValue": "1004.00",
                "nsePrice": "140.00",
                "mktValue": "1120.00",
            }
        )
        self.assertEqual(holding["name"], "EXAMPLEBANK")
        self.assertEqual(holding["quantity"], 8)
        self.assertEqual(holding["average_price"], 125.5)
        self.assertEqual(holding["last_price"], 140)
        self.assertEqual(holding["invested_value"], 1004)
        self.assertEqual(holding["current_value"], 1120)

    def test_zero_balance_is_excluded(self):
        self.assertIsNone(
            _normalize_holding(
                {"companyName": "Closed Holding", "quantity": 0, "avgPrice": 1}
            )
        )


if __name__ == "__main__":
    unittest.main()
