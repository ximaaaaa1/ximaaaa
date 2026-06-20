#!/usr/bin/env python3
"""
Revival Detector - API Client Module
Handles all external API communications for token data
"""

import os
import asyncio
import aiohttp
import logging
import time
import json
import urllib.parse
from typing import Dict, List, Optional, Any
from datetime import datetime, timedelta
from dotenv import load_dotenv

# Load environment variables
load_dotenv()

# Configure logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

class APIClient:
    def __init__(self):
        """Initialize API client with configuration"""
        self.pump_fun_api_key = os.getenv('PUMP_FUN_API_KEY')
        self.dexscreener_api_key = os.getenv('DEXSCREENER_API_KEY')
        self.coingecko_api_key = os.getenv('COINGECKO_API_KEY')
        self.birdeye_api_key = os.getenv('BIRDEYE_API_KEY')
        self.use_birdeye_api = os.getenv('USE_BIRDEYE_API', '').lower() in {'1', 'true', 'yes', 'on'}
        self.codex_api_key = os.getenv('CODEX_API_KEY')
        self.use_codex_api = os.getenv('USE_CODEX_API', '').lower() in {'1', 'true', 'yes', 'on'}
        self.codex_network_id = int(os.getenv('CODEX_SOLANA_NETWORK_ID', '1399811149'))
        self.use_mock_data = os.getenv('USE_MOCK_DATA', '').lower() in {'1', 'true', 'yes', 'on'}

        # API endpoints - Using free/public alternatives
        self.endpoints = {
            'dexscreener_profiles': 'https://api.dexscreener.com/token-profiles/latest/v1',
            'dexscreener_boosts': 'https://api.dexscreener.com/token-boosts/top/v1',
            'dexscreener_tokens': 'https://api.dexscreener.com/tokens/v1/{chain}/{addresses}',
            'dexscreener_token_pairs': 'https://api.dexscreener.com/token-pairs/v1/{chain}/{address}',
            'dexscreener_orders': 'https://api.dexscreener.com/orders/v1/{chain}/{address}',
            'dexscreener_search': 'https://api.dexscreener.com/latest/dex/search',
            'birdeye_ohlcv': 'https://public-api.birdeye.so/defi/ohlcv',
            'codex_graphql': 'https://graph.codex.io/graphql',
            'geckoterminal_ohlcv': 'https://api.geckoterminal.com/api/v2/networks/{network}/pools/{pool}/ohlcv/{timeframe}',
            'solana_rpc': os.getenv('SOLANA_RPC_URL', 'https://api.mainnet-beta.solana.com'),
            'coingecko_prices': 'https://api.coingecko.com/api/v3/simple/price',
        }

        # HTTP client session
        self.session = None
        # Fallback to free RPC if no API key
        self.use_free_rpc = not self.pump_fun_api_key

        # Cache configuration
        self.token_cache = {}  # address: {data, timestamp}
        self.ath_cache = {}  # pair_address: {data, timestamp}
        self.holder_cache = {}  # token_address: {data, timestamp}
        self.dex_paid_cache = {}  # token_address: {data, timestamp}
        self.cache_ttl = 300  # 5 minutes cache TTL
        self.dex_paid_cache_ttl = int(os.getenv('DEX_PAID_CACHE_TTL', '86400'))

        # Request configuration
        self.session_timeout = aiohttp.ClientTimeout(total=30)
        self.max_retries = 3
        self.headers = {
            'Accept': 'application/json',
            'User-Agent': 'Mozilla/5.0 RevivalDetector/1.0'
        }
        self.require_ath_filter = os.getenv('REQUIRE_ATH_FILTER', 'true').lower() in {'1', 'true', 'yes', 'on'}
        self.min_ath_market_cap = float(os.getenv('MIN_ATH_MARKET_CAP', '100000'))
        self.min_drop_from_ath = float(os.getenv('MIN_DROP_FROM_ATH', '70'))
        self.min_liquidity = float(os.getenv('MIN_LIQUIDITY', '1000'))
        self.min_volume_24h = float(os.getenv('MIN_VOLUME_24H', '10000'))
        self.min_buy_sell_ratio = float(os.getenv('MIN_BUY_SELL_RATIO', '1.0'))
        self.ath_lookup_limit = int(os.getenv('ATH_LOOKUP_LIMIT', '2'))
        self.holder_lookup_limit = int(os.getenv('HOLDER_LOOKUP_LIMIT', '2'))
        self.dex_paid_lookup_limit = int(os.getenv('DEX_PAID_LOOKUP_LIMIT', '5'))
        self.health = {}
        self.rate_limited_until = {}
        self.rate_limit_cooldown_seconds = int(os.getenv('API_429_COOLDOWN', '900'))
        self.birdeye_rate_limit_cooldown_seconds = int(os.getenv('BIRDEYE_429_COOLDOWN', '75'))
        self.monthly_limit_cooldown_seconds = int(os.getenv('API_MONTHLY_LIMIT_COOLDOWN', '86400'))

    def _source_from_url(self, url: str) -> str:
        for source in (
            'dexscreener',
            'birdeye',
            'codex',
            'geckoterminal',
            'solana',
            'coingecko',
        ):
            if source in url.lower():
                return source
        return 'api'

    def _mark_health(self, source: str, ok: bool, detail: str = ""):
        item = self.health.setdefault(source, {"ok": True, "errors": 0, "last_error": "", "last_ok_at": None, "last_error_at": None, "paused_until": None})
        if ok:
            item["ok"] = True
            item["last_ok_at"] = datetime.utcnow().isoformat()
            item["paused_until"] = None
            return
        item["ok"] = False
        item["errors"] = int(item.get("errors") or 0) + 1
        item["last_error"] = detail[:180]
        item["last_error_at"] = datetime.utcnow().isoformat()

    def _set_rate_limit_pause(self, source: str, seconds: Optional[int] = None):
        pause_seconds = seconds or self.rate_limit_cooldown_seconds
        until = time.time() + pause_seconds
        self.rate_limited_until[source] = until
        item = self.health.setdefault(source, {"ok": False, "errors": 0, "last_error": "", "last_ok_at": None, "last_error_at": None, "paused_until": None})
        item["ok"] = False
        item["paused_until"] = datetime.utcfromtimestamp(until).isoformat()

    def _is_monthly_limit_error(self, detail: Any) -> bool:
        text = json.dumps(detail, default=str).lower()
        return "monthly limit" in text or "exceeded" in text or "upgrade your plan" in text

    def _is_rate_limited(self, source: str) -> bool:
        return time.time() < float(self.rate_limited_until.get(source) or 0)

    async def initialize(self):
        """Initialize HTTP session"""
        if not self.session or self.session.closed:
            self.session = aiohttp.ClientSession()
            logger.info("API Client initialized")

    async def _ensure_session(self):
        if not self.session or self.session.closed:
            await self.initialize()

    async def close(self):
        """Close HTTP session"""
        if self.session:
            await self.session.close()
            logger.info("API Client closed")

    async def _get_json(self, url: str, **kwargs) -> Any:
        await self._ensure_session()

        params = kwargs.pop('params', None)
        source = self._source_from_url(url)
        if self._is_rate_limited(source):
            return {'rate_limited': True, 'paused': True}
        for attempt in range(self.max_retries):
            try:
                async with self.session.get(
                    url,
                    params=params,
                    headers=self.headers,
                    timeout=self.session_timeout,
                    **kwargs
                ) as response:
                    if response.status == 200:
                        self._mark_health(source, True)
                        return await response.json()

                    logger.error(f"GET {url} failed: {response.status}")
                    self._mark_health(source, False, f"GET failed {response.status}")
                    if response.status == 429:
                        self._set_rate_limit_pause(source)
                        return {'rate_limited': True}
                    if response.status in {429, 500, 502, 503, 504} and attempt < self.max_retries - 1:
                        await asyncio.sleep(2 ** attempt)
                        continue
                    return None
            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                logger.error(f"GET {url} error (attempt {attempt + 1}): {str(e)}")
                self._mark_health(source, False, str(e))
                if attempt < self.max_retries - 1:
                    await asyncio.sleep(2 ** attempt)
                    continue
                return None
            except Exception as e:
                logger.error(f"Unexpected GET {url} error: {str(e)}")
                self._mark_health(source, False, str(e))
                return None

        return None

    async def _post_json(self, url: str, payload: Dict) -> Any:
        await self._ensure_session()
        source = self._source_from_url(url)
        if self._is_rate_limited(source):
            return {'rate_limited': True, 'paused': True}

        try:
            async with self.session.post(
                url,
                json=payload,
                headers={**self.headers, 'Content-Type': 'application/json'},
                timeout=self.session_timeout
            ) as response:
                if response.status == 200:
                    self._mark_health(source, True)
                    return await response.json()
                logger.error(f"POST {url} failed: {response.status}")
                self._mark_health(source, False, f"POST failed {response.status}")
                if response.status == 429:
                    self._set_rate_limit_pause(source)
                    return {'rate_limited': True}
                return None
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            logger.error(f"POST {url} error: {str(e)}")
            self._mark_health(source, False, str(e))
            return None
        except Exception as e:
            logger.error(f"Unexpected POST {url} error: {str(e)}")
            self._mark_health(source, False, str(e))
            return None

    async def _get_birdeye_json(self, url: str, **kwargs) -> Any:
        if not self.birdeye_api_key:
            return None
        if self._is_rate_limited('birdeye'):
            return {'rate_limited': True, 'paused': True}

        await self._ensure_session()
        params = kwargs.pop('params', None)
        headers = {
            **self.headers,
            'X-API-KEY': self.birdeye_api_key,
            'x-chain': 'solana'
        }

        try:
            async with self.session.get(
                url,
                params=params,
                headers=headers,
                timeout=self.session_timeout,
                **kwargs
            ) as response:
                data = await response.json(content_type=None)
                if response.status == 200 and isinstance(data, dict) and data.get('success') is not False:
                    self._mark_health('birdeye', True)
                    return data

                if isinstance(data, dict):
                    detail = data.get('message') or data.get('errors') or data
                else:
                    detail = data
                logger.error(f"Birdeye GET failed: {response.status} {detail}")
                self._mark_health('birdeye', False, f"{response.status} {detail}")
                if response.status == 429:
                    self._set_rate_limit_pause('birdeye', self.birdeye_rate_limit_cooldown_seconds)
                    return {'rate_limited': True}
                if response.status in {401, 403} and self._is_monthly_limit_error(detail):
                    self._set_rate_limit_pause('birdeye', self.monthly_limit_cooldown_seconds)
                    return {'rate_limited': True, 'monthly_limit': True}
                return None
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            logger.error(f"Birdeye GET error: {str(e)}")
            self._mark_health('birdeye', False, str(e))
            return None
        except Exception as e:
            logger.error(f"Unexpected Birdeye GET error: {str(e)}")
            self._mark_health('birdeye', False, str(e))
            return None

    async def _post_graphql(self, query: str, variables: Optional[Dict] = None) -> Any:
        if not self.codex_api_key:
            return None
        if self._is_rate_limited('codex'):
            return {'rate_limited': True, 'paused': True}

        await self._ensure_session()
        payload = {'query': query, 'variables': variables or {}}
        headers = {
            **self.headers,
            'Content-Type': 'application/json',
            'Authorization': self.codex_api_key
        }

        try:
            async with self.session.post(
                self.endpoints['codex_graphql'],
                json=payload,
                headers=headers,
                timeout=self.session_timeout
            ) as response:
                data = await response.json(content_type=None)
                if response.status == 200 and not data.get('errors'):
                    self._mark_health('codex', True)
                    return data.get('data')

                logger.error(f"Codex GraphQL failed: {response.status} {data.get('errors')}")
                self._mark_health('codex', False, f"{response.status} {data.get('errors')}")
                if response.status == 403 and self._is_monthly_limit_error(data.get('errors')):
                    self._set_rate_limit_pause('codex', self.monthly_limit_cooldown_seconds)
                    return {'rate_limited': True, 'monthly_limit': True}
                if response.status == 429:
                    self._set_rate_limit_pause('codex')
                    return {'rate_limited': True}
                return None
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            logger.error(f"Codex GraphQL error: {str(e)}")
            self._mark_health('codex', False, str(e))
            return None
        except Exception as e:
            logger.error(f"Unexpected Codex GraphQL error: {str(e)}")
            self._mark_health('codex', False, str(e))
            return None

    async def fetch_pump_fun_tokens(self, chain: str = 'solana', limit: int = 100) -> List[Dict]:
        """
        Fetch recent Solana tokens from DexScreener public endpoints.
        Args:
            chain: Blockchain name (solana, base, etc.)
            limit: Maximum number of tokens to fetch
        Returns:
            List of token data dictionaries
        """
        tokens_by_address = {}

        for endpoint_name, source in [
            ('dexscreener_profiles', 'profile'),
            ('dexscreener_boosts', 'boost')
        ]:
            data = await self._get_json(self.endpoints[endpoint_name])
            if isinstance(data, dict) and data.get('rate_limited'):
                logger.warning("DexScreener seed source is rate limited; pausing seed scan")
                break
            if not isinstance(data, list):
                continue

            for item in data:
                if item.get('chainId') != chain:
                    continue
                address = item.get('tokenAddress')
                if not address:
                    continue
                tokens_by_address[address] = {
                    'address': address,
                    'chain': chain,
                    'name': item.get('description') or source,
                    'symbol': '',
                    'dex_paid': source == 'boost' or bool(item.get('url')),
                    'source': source,
                    'url': item.get('url'),
                    'boost_amount': item.get('amount') or item.get('totalAmount') or 0,
                    'description': item.get('description', '')
                }
                if len(tokens_by_address) >= limit:
                    break

        tokens = list(tokens_by_address.values())[:limit]
        if tokens:
            logger.info(f"Fetched {len(tokens)} seed tokens from DexScreener")
            return tokens

        if self.use_mock_data:
            logger.warning("DexScreener sources failed, returning mock data")
            return self._generate_mock_token_data(limit)

        logger.warning("DexScreener sources returned no token data")
        return []
    async def fetch_token_details(self, token_address: str, chain: str = 'solana') -> Optional[Dict]:
        """
        Fetch detailed information about a specific token using free alternatives
        Args:
            token_address: Token contract address
            chain: Blockchain name
        Returns:
            Token details dictionary or None if failed
        """
        await self._ensure_session()

        # Check cache first
        cached = self.token_cache.get(token_address)
        if cached and (time.time() - cached['timestamp']) < self.cache_ttl:
            logger.info(f"Cache hit for token {token_address}")
            return cached['data']

        url = self.endpoints['dexscreener_tokens'].format(chain=chain, addresses=token_address)
        pairs = await self._get_json(url)
        if isinstance(pairs, dict) and pairs.get('rate_limited'):
            logger.info("Skipping token details for %s: DexScreener rate limited", token_address)
            return None
        if isinstance(pairs, list) and pairs:
            best_pair = self._select_best_pair(pairs)
            result = self._normalize_dexscreener_pair(best_pair, token_address)
            self.token_cache[token_address] = {
                'data': result,
                'timestamp': time.time()
            }
            logger.info(f"Fetched DexScreener details for token {token_address}")
            return result

        if self.use_mock_data:
            logger.warning("DexScreener details failed, returning mock data")
            return self._generate_mock_token_details(token_address)

        logger.warning("DexScreener returned no token details")
        return None
    def _generate_mock_token_data(self, count: int = 10) -> List[Dict]:
        """
        Generate mock token data for testing when APIs fail
        Args:
            count: Number of mock tokens to generate
        Returns:
            List of mock token dictionaries
        """
        mock_tokens = []
        base_names = ["SOL", "BONK", "WIF", "POPCAT", "MEW", "BOOK", "CAT", "DOG", "FROG", "BIRD"]

        for i in range(count):
            mock_tokens.append({
                'address': f"{'0x' if i % 2 == 0 else 'A'}{'0' * (40 - len(str(i)))}{i}",
                'chain': 'solana',
                'name': f"{base_names[i % len(base_names)]} Revival",
                'symbol': f"{base_names[i % len(base_names)]}R",
                'price': 0.001 * (i + 1),
                'volume_24h': 10000 + (i * 5000),
                'holders': 200 + (i * 50),
                'liquidity': 50000 + (i * 10000),
                'ath_drop_percent': 75 + (i % 10),
                'dex_paid': True,
                'whale_percent': 15 - (i % 5),
                'created_at': (datetime.utcnow() - timedelta(days=i)).isoformat()
            })

        return mock_tokens

    def _generate_mock_token_details(self, token_address: str) -> Dict:
        """
        Generate mock token details for testing
        Args:
            token_address: Token address to use
        Returns:
            Mock token details dictionary
        """
        return {
            'address': token_address,
            'chain': 'solana',
            'name': "Mock Token",
            'symbol': "MOCK",
            'price': 0.0015,
            'volume_24h': 50000,
            'holders': 250,
            'liquidity': 75000,
            'ath_drop_percent': 78,
            'dex_paid': True,
            'whale_percent': 12,
            'buys_24h': 150,
            'sells_24h': 100,
            'buy_sell_ratio': 1.5,
            'timestamp': datetime.utcnow().isoformat()
        }

    def _select_best_pair(self, pairs: List[Dict]) -> Dict:
        def score(pair: Dict) -> float:
            liquidity = self._to_float((pair.get('liquidity') or {}).get('usd'), 0)
            volume = self._to_float((pair.get('volume') or {}).get('h24'), 0)
            return liquidity + volume

        return max(pairs, key=score)

    def _normalize_dexscreener_pair(self, pair: Dict, token_address: str = '') -> Dict:
        base_token = pair.get('baseToken') or {}
        quote_token = pair.get('quoteToken') or {}
        volume = pair.get('volume') or {}
        liquidity = pair.get('liquidity') or {}
        txns = pair.get('txns') or {}
        price_change = pair.get('priceChange') or {}
        h24_txns = txns.get('h24') or {}
        info = pair.get('info') or {}

        address = token_address or base_token.get('address') or quote_token.get('address')
        buys = self._to_float(h24_txns.get('buys'), 0)
        sells = self._to_float(h24_txns.get('sells'), 0)

        return {
            'address': address,
            'chain': pair.get('chainId', 'solana'),
            'name': base_token.get('name', 'Unknown'),
            'symbol': base_token.get('symbol', '???'),
            'price': self._to_float(pair.get('priceUsd'), 0),
            'volume_24h': self._to_float(volume.get('h24'), 0),
            'volume_6h': self._to_float(volume.get('h6'), 0),
            'volume_1h': self._to_float(volume.get('h1'), 0),
            'liquidity': self._to_float(liquidity.get('usd'), 0),
            'market_cap': self._to_float(pair.get('marketCap'), 0),
            'fdv': self._to_float(pair.get('fdv'), 0),
            'buys_24h': buys,
            'sells_24h': sells,
            'buy_sell_ratio': buys / sells if sells > 0 else (float('inf') if buys > 0 else 0),
            'price_change_h1': self._to_float(price_change.get('h1'), 0),
            'price_change_h6': self._to_float(price_change.get('h6'), 0),
            'price_change_h24': self._to_float(price_change.get('h24'), 0),
            'pair_address': pair.get('pairAddress'),
            'dex_id': pair.get('dexId'),
            'is_pump_fun': pair.get('dexId') == 'pumpfun' or str(address).lower().endswith('pump'),
            'url': pair.get('url'),
            'chart_image_url': None,
            'pair_created_at': pair.get('pairCreatedAt'),
            'timestamp': datetime.utcnow().isoformat()
        }

    async def fetch_dex_paid_status(self, token_address: str, chain: str = 'solana') -> Dict:
        cached = self.dex_paid_cache.get(token_address)
        if cached and (time.time() - cached['timestamp']) < self.dex_paid_cache_ttl:
            return cached['data']

        url = self.endpoints['dexscreener_orders'].format(chain=chain, address=token_address)
        data = await self._get_json(url)
        orders = []
        boosts = []

        if isinstance(data, dict):
            orders = data.get('orders') or []
            boosts = data.get('boosts') or []
        elif isinstance(data, list):
            orders = data

        approved_orders = [
            order for order in orders
            if order.get('status') == 'approved'
        ]

        result = {
            'dex_paid': bool(approved_orders or boosts),
            'dex_paid_orders': len(approved_orders),
            'boosts': len(boosts)
        }
        self.dex_paid_cache[token_address] = {'data': result, 'timestamp': time.time()}
        return result

    async def fetch_ath_data(self, token: Dict) -> Dict:
        pair_address = token.get('pair_address')
        current_price = self._to_float(token.get('price'), 0)
        market_cap = self._to_float(token.get('market_cap') or token.get('fdv'), 0)
        token_address = token.get('address')
        if current_price <= 0:
            return {
                'ath_available': False,
                'ath_error': 'missing current price'
            }

        cache_key = pair_address or token_address
        cached = self.ath_cache.get(cache_key)
        if cached and (time.time() - cached['timestamp']) < self.cache_ttl:
            return cached['data']

        if self.use_codex_api and self.codex_api_key and token_address:
            codex_result = await self.fetch_codex_ath_data(token)
            if codex_result.get('ath_available'):
                self.ath_cache[cache_key] = {
                    'data': codex_result,
                    'timestamp': time.time()
                }
                return codex_result

        if self.use_birdeye_api and self.birdeye_api_key and token_address:
            birdeye_result = await self.fetch_birdeye_ath_data(token)
            if birdeye_result.get('ath_available'):
                self.ath_cache[cache_key] = {
                    'data': birdeye_result,
                    'timestamp': time.time()
                }
                return birdeye_result

        if not pair_address:
            return {
                'ath_available': False,
                'ath_error': 'missing pair address'
            }

        ath_result = None
        for timeframe, limit in [('hour', 1000), ('day', 365)]:
            url = self.endpoints['geckoterminal_ohlcv'].format(
                network='solana',
                pool=pair_address,
                timeframe=timeframe
            )
            data = await self._get_json(
                url,
                params={
                    'aggregate': 1,
                    'limit': limit,
                    'currency': 'usd',
                    'token': 'base'
                }
            )
            if isinstance(data, dict) and data.get('rate_limited'):
                ath_result = {
                    'ath_available': False,
                    'ath_error': 'GeckoTerminal free API rate limited'
                }
                break

            ohlcv = (((data or {}).get('data') or {}).get('attributes') or {}).get('ohlcv_list') or []
            if not ohlcv:
                continue

            highs = [self._to_float(row[2], 0) for row in ohlcv if len(row) >= 3]
            highs = [price for price in highs if price > 0]
            if not highs:
                continue

            chart_ohlcv = self._normalize_ohlcv_rows(ohlcv[-120:])
            closes = [item['close'] for item in chart_ohlcv if item.get('close', 0) > 0]
            closes = [price for price in closes if price > 0]

            ath_price = max(highs)
            drop_from_ath = ((ath_price - current_price) / ath_price * 100) if ath_price > 0 else 0
            estimated_supply = market_cap / current_price if current_price > 0 and market_cap > 0 else 0
            ath_market_cap = ath_price * estimated_supply if estimated_supply > 0 else 0
            chart_image_url = self._build_quickchart_url(token, closes)
            ath_result = {
                'ath_available': True,
                'ath_price': ath_price,
                'ath_market_cap': ath_market_cap,
                'drop_from_ath': max(drop_from_ath, 0),
                'ath_timeframe': timeframe,
                'ath_points': len(ohlcv),
                'chart_ohlcv': chart_ohlcv,
                'chart_image_url': chart_image_url
            }
            break

        if not ath_result:
            ath_result = {
                'ath_available': False,
                'ath_error': 'no free GeckoTerminal OHLCV data or rate limited'
            }

        self.ath_cache[cache_key] = {
            'data': ath_result,
            'timestamp': time.time()
        }
        return ath_result

    async def fetch_birdeye_ath_data(self, token: Dict) -> Dict:
        token_address = token.get('address')
        current_price = self._to_float(token.get('price'), 0)
        market_cap = self._to_float(token.get('market_cap') or token.get('fdv'), 0)
        if not token_address or current_price <= 0:
            return {
                'ath_available': False,
                'ath_error': 'missing token address or current price'
            }

        now = int(time.time())
        all_highs = []
        chart_ohlcv = []
        points = 0
        used_type = None

        for candle_type, lookback_seconds in [('1H', 180 * 24 * 60 * 60), ('1D', 730 * 24 * 60 * 60)]:
            data = await self._get_birdeye_json(
                self.endpoints['birdeye_ohlcv'],
                params={
                    'address': token_address,
                    'type': candle_type,
                    'time_from': max(0, now - lookback_seconds),
                    'time_to': now
                }
            )
            if isinstance(data, dict) and data.get('rate_limited'):
                return {
                    'ath_available': False,
                    'ath_error': 'Birdeye API rate limited'
                }

            rows = ((data or {}).get('data') or {}).get('items') or []
            normalized = self._normalize_birdeye_ohlcv_rows(rows)
            highs = [item['high'] for item in normalized if item.get('high', 0) > 0]
            if not highs:
                continue

            all_highs.extend(highs)
            points += len(highs)
            if not chart_ohlcv:
                chart_ohlcv = normalized[-120:]
                used_type = candle_type

        if not all_highs:
            return {
                'ath_available': False,
                'ath_error': 'no Birdeye OHLCV data'
            }

        ath_price = max(all_highs)
        drop_from_ath = ((ath_price - current_price) / ath_price * 100) if ath_price > 0 else 0
        estimated_supply = market_cap / current_price if current_price > 0 and market_cap > 0 else 0
        ath_market_cap = ath_price * estimated_supply if estimated_supply > 0 else 0
        chart_closes = [item['close'] for item in chart_ohlcv if item.get('close', 0) > 0]
        chart_image_url = self._build_quickchart_url(token, chart_closes)

        return {
            'ath_available': True,
            'ath_price': ath_price,
            'ath_market_cap': ath_market_cap,
            'drop_from_ath': max(drop_from_ath, 0),
            'ath_timeframe': f'birdeye:{used_type or "mixed"}',
            'ath_points': points,
            'chart_ohlcv': chart_ohlcv,
            'chart_image_url': chart_image_url
        }

    async def fetch_codex_ath_data(self, token: Dict) -> Dict:
        token_address = token.get('address')
        current_price = self._to_float(token.get('price'), 0)
        market_cap = self._to_float(token.get('market_cap') or token.get('fdv'), 0)
        if not token_address or current_price <= 0:
            return {
                'ath_available': False,
                'ath_error': 'missing token address or current price'
            }

        now = int(time.time())
        symbol = f"{token_address}:{self.codex_network_id}"
        query = """
        query TokenBars($symbol: String!, $from: Int!, $to: Int!, $resolution: String!) {
          getTokenBars(
            symbol: $symbol
            from: $from
            to: $to
            resolution: $resolution
            countback: 1500
            removeLeadingNullValues: true
            removeEmptyBars: true
          ) {
            o
            h
            l
            c
            t
            s
          }
        }
        """

        all_highs = []
        chart_closes = []
        chart_ohlcv = []
        points = 0
        used_resolution = None
        for resolution, start in [('60', now - 180 * 24 * 60 * 60), ('1D', 0)]:
            data = await self._post_graphql(
                query,
                {
                    'symbol': symbol,
                    'from': start,
                    'to': now,
                    'resolution': resolution
                }
            )
            if isinstance(data, dict) and data.get('rate_limited'):
                return {
                    'ath_available': False,
                    'ath_error': 'Codex API rate limited'
                }

            bars = (data or {}).get('getTokenBars') or {}
            opens = [self._to_float(value, 0) for value in bars.get('o') or []]
            highs = [self._to_float(value, 0) for value in bars.get('h') or []]
            lows = [self._to_float(value, 0) for value in bars.get('l') or []]
            closes = [self._to_float(value, 0) for value in bars.get('c') or []]
            volumes = []
            times = bars.get('t') or []
            highs = [price for price in highs if price > 0]
            if not highs:
                continue

            all_highs.extend(highs)
            if not chart_closes:
                chart_ohlcv = self._zip_ohlcv(opens, highs, lows, closes, volumes, times)[-120:]
                chart_closes = [item['close'] for item in chart_ohlcv]
                used_resolution = resolution
            points += len(highs)

        if not all_highs:
            return {
                'ath_available': False,
                'ath_error': 'no Codex OHLCV data'
            }

        ath_price = max(all_highs)
        drop_from_ath = ((ath_price - current_price) / ath_price * 100) if ath_price > 0 else 0
        estimated_supply = market_cap / current_price if current_price > 0 and market_cap > 0 else 0
        ath_market_cap = ath_price * estimated_supply if estimated_supply > 0 else 0
        chart_image_url = self._build_quickchart_url(token, chart_closes)

        return {
            'ath_available': True,
            'ath_price': ath_price,
            'ath_market_cap': ath_market_cap,
            'drop_from_ath': max(drop_from_ath, 0),
            'ath_timeframe': f'codex:{used_resolution or "mixed"}',
            'ath_points': points,
            'chart_ohlcv': chart_ohlcv,
            'chart_image_url': chart_image_url
        }

    def _normalize_ohlcv_rows(self, rows: List[List[float]]) -> List[Dict]:
        result = []
        for row in reversed(rows):
            if len(row) < 5:
                continue
            result.append({
                'time': row[0],
                'open': self._to_float(row[1], 0),
                'high': self._to_float(row[2], 0),
                'low': self._to_float(row[3], 0),
                'close': self._to_float(row[4], 0),
                'volume': self._to_float(row[5], 0) if len(row) > 5 else 0,
            })
        return result

    def _normalize_birdeye_ohlcv_rows(self, rows: List[Dict]) -> List[Dict]:
        result = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            high = self._to_float(row.get('h') or row.get('high'), 0)
            close = self._to_float(row.get('c') or row.get('close'), 0)
            if high <= 0 or close <= 0:
                continue
            result.append({
                'time': row.get('unixTime') or row.get('time') or row.get('t') or len(result),
                'open': self._to_float(row.get('o') or row.get('open'), close),
                'high': high,
                'low': self._to_float(row.get('l') or row.get('low'), close),
                'close': close,
                'volume': self._to_float(row.get('v') or row.get('volume') or row.get('volumeUsd'), 0),
            })
        return sorted(result, key=lambda item: self._to_float(item.get('time'), 0))

    def _zip_ohlcv(self, opens, highs, lows, closes, volumes, times) -> List[Dict]:
        size = min(len(opens), len(highs), len(lows), len(closes))
        result = []
        for idx in range(size):
            result.append({
                'time': times[idx] if idx < len(times) else idx,
                'open': opens[idx],
                'high': highs[idx],
                'low': lows[idx],
                'close': closes[idx],
                'volume': volumes[idx] if idx < len(volumes) else 0,
            })
        return result

    def _build_quickchart_url(self, token: Dict, closes: List[float]) -> Optional[str]:
        if len(closes) < 2:
            return None

        labels = list(range(1, len(closes) + 1))
        symbol = token.get('symbol') or token.get('name') or 'Token'
        config = {
            'type': 'line',
            'data': {
                'labels': labels,
                'datasets': [{
                    'label': f'{symbol} price',
                    'data': closes,
                    'borderColor': '#16a34a',
                    'backgroundColor': 'rgba(22, 163, 74, 0.12)',
                    'fill': True,
                    'pointRadius': 0,
                    'borderWidth': 2,
                    'tension': 0.18
                }]
            },
            'options': {
                'title': {'display': True, 'text': f'{symbol} revival chart'},
                'legend': {'display': False},
                'scales': {
                    'xAxes': [{'display': False}],
                    'yAxes': [{'ticks': {'beginAtZero': False}}]
                }
            }
        }
        encoded = urllib.parse.quote(json.dumps(config, separators=(',', ':')))
        return f'https://quickchart.io/chart?width=900&height=500&backgroundColor=white&c={encoded}'

    async def fetch_holder_risk(self, token_address: str) -> Dict:
        cached = self.holder_cache.get(token_address)
        if cached and (time.time() - cached['timestamp']) < self.cache_ttl:
            return cached['data']

        supply_payload = {
            'jsonrpc': '2.0',
            'id': 1,
            'method': 'getTokenSupply',
            'params': [token_address]
        }
        supply_data = await self._post_json(self.endpoints['solana_rpc'], supply_payload)
        if isinstance(supply_data, dict) and supply_data.get('rate_limited'):
            result = {
                'holder_data_available': False,
                'holder_error': 'Solana free RPC rate limited'
            }
            self.holder_cache[token_address] = {'data': result, 'timestamp': time.time()}
            return result

        supply = self._to_float(
            (((supply_data or {}).get('result') or {}).get('value') or {}).get('uiAmount'),
            0
        )
        if supply <= 0:
            result = {
                'holder_data_available': False,
                'holder_error': 'token supply unavailable'
            }
            self.holder_cache[token_address] = {'data': result, 'timestamp': time.time()}
            return result

        largest_payload = {
            'jsonrpc': '2.0',
            'id': 1,
            'method': 'getTokenLargestAccounts',
            'params': [token_address]
        }
        largest_data = await self._post_json(self.endpoints['solana_rpc'], largest_payload)
        if isinstance(largest_data, dict) and largest_data.get('rate_limited'):
            result = {
                'holder_data_available': False,
                'holder_error': 'Solana free RPC rate limited',
                'supply': supply
            }
            self.holder_cache[token_address] = {'data': result, 'timestamp': time.time()}
            return result

        accounts = (((largest_data or {}).get('result') or {}).get('value') or [])
        top_amount = self._to_float(accounts[0].get('uiAmount'), 0) if accounts else 0
        whale_percent = (top_amount / supply * 100) if supply > 0 else 0
        result = {
            'holder_data_available': True,
            'holders': None,
            'holders_available': False,
            'supply': supply,
            'largest_holder_percent': whale_percent,
            'whale_percent': whale_percent,
            'whale_ok': whale_percent < 25 if whale_percent else None,
            'top_holder_count_checked': len(accounts)
        }
        self.holder_cache[token_address] = {'data': result, 'timestamp': time.time()}
        return result

    async def fetch_dexscreener_data(self, token_address: str, chain: str = 'solana') -> Optional[Dict]:
        """
        Fetch token data from DexScreener
        Args:
            token_address: Token contract address
            chain: Blockchain name
        Returns:
            Token data dictionary or None if failed
        """
        url = self.endpoints['dexscreener_token_pairs'].format(chain=chain, address=token_address)
        pairs = await self._get_json(url)
        if isinstance(pairs, list) and pairs:
            logger.info(f"Fetched DexScreener pairs for {token_address}")
            return self._select_best_pair(pairs)
        return None

    async def fetch_historical_prices(self, token_address: str, days: int = 7) -> List[Dict]:
        """
        Fetch historical price data for a token
        Args:
            token_address: Token contract address
            days: Number of days of history to fetch
        Returns:
            List of historical price points
        """
        # This would be implemented with a specific API that provides historical data
        # For now, return mock data
        logger.info(f"Fetching historical prices for {token_address} (mock data)")
        return self._generate_mock_historical_data(days)

    async def scan_for_revival_candidates(self) -> List[Dict]:
        """
        Scan for potential revival candidates based on our criteria
        Returns:
            List of tokens that match revival criteria
        """
        # Fetch recent/boosted Solana tokens and hydrate them with DexScreener pair data.
        tokens = await self.fetch_pump_fun_tokens(limit=500)
        if not tokens:
            return []

        candidates = []
        ath_lookups = 0
        holder_lookups = 0
        dex_paid_lookups = 0
        for chunk_start in range(0, len(tokens), 30):
            chunk = tokens[chunk_start:chunk_start + 30]
            addresses = [token['address'] for token in chunk if token.get('address')]
            if not addresses:
                continue

            url = self.endpoints['dexscreener_tokens'].format(
                chain='solana',
                addresses=','.join(addresses)
            )
            pairs = await self._get_json(url)
            if isinstance(pairs, dict) and pairs.get('rate_limited'):
                logger.warning("DexScreener token hydration rate limited; stopping scan early")
                break
            if not isinstance(pairs, list):
                continue

            best_pair_by_token = {}
            for pair in pairs:
                base_address = (pair.get('baseToken') or {}).get('address')
                if not base_address:
                    continue
                current = best_pair_by_token.get(base_address)
                if not current or self._pair_score(pair) > self._pair_score(current):
                    best_pair_by_token[base_address] = pair

            seed_by_address = {token['address']: token for token in chunk if token.get('address')}
            for address, pair in best_pair_by_token.items():
                details = self._normalize_dexscreener_pair(pair, address)
                paid_cached = self.dex_paid_cache.get(address)
                if paid_cached or dex_paid_lookups < self.dex_paid_lookup_limit:
                    paid_status = await self.fetch_dex_paid_status(address)
                    if not paid_cached:
                        dex_paid_lookups += 1
                else:
                    paid_status = {
                        'dex_paid': False,
                        'dex_paid_limited': True,
                        'dex_paid_error': 'DEX paid lookup skipped to protect free API limits'
                    }
                details.update(paid_status)
                score, reasons, data_gaps = self._score_revival_candidate(details)
                details['revival_score'] = score
                details['signal_reasons'] = reasons
                details['data_gaps'] = data_gaps
                merged = {**seed_by_address.get(address, {}), **details}

                if self._meets_basic_revival_criteria(merged) and ath_lookups < self.ath_lookup_limit:
                    ath_data = await self.fetch_ath_data(merged)
                    merged.update(ath_data)
                    ath_lookups += 1
                    if ath_data.get('ath_available'):
                        merged['data_gaps'] = [
                            gap for gap in merged.get('data_gaps', [])
                            if 'ATH/drop' not in gap
                        ]

                if self._meets_basic_revival_criteria(merged) and holder_lookups < self.holder_lookup_limit:
                    holder_data = await self.fetch_holder_risk(address)
                    merged.update(holder_data)
                    holder_lookups += 1
                    if holder_data.get('holder_data_available'):
                        merged['data_gaps'] = [
                            gap for gap in merged.get('data_gaps', [])
                            if 'whale supply' not in gap
                        ]

                if self._meets_basic_revival_criteria(merged):
                    merged['alert_ready'] = self.has_confirmed_ath_revival(merged)
                    merged['signal_grade'] = self.signal_grade(merged)
                    candidates.append(merged)

        ready_count = sum(1 for token in candidates if token.get('alert_ready'))
        logger.info(f"Found {len(candidates)} monitoring candidates, {ready_count} alert-ready")
        return candidates

    def _pair_score(self, pair: Dict) -> float:
        liquidity = self._to_float((pair.get('liquidity') or {}).get('usd'), 0)
        volume = self._to_float((pair.get('volume') or {}).get('h24'), 0)
        return liquidity + volume

    def _meets_revival_criteria(self, token: Dict) -> bool:
        """
        Check if token meets our revival detection criteria
        Args:
            token: Token data dictionary
        Returns:
            True if token meets criteria, False otherwise
        """
        basic_match = self._meets_basic_revival_criteria(token)
        if not basic_match:
            return False

        if not self.require_ath_filter:
            return True

        return self.has_confirmed_ath_revival(token)

    def has_confirmed_ath_revival(self, token: Dict) -> bool:
        return (
            token.get('ath_available') is True
            and self._to_float(token.get('ath_market_cap'), 0) >= self.min_ath_market_cap
            and self._to_float(token.get('drop_from_ath'), 0) >= self.min_drop_from_ath
        )

    def _meets_basic_revival_criteria(self, token: Dict) -> bool:
        return (
            token.get('is_pump_fun') is True
            and token.get('dex_paid') is True
            and self._to_float(token.get('liquidity'), 0) >= self.min_liquidity
            and self._to_float(token.get('volume_24h'), 0) >= self.min_volume_24h
            and self._to_float(token.get('buy_sell_ratio'), 0) >= self.min_buy_sell_ratio
            and self._to_float(token.get('revival_score'), 0) >= 55
        )

    def signal_grade(self, token: Dict) -> str:
        score = self._to_float(token.get('revival_score'), 0)
        drop = self._to_float(token.get('drop_from_ath'), 0)
        ath_mc = self._to_float(token.get('ath_market_cap'), 0)
        ratio = self._to_float(token.get('buy_sell_ratio'), 0)
        liquidity = self._to_float(token.get('liquidity'), 0)

        if ath_mc >= 250_000 and drop >= 80 and ratio >= 1.35 and liquidity >= 5_000 and score >= 85:
            return "A+"
        if ath_mc >= 100_000 and drop >= 70 and ratio >= 1.15 and liquidity >= 3_000 and score >= 75:
            return "A"
        if score >= 65 and ratio >= 1.0 and liquidity >= self.min_liquidity:
            return "B"
        return "C"

    def _score_revival_candidate(self, token: Dict) -> tuple[float, List[str], List[str]]:
        score = 0.0
        reasons = []
        data_gaps = []

        volume_24h = self._to_float(token.get('volume_24h'), 0)
        volume_1h = self._to_float(token.get('volume_1h'), 0)
        liquidity = self._to_float(token.get('liquidity'), 0)
        buys_24h = self._to_float(token.get('buys_24h'), 0)
        sells_24h = self._to_float(token.get('sells_24h'), 0)
        buy_sell_ratio = self._to_float(token.get('buy_sell_ratio'), 0)
        price_change_h1 = self._to_float(token.get('price_change_h1'), 0)
        price_change_h6 = self._to_float(token.get('price_change_h6'), 0)
        market_cap = self._to_float(token.get('market_cap'), 0)

        if token.get('is_pump_fun'):
            score += 15
            reasons.append('pump.fun pair')

        if token.get('dex_paid'):
            score += 20
            reasons.append('DEX paid')

        if volume_24h >= 10_000:
            score += 15
            reasons.append('24h volume spike')
        elif volume_24h >= 2_500:
            score += 8
            reasons.append('24h volume active')

        if volume_1h >= 1_000:
            score += 10
            reasons.append('fresh 1h volume')

        if buys_24h + sells_24h >= 50:
            score += 10
            reasons.append('active trades')

        if buy_sell_ratio > 1.2:
            score += 20
            reasons.append('buyers > sellers')
        elif buy_sell_ratio >= 1:
            score += 12
            reasons.append('buyers match sellers')

        if liquidity >= 5_000:
            score += 10
            reasons.append('usable liquidity')
        elif liquidity >= 1_000:
            score += 5
            reasons.append('some liquidity')

        if price_change_h1 > 0:
            score += 10
            reasons.append('1h price turning up')
        elif price_change_h6 > 0:
            score += 6
            reasons.append('6h price turning up')

        if market_cap and market_cap <= 100_000:
            score += 10
            reasons.append('low cap / possible post-drop zone')
        elif market_cap and market_cap > 5_000_000:
            score -= 25
            reasons.append('too large for revival strategy')

        if not token.get('ath_drop_percent'):
            data_gaps.append('ATH/drop needs historical ATH source')
        if not token.get('holders'):
            data_gaps.append('holders needs holder-count source')
        if not token.get('whale_percent'):
            data_gaps.append('whale supply needs holder distribution source')

        return min(max(score, 0), 100), reasons, data_gaps

    def _to_float(self, value: Any, default: float = 0) -> float:
        try:
            if value is None:
                return default
            return float(value)
        except (TypeError, ValueError):
            return default

    async def monitor_token_activity(self, token_address: str, chain: str = 'solana') -> Dict:
        """
        Monitor real-time activity for a specific token
        Args:
            token_address: Token contract address
            chain: Blockchain name
        Returns:
            Dictionary with current token activity data
        """
        # Fetch current data from multiple sources
        pump_fun_data = await self.fetch_token_details(token_address, chain)
        dex_data = await self.fetch_dexscreener_data(token_address, chain)

        if not pump_fun_data and not dex_data:
            return {}

        pump_fun_data = pump_fun_data or {}
        dex_data = dex_data or {}
        dex_volume = dex_data.get('volume') or {}
        dex_liquidity = dex_data.get('liquidity') or {}
        dex_txns = dex_data.get('txns') or {}

        # Combine and analyze data
        activity_data = {
            'address': token_address,
            'chain': chain,
            'price': pump_fun_data.get('price') or dex_data.get('priceUsd'),
            'volume_24h': pump_fun_data.get('volume_24h') or dex_volume.get('h24'),
            'holders': pump_fun_data.get('holders') or dex_data.get('holders'),
            'liquidity': pump_fun_data.get('liquidity') or dex_liquidity.get('usd'),
            'buys_24h': (dex_txns.get('buys') or {}).get('h24'),
            'sells_24h': (dex_txns.get('sells') or {}).get('h24'),
            'buy_sell_ratio': self._calculate_buy_sell_ratio(pump_fun_data, dex_data),
            'timestamp': datetime.utcnow().isoformat()
        }

        logger.info(f"Monitored activity for {token_address}")
        return activity_data

    def _calculate_buy_sell_ratio(self, pump_fun_data: Dict, dex_data: Dict) -> float:
        """
        Calculate buy/sell ratio for a token
        Args:
            pump_fun_data: Data from pump.fun
            dex_data: Data from DexScreener
        Returns:
            Buy/sell ratio (buys/sells)
        """
        # Try to get buy/sell data from either source
        buys = 0
        sells = 0

        try:
            if dex_data:
                buys = dex_data.get('txns', {}).get('buys', {}).get('h24', 0) or 0
                sells = dex_data.get('txns', {}).get('sells', {}).get('h24', 0) or 0
            elif pump_fun_data:
                buys = pump_fun_data.get('buys_24h', 0)
                sells = pump_fun_data.get('sells_24h', 0)

            if sells <= 0:
                return float('inf') if buys > 0 else 0
            return buys / sells
        except (TypeError, ZeroDivisionError) as e:
            logger.error(f"Error calculating buy/sell ratio: {str(e)}")
            return 0

    def _get_pump_fun_headers(self) -> Dict:
        """Get headers for pump.fun API requests"""
        headers = {'Content-Type': 'application/json'}
        if self.pump_fun_api_key:
            headers['Authorization'] = f'Bearer {self.pump_fun_api_key}'
        return headers

    def _generate_mock_historical_data(self, days: int) -> List[Dict]:
        """
        Generate mock historical data for testing
        Args:
            days: Number of days of data to generate
        Returns:
            List of mock historical price points
        """
        mock_data = []
        base_price = 0.001
        current_time = datetime.utcnow()

        for i in range(days * 24):  # Hourly data
            time = current_time - timedelta(hours=i)
            # Simulate some price movement
            price = base_price * (1 + (0.1 * (i % 24) / 24))  # Daily cycle
            volume = 1000 + (i % 24) * 100  # More volume during "day"

            mock_data.append({
                'timestamp': time.isoformat(),
                'price': price,
                'volume': volume,
                'holders': 200 + (i % 10)  # Slow holder growth
            })

        return mock_data[::-1]  # Return in chronological order

    async def detect_revival_pattern(self, token_data: Dict, historical_data: List[Dict]) -> float:
        """
        Detect revival pattern based on token data and history
        Args:
            token_data: Current token data
            historical_data: Historical price data
        Returns:
            Revival score (0-100)
        """
        try:
            score = 0.0

            # 1. Check for "dead period" before revival (low activity before spike)
            if len(historical_data) >= 24:  # Last 24 hours
                try:
                    recent_activity = sum(point['volume'] for point in historical_data[-6:])
                    past_activity = sum(point['volume'] for point in historical_data[-24:-12])
                    if past_activity > 0 and recent_activity > past_activity * 3:  # 3x activity increase
                        score += 20
                except (KeyError, TypeError):
                    pass

            # 2. Volume increase analysis
            if len(historical_data) >= 3:
                try:
                    current_volume = float(token_data.get('volume_24h', 0))
                    previous_volume = float(historical_data[-3].get('volume', 1))
                    if previous_volume > 0 and current_volume > previous_volume * 2:  # 100% volume increase
                        score += 25
                except (ValueError, TypeError):
                    pass

            # 3. V-shaped recovery pattern detection
            if len(historical_data) >= 12:
                try:
                    min_price = min(float(point['price']) for point in historical_data[-12:] if point.get('price'))
                    current_price = float(token_data.get('price', 0))
                    if min_price > 0 and current_price > min_price * 1.5:  # 50% from bottom
                        score += 30
                except (ValueError, TypeError, KeyError):
                    pass

            # 4. Buy/sell ratio analysis
            try:
                buy_sell_ratio = float(token_data.get('buy_sell_ratio', 0))
                if buy_sell_ratio > 1.5:  # Significantly more buys
                    score += 25
            except (ValueError, TypeError):
                pass

            # 5. Holder growth
            if len(historical_data) >= 2:
                try:
                    current_holders = int(token_data.get('holders', 0))
                    previous_holders = int(historical_data[-2].get('holders', 0))
                    if current_holders > previous_holders * 1.1:  # 10% holder growth
                        score += 15
                except (ValueError, TypeError):
                    pass

            # 6. Liquidity check
            try:
                liquidity = float(token_data.get('liquidity', 0))
                if liquidity > 10000:  # $10K+ liquidity
                    score += 10
                elif liquidity > 5000:  # $5K+ liquidity
                    score += 5
            except (ValueError, TypeError):
                pass

            return min(max(score, 0), 100.0)  # Cap between 0-100

        except Exception as e:
            logger.error(f"Error in detect_revival_pattern: {str(e)}")
            return 0.0

# Example usage
async def main():
    api = APIClient()
    await api.initialize()

    try:
        # Example: Fetch tokens and find revival candidates
        candidates = await api.scan_for_revival_candidates()
        print(f"Found {len(candidates)} revival candidates")

        # Example: Monitor a specific token
        if candidates:
            token = candidates[0]
            activity = await api.monitor_token_activity(token['address'])
            print(f"Activity for {token['address']}: {activity}")

    finally:
        await api.close()

if __name__ == "__main__":
    asyncio.run(main())
