from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional

from goodprice.media.types import MediaCandidate
from goodprice.offers.types import OfferCandidate


@dataclass
class ListingData:
    external_id: str
    title: str
    price: float
    url: str
    image_urls: list[str] = field(default_factory=list)
    seller: Optional[str] = None
    location: Optional[str] = None
    published_at: Optional[datetime] = None
    price_label: Optional[str] = None


@dataclass
class ListingDetail:
    description: str = ""
    image_urls: list[str] = field(default_factory=list)
    variants: list[dict] = field(default_factory=list)
    offers: list[OfferCandidate] = field(default_factory=list)
    media: list[MediaCandidate] = field(default_factory=list)
    seller_uid: Optional[str] = None
    seller_name: Optional[str] = None
    credit_label: Optional[str] = None
    positive_rate: Optional[float] = None
    sold_count: Optional[int] = None


@dataclass
class SellerData:
    seller_uid: str
    nickname: str = ""
    positive_count: Optional[int] = None
    total_count: Optional[int] = None
    tags: list[str] = field(default_factory=list)


class CrawlerAuthError(RuntimeError):
    """登录态失效或需要登录。"""


class CrawlerLoginRequiredError(CrawlerAuthError):
    """No authenticated marketplace session has been configured."""


class CrawlerVerificationError(CrawlerAuthError):
    """The platform requires human verification or has denied access."""


class CrawlerResponseError(RuntimeError):
    """The response does not contain the supported search schema."""


class CrawlerNetworkError(RuntimeError):
    """A marketplace request failed before a usable response."""


class CrawlerBrowserError(RuntimeError):
    """The local search browser could not start."""
