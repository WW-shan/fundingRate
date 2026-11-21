"""
Bybit 适配器（监控版）
"""
import ccxt
from .base_exchange import BaseExchange


class BybitAdapter(BaseExchange):
    # Bybit fundingRate 是下期将收取的费率
    funding_rate_semantics = 'upcoming'

    def _init_exchange(self):
        self.exchange = ccxt.bybit(self._ccxt_config())

    @staticmethod
    def _compact_ticker(raw, symbol):
        """Map only fields consumed by the monitor, avoiding CCXT Precise parsing."""
        return {
            'symbol': symbol,
            'timestamp': None,
            'bid': raw.get('bid1Price'),
            'ask': raw.get('ask1Price'),
            'last': raw.get('lastPrice'),
            'baseVolume': raw.get('volume24h'),
            'quoteVolume': raw.get('turnover24h'),
        }

    def _compact_tickers(self, raw_tickers, is_swap):
        results = {}
        for raw in raw_tickers or []:
            market_id = raw.get('symbol') or ''
            if not market_id.endswith('USDT') or market_id == 'USDT':
                continue
            base = market_id[:-4]
            symbol = f'{base}/USDT:USDT' if is_swap else f'{base}/USDT'
            results[symbol] = self._compact_ticker(raw, symbol)
        return results

    def fetch_tickers(self, params=None):
        """Use Bybit V5 ticker payloads without CCXT's per-ticker parser."""
        params = params or {}
        market_type = params.get('type')
        category = None
        if market_type == 'spot':
            category = 'spot'
        elif market_type == 'swap':
            category = 'linear'
        if category:
            response = self.exchange.publicGetV5MarketTickers({'category': category})
            raw_tickers = (response.get('result') or {}).get('list') or []
            return self._compact_tickers(
                raw_tickers,
                is_swap=market_type == 'swap',
            )
        return super().fetch_tickers(params)
