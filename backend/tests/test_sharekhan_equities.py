"""Synthetic Sharekhan holdings payload tests with no account data."""
import unittest
from unittest.mock import Mock, patch

from sharekhan_equities import (
    _apply_market_quotes,
    _fetch_yahoo_quote,
    _holding_rows,
    _normalize_holding,
    _normalize_request_token,
    _yahoo_symbol,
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

    def test_exchange_symbol_mapping(self):
        self.assertEqual(_yahoo_symbol("CDSL", "NSE"), "CDSL.NS")
        self.assertEqual(_yahoo_symbol("500325", "BSE"), "500325.BO")
        self.assertEqual(_yahoo_symbol("CDSL.NS", "NSE"), "CDSL.NS")

    @patch("sharekhan_equities.requests.get")
    def test_yahoo_chart_quote_is_parsed(self, get):
        response = Mock()
        response.raise_for_status.return_value = None
        response.json.return_value = {
            "chart": {
                "result": [{
                    "meta": {
                        "regularMarketPrice": 1810.25,
                        "regularMarketTime": 1797595200,
                    }
                }]
            }
        }
        get.return_value = response

        self.assertEqual(_fetch_yahoo_quote("CDSL.NS"), (1810.25, 1797595200))

    @patch("sharekhan_equities._fetch_yahoo_quote")
    def test_missing_sharekhan_price_is_replaced_by_market_quote(self, fetch):
        fetch.return_value = (200.0, 1797595200)
        holding = _normalize_holding({
            "tradingSymbol": "EXAMPLE",
            "exchange": "NSE",
            "aval": "5",
            "holdPrice": "150",
        })

        quote_time = _apply_market_quotes([holding])

        self.assertIsNotNone(quote_time)
        self.assertEqual(holding["last_price"], 200)
        self.assertEqual(holding["current_value"], 1000)
        self.assertEqual(holding["gain_loss"], 250)
        self.assertEqual(holding["gain_loss_percentage"], 33.33)
        self.assertTrue(holding["live_price_available"])
        self.assertIn("Yahoo Finance", holding["price_source"])

    @patch("sharekhan_equities._fetch_yahoo_quote")
    def test_quote_failure_keeps_cost_basis_fallback(self, fetch):
        fetch.return_value = (None, None)
        holding = _normalize_holding({
            "tradingSymbol": "EXAMPLE",
            "exchange": "NSE",
            "aval": "5",
            "holdPrice": "150",
        })

        _apply_market_quotes([holding])

        self.assertEqual(holding["current_value"], 750)
        self.assertFalse(holding["live_price_available"])
        self.assertIsNone(holding["price_source"])


if __name__ == "__main__":
    unittest.main()
