"""
OKX 适配器（监控版）
"""
import threading

import ccxt
from loguru import logger

from .base_exchange import BaseExchange


class OKXAdapter(BaseExchange):
    # OKX fundingRate 是下期预测费率
    funding_rate_semantics = 'upcoming'

    def _init_exchange(self):
        self.exchange = ccxt.okx(self._ccxt_config())
        self._markets_lock = threading.Lock()
        self._install_safe_load_markets()

    @staticmethod
    def _compact_ticker(raw, symbol, is_swap):
        """Map only fields consumed by the monitor, avoiding CCXT Precise parsing."""
        timestamp = raw.get('ts')
        try:
            timestamp = int(timestamp) if timestamp is not None else None
        except (TypeError, ValueError):
            timestamp = None
        return {
            'symbol': symbol,
            'timestamp': timestamp,
            'bid': raw.get('bidPx'),
            'ask': raw.get('askPx'),
            'last': raw.get('last'),
            # OKX 永续的 vol24h 是合约张数，volCcy24h 才是基础币数量；
            # 现货的 vol24h 是基础币数量，volCcy24h 是计价币成交额。
            'baseVolume': raw.get('volCcy24h') if is_swap else raw.get('vol24h'),
            'quoteVolume': None if is_swap else raw.get('volCcy24h'),
        }

    def _compact_tickers(self, raw_tickers, is_swap):
        results = {}
        suffix = '-USDT-SWAP' if is_swap else '-USDT'
        for raw in raw_tickers or []:
            market_id = raw.get('instId') or ''
            if not market_id.endswith(suffix):
                continue
            base = market_id[:-len(suffix)]
            if not base:
                continue
            symbol = f'{base}/USDT:USDT' if is_swap else f'{base}/USDT'
            results[symbol] = self._compact_ticker(raw, symbol, is_swap)
        return results

    def fetch_tickers(self, params=None):
        """Use OKX market ticker payloads without CCXT's per-ticker parser."""
        params = params or {}
        market_type = params.get('type')
        inst_type = None
        if market_type == 'spot':
            inst_type = 'SPOT'
        elif market_type == 'swap':
            inst_type = 'SWAP'
        if inst_type:
            response = self.exchange.publicGetMarketTickers({'instType': inst_type})
            return self._compact_tickers(
                (response or {}).get('data') or [],
                is_swap=market_type == 'swap',
            )
        return super().fetch_tickers(params)

    def _install_safe_load_markets(self):
        """Filter OKX pre-open instruments with an empty instId.

        ccxt builds markets_by_id with a None key for those instruments and
        then fails while sorting it.  Loading a cleaned market list once avoids
        intermittent fetch_tickers/fetch_funding_rates failures.
        """
        exchange = self.exchange

        def safe_load_markets(reload=False, params=None):
            if isinstance(reload, dict):
                params = reload
                reload = False
            params = params or {}
            with self._markets_lock:
                if exchange.markets and not reload:
                    return exchange.markets
                markets = exchange.fetch_markets(params)
                clean = [m for m in markets if m.get('id') and m.get('symbol')]
                dropped = len(markets) - len(clean)
                if dropped:
                    logger.warning(f"OKX filtered {dropped} malformed market(s) before loading")
                exchange.set_markets(clean)
                return exchange.markets

        exchange.load_markets = safe_load_markets
