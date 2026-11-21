"""
Gate.io 适配器（监控版）
"""
import ccxt
from .base_exchange import BaseExchange


class GateAdapter(BaseExchange):
    # Gate funding_rate 是下期将收取的费率
    funding_rate_semantics = 'upcoming'

    def _init_exchange(self):
        self.exchange = ccxt.gate(self._ccxt_config())

    @staticmethod
    def _first_present(raw, *keys):
        """Return the first non-placeholder value from a native Gate payload."""
        for key in keys:
            value = raw.get(key)
            if value is not None and value != '' and value != 'nan':
                return value
        return None

    @classmethod
    def _compact_ticker(cls, raw, symbol, base_volume_keys, quote_volume_keys):
        """Build only the fields used by the monitor, avoiding CCXT Precise parsing."""
        timestamp = raw.get('t')
        try:
            timestamp = int(timestamp) if timestamp is not None else None
        except (TypeError, ValueError):
            timestamp = None
        return {
            'symbol': symbol,
            'timestamp': timestamp,
            'bid': cls._first_present(raw, 'highest_bid', 'b'),
            'ask': cls._first_present(raw, 'lowest_ask', 'a'),
            'last': cls._first_present(raw, 'last', 'last_price'),
            'baseVolume': cls._first_present(raw, *base_volume_keys),
            'quoteVolume': cls._first_present(raw, *quote_volume_keys),
        }

    def _compact_spot_tickers(self, raw_tickers):
        results = {}
        for raw in raw_tickers or []:
            market_id = raw.get('currency_pair') or ''
            if not market_id.endswith('_USDT'):
                continue
            base = market_id[:-5]
            symbol = f'{base}/USDT'
            results[symbol] = self._compact_ticker(
                raw,
                symbol,
                ('base_volume',),
                ('quote_volume',),
            )
        return results

    def _compact_swap_tickers(self, raw_tickers):
        results = {}
        for raw in raw_tickers or []:
            market_id = raw.get('contract') or ''
            if not market_id.endswith('_USDT'):
                continue
            base = market_id[:-5]
            symbol = f'{base}/USDT:USDT'
            results[symbol] = self._compact_ticker(
                raw,
                symbol,
                ('volume_24h_base',),
                ('volume_24h_quote', 'volume_24h_settle'),
            )
        return results

    def fetch_tickers(self, params=None):
        """Use Gate's native payloads without CCXT's expensive per-ticker parser.

        Gate's spot endpoint returns roughly two thousand USDT pairs plus the
        full futures catalogue. CCXT converts every field through Precise while
        holding the GIL, which can freeze all Python threads on a small host.
        """
        params = params or {}
        market_type = params.get('type')
        if market_type == 'spot':
            response = self.exchange.publicSpotGetTickers({'timezone': 'utc0'})
            return self._compact_spot_tickers(response)
        if market_type == 'swap':
            response = self.exchange.publicFuturesGetSettleTickers({
                'settle': 'usdt',
                'timezone': 'utc0',
            })
            return self._compact_swap_tickers(response)
        return super().fetch_tickers(params)

    def canonical_symbol(self, symbol: str) -> str:
        """Gate 的 symbol 与 CCXT 标准符号可能不一致，需要用 market ID 反推。

        例如 RED_USDT 在 CCXT 中是 RedLang/USDT，直接取 base 会得到 RedLang，
        导致无法与 Binance/OKX 的 RED 对齐。这里用 market ID 的 BASE_QUOTE 结构还原。
        """
        try:
            market = self.exchange.market(symbol)
            market_id = market.get('id') or ''
            if market.get('quote') == 'USDT' and market_id.endswith('_USDT'):
                return f"{market_id[:-5]}/USDT"
        except Exception:
            pass
        return super().canonical_symbol(symbol)
