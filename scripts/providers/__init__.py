"""Multi-platform provider plugin registry."""

from typing import Any, Callable, Dict, List

from category_planner import normalize_platform

from .base import (
    DiscoveredItem,
    GateEvent,
    PlatformCapability,
    PlatformProvider,
    ProviderGateError,
    QualificationRecord,
    ShopCandidate,
    make_shop_key,
    make_shop_key_tuple,
    parse_cn_sales,
    parse_license_text,
    parse_price,
    split_shop_key,
)
from .douyin import DouyinProvider
from .pinduoduo import PinduoduoProvider
from .stubs import Alibaba1688Provider, XiaohongshuProvider
from .taobao_tmall import TaobaoTmallProvider


_PROVIDER_FACTORIES: Dict[str, Callable[..., PlatformProvider]] = {
    "taobao": lambda **kw: TaobaoTmallProvider(platform_filter="taobao", **kw),
    "tmall": lambda **kw: TaobaoTmallProvider(platform_filter="tmall", **kw),
    "taobao_tmall": lambda **kw: TaobaoTmallProvider(platform_filter="taobao_tmall", **kw),
    "douyin": lambda **kw: DouyinProvider(**kw),
    "pinduoduo": lambda **kw: PinduoduoProvider(**kw),
    "1688": lambda **kw: Alibaba1688Provider(),
    "xiaohongshu": lambda **kw: XiaohongshuProvider(),
}


def get_provider(name: str, **kwargs: Any) -> PlatformProvider:
    """Instantiate a registered platform provider by name or Chinese alias."""
    key = normalize_platform(name)
    factory = _PROVIDER_FACTORIES.get(key)
    if factory is None:
        supported = ", ".join(_PROVIDER_FACTORIES.keys())
        raise KeyError(f"Unknown provider '{name}'. Supported: {supported}")
    return factory(**kwargs)


def list_providers() -> List[Dict[str, Any]]:
    """Return capability metadata dicts for all registered providers."""
    return [factory().capability.to_dict() for factory in _PROVIDER_FACTORIES.values()]


__all__ = [
    "Alibaba1688Provider",
    "DiscoveredItem",
    "DouyinProvider",
    "GateEvent",
    "PinduoduoProvider",
    "PlatformCapability",
    "PlatformProvider",
    "ProviderGateError",
    "QualificationRecord",
    "ShopCandidate",
    "TaobaoTmallProvider",
    "XiaohongshuProvider",
    "get_provider",
    "list_providers",
    "make_shop_key",
    "make_shop_key_tuple",
    "parse_cn_sales",
    "parse_license_text",
    "parse_price",
    "split_shop_key",
]
