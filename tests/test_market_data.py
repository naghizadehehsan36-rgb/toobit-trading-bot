import unittest
from unittest.mock import Mock

from toobit.client import ToobitAPIError
from toobit.market_data import ToobitMarketData


class MarketDataTests(unittest.TestCase):
    def setUp(self):
        self.client = Mock()
        self.market = ToobitMarketData(self.client)

    def test_server_time_validates_response(self):
        self.client._request.return_value = {"serverTime": 1700000000000}
        self.assertEqual(self.market.server_time(), 1700000000000)
        self.client._request.assert_called_once_with("GET", "/api/v1/time")

    def test_tickers_validate_and_use_futures_endpoint(self):
        row = {"s": "BTC-SWAP-USDT", "t": 1, "qv": "1000000", "c": "1", "pcp": "2"}
        self.client._request.return_value = [row]
        self.assertEqual(self.market.contract_tickers_24h(), [row])
        self.client._request.assert_called_once_with(
            "GET", "/quote/v1/contract/ticker/24hr", {"realtimeInterval": "24h"}
        )

    def test_book_tickers_validate_shape(self):
        row = {"s": "BTC-SWAP-USDT", "t": 1, "b": "1", "bq": "2", "a": "1.1", "aq": "3"}
        self.client._request.return_value = [row]
        self.assertEqual(self.market.contract_book_tickers(), [row])

    def test_klines_validate_interval_and_limit(self):
        self.client._request.return_value = []
        self.assertEqual(self.market.klines("BTC-SWAP-USDT", start_time_ms=1000, end_time_ms=2000), [])
        self.assertEqual(
            self.market.klines("BTC-SWAP-USDT", interval="12h", limit=1000,
                               start_time_ms=1000, end_time_ms=2000), []
        )
        with self.assertRaises(ValueError):
            self.market.klines("BTC-SWAP-USDT", interval="2m")
        with self.assertRaises(ValueError):
            self.market.klines("BTC-SWAP-USDT", limit=1001)

    def test_depth_validates_response(self):
        data = {"t": 1, "b": [["1", "2"]], "a": [["1.1", "3"]]}
        self.client._request.return_value = data
        self.assertEqual(self.market.depth("BTC-SWAP-USDT"), data)

    def test_funding_and_open_interest_validate_exchange_fields(self):
        funding = [{"symbol": "BTC-SWAP-USDT", "rate": "0.001", "period": "8H"}]
        self.client._request.return_value = funding
        self.assertEqual(self.market.funding_rates(), funding)
        oi = {"openInterestList": [{"symbol": "BTC-SWAP-USDT", "size": "123"}]}
        self.client._request.return_value = oi
        self.assertEqual(self.market.open_interest("BTC-SWAP-USDT"), oi["openInterestList"][0])

    def test_recent_trades_validates_taker_side_fields(self):
        rows = [{"p": "10", "q": "2", "t": 1700000000000, "ibm": False}]
        self.client._request.return_value = rows
        self.assertEqual(self.market.recent_trades("BTC-SWAP-USDT"), rows)
        self.client._request.assert_called_once_with(
            "GET", "/quote/v1/trades", {"symbol": "BTC-SWAP-USDT", "limit": 60}
        )

    def test_recent_trades_rejects_non_boolean_maker_flag(self):
        self.client._request.return_value = [{"p": "10", "q": "2", "t": 1, "ibm": "false"}]
        with self.assertRaises(ToobitAPIError):
            self.market.recent_trades("BTC-SWAP-USDT")

    def test_malformed_ticker_fails_closed(self):
        self.client._request.return_value = [{"s": "BTC-SWAP-USDT"}]
        with self.assertRaises(ToobitAPIError):
            self.market.contract_tickers_24h()


if __name__ == "__main__":
    unittest.main()
