"""
Binance 适配器（监控版）
"""
import ccxt
from .base_exchange import BaseExchange


class BinanceAdapter(BaseExchange):
    # premiumIndex.lastFundingRate 是当前预测/下期将收取费率（字段名有误导性）。
    # 官方历史结算接口 /fapi/v1/fundingRate 才是上一期已结算值。
    funding_rate_semantics = 'upcoming'
    # 官方文档：fundingInfo 只返回调整过间隔的币种，未返回的默认 8h
    default_funding_interval_ms = 8 * 3600 * 1000

    def _init_exchange(self):
        cfg = self._ccxt_config()
        cfg['options'] = {'defaultType': 'spot'}
        self.exchange = ccxt.binance(cfg)

    @staticmethod
    def _compact_ticker(raw, symbol, is_swap):
        """Map only fields consumed by the monitor, avoiding CCXT Precise parsing."""
        timestamp = raw.get('closeTime')
        try:
            timestamp = int(timestamp) if timestamp is not None else None
        except (TypeError, ValueError):
            timestamp = None
        return {
            'symbol': symbol,
            'timestamp': timestamp,
            'bid': None if is_swap else raw.get('bidPrice'),
            'ask': None if is_swap else raw.get('askPrice'),
            'last': raw.get('lastPrice'),
            'baseVolume': raw.get('volume'),
            'quoteVolume': raw.get('quoteVolume'),
        }

    def _compact_tickers(self, raw_tickers, is_swap):
        results = {}
        for raw in raw_tickers or []:
            market_id = raw.get('symbol') or ''
            if not market_id.endswith('USDT') or market_id == 'USDT':
                continue
            base = market_id[:-4]
            symbol = f'{base}/USDT:USDT' if is_swap else f'{base}/USDT'
            results[symbol] = self._compact_ticker(raw, symbol, is_swap)
        return results

    def fetch_tickers(self, params=None):
        """Use Binance 24h ticker payloads without CCXT's per-ticker parser."""
        params = params or {}
        market_type = params.get('type')
        if market_type == 'spot':
            response = self.exchange.publicGetTicker24hr({})
            return self._compact_tickers(response, is_swap=False)
        if market_type == 'swap':
            response = self.exchange.fapiPublicGetTicker24hr({})
            return self._compact_tickers(response, is_swap=True)
        return super().fetch_tickers(params)
