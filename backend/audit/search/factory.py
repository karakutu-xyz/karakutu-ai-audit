"""Select exactly one search transport for an engine."""
from audit.search.api_providers import (
    BraveSearchProvider, MojeekSearchProvider, StaanSearchProvider,
)
from audit.search.searxng import Search


def create_search(config: dict, *, store=None):
    provider = config.get('search_provider', 'disabled')
    if provider in {'disabled', 'searxng'}:
        return Search(config.get('searxng_url', '') if provider == 'searxng' else '')
    providers = {
        'brave': (BraveSearchProvider, 'brave_search_api_key'),
        'mojeek': (MojeekSearchProvider, 'mojeek_api_key'),
        'staan': (StaanSearchProvider, 'staan_api_key'),
    }
    if provider not in providers:
        raise ValueError('Unsupported search provider')
    adapter, key = providers[provider]
    options = {'endpoint': config.get('staan_api_url', '')} if provider == 'staan' else {}
    return adapter(config.get(key, ''), store=store,
                   min_interval=config.get('search_min_interval_seconds', 1.1),
                   breaker_threshold=config.get('search_breaker_threshold', 3),
                   breaker_cooldown=config.get('search_breaker_cooldown_seconds', 900),
                   monthly_cap=config.get('search_monthly_cap', 1000), **options)
