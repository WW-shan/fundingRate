"""
Bitget 适配器（监控版）
"""
import ccxt
from .base_exchange import BaseExchange


class BitgetAdapter(BaseExchange):
    # Bitget fundingRate 是下期将收取的费率
    funding_rate_semantics = 'upcoming'

    def _init_exchange(self):
        cfg = self._ccxt_config()
        cfg['options'] = {'defaultType': 'swap'}
        self.exchange = ccxt.bitget(cfg)

    @staticmethod
    def _compact_ticker(raw, symbol):
        """Map only fields consumed by the monitor, avoiding CCXT Precise parsing."""
        timestamp = raw.get('ts')
        try:
            timestamp = int(timestamp) if timestamp is not None else None
        except (TypeError, ValueError):
            timestamp = None
        return {
            'symbol': symbol,
            'timestamp': timestamp,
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
        """Use compact UTA v3 payloads without CCXT's expensive per-ticker parser."""
        params = params or {}
        market_type = params.get('type')
        category = None
        if market_type == 'spot':
            category = 'SPOT'
        elif market_type == 'swap':
            category = 'USDT-FUTURES'
        if category:
            response = self.exchange.publicUtaGetV3MarketTickers({'category': category})
            return self._compact_tickers(
                response.get('data') or [],
                is_swap=market_type == 'swap',
            )
        return super().fetch_tickers(params)
