import math
import re
from typing import Optional
from urllib.parse import urljoin

from bs4 import BeautifulSoup

from goodprice.crawler import selectors as sel
from goodprice.crawler.base import CrawlerResponseError, ListingData, ListingDetail, SellerData
from goodprice.crawler.constants import GOOFISH_ORIGIN
from goodprice.crawler.offers import parse_offer_candidates
from goodprice.crawler.publication import parse_publication_time
from goodprice.media.parser import extract_media_candidates

BASE_URL = GOOFISH_ORIGIN
_PRICE_RE = re.compile(r"(\d+(?:\.\d+)?)")


def parse_price(text: str) -> float:
    match = _PRICE_RE.search(text or "")
    if not match:
        raise ValueError(f"无法解析价格: {text!r}")
    return float(match.group(1))


def extract_id(href: str) -> Optional[str]:
    match = re.search(r"[?&]id=([^&]+)", href)
    if match:
        return match.group(1)
    match = re.search(r"/item/([^/?#]+)", href)
    if match:
        return match.group(1)
    return None


def _absolute(url: str) -> str:
    return urljoin(BASE_URL, url)


def parse_search_html(html: str, card_selector: str = sel.RESULT_CARD) -> list[ListingData]:
    soup = BeautifulSoup(html, "html.parser")
    items: list[ListingData] = []
    seen: set[str] = set()
    for card in soup.select(card_selector):
        if card.name == "a" and card.get("href"):
            href = card.get("href")
        else:
            link_el = card.select_one("a[href]")
            href = link_el.get("href") if link_el else None
        if not href:
            continue
        external_id = extract_id(href)
        if not external_id or external_id in seen:
            continue
        title_el = card.select_one(sel.TITLE)
        title = title_el.get_text(strip=True) if title_el else ""
        if not title:
            continue
        price_el = card.select_one(sel.PRICE)
        try:
            price = parse_price(price_el.get_text() if price_el else "")
        except ValueError:
            continue
        img_el = card.select_one(sel.IMAGE)
        src = img_el.get("src") if img_el else ""
        image_urls = [_absolute(src)] if src and is_product_image(src) else []
        location_el = card.select_one(sel.LOCATION)
        time_el = card.select_one("time, [data-publish-time], [class*='publish-time']")
        published = card.get("data-publish-time")
        if time_el:
            published = time_el.get("datetime") or time_el.get("data-publish-time") or time_el.get_text(strip=True)
        items.append(
            ListingData(
                external_id=external_id,
                title=title,
                price=price,
                url=_absolute(href),
                image_urls=[_absolute(u) for u in image_urls],
                seller=None,
                location=location_el.get_text(strip=True) if location_el else None,
                published_at=parse_publication_time(published),
            )
        )
        seen.add(external_id)
    return items


def _price_text(value) -> str:
    if isinstance(value, list):
        return "".join(_price_text(part) for part in value)
    if isinstance(value, dict):
        return _price_text(value.get("text", value.get("priceText", value.get("value", ""))))
    return str(value) if value is not None else ""


def parse_search_response(payload: dict, now=None) -> list[ListingData]:
    """Parse only item cards from the known PC search result list."""
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict) or not isinstance(data.get("resultList"), list):
        raise CrawlerResponseError("闲鱼搜索响应结构无法识别")
    items = {}
    for entry in data["resultList"]:
        if not isinstance(entry, dict):
            continue
        row = entry.get("data")
        if not isinstance(row, dict) or not isinstance(row.get("item"), dict):
            continue
        main = row["item"].get("main")
        if not isinstance(main, dict):
            continue
        content = main.get("exContent") or {}
        click = main.get("clickParam") or {}
        if not isinstance(click, dict):
            continue
        args = click.get("args") or {}
        if not isinstance(content, dict) or not isinstance(args, dict):
            continue
        if args.get("biz_type", "item") != "item" or any(
                block.get("isRecommend") in (True, "true", "1") for block in (entry, row, main, content)):
            continue
        external_id = str(content.get("itemId") or args.get("item_id") or row.get("id") or "")
        title = str(content.get("title") or row.get("title") or "").strip()
        if not external_id or not title:
            continue
        try:
            price = parse_price(_price_text(content.get("price", content.get("priceText"))).replace(",", ""))
        except ValueError:
            continue
        if not math.isfinite(price) or price < 0:
            continue
        image = content.get("picUrl")
        published = args.get("publishTime") or content.get("publishTime") or content.get("createTime")
        items.setdefault(external_id, ListingData(
            external_id=external_id, title=title, price=price,
            url=f"{BASE_URL}/item?id={external_id}",
            image_urls=[_absolute(image)] if isinstance(image, str) and is_product_image(image) else [],
            seller=content.get("userNickName") or content.get("userNick"), location=content.get("area"),
            published_at=parse_publication_time(published, now),
        ))
    return list(items.values())


def parse_detail_html(html: str) -> ListingDetail:
    soup = BeautifulSoup(html, "html.parser")
    variants: list[dict] = []
    range_el = soup.select_one(sel.DETAIL_PRICE_RANGE)
    if range_el:
        m = re.search(r"(\d+(?:\.\d+)?)\s*[-~至]\s*(\d+(?:\.\d+)?)", range_el.get_text(" ", strip=True))
        if m:
            variants = [
                {"name": "最低价", "price": float(m.group(1))},
                {"name": "最高价", "price": float(m.group(2))},
            ]
    desc = ""
    desc_el = soup.select_one(sel.DETAIL_DESC)
    if desc_el:
        desc = desc_el.get_text(" ", strip=True)
    if not desc:
        for el in soup.select("[class*='desc--']"):
            text = el.get_text(" ", strip=True)
            if len(text) > len(desc) and "想要" not in text and not text.startswith("¥"):
                desc = text
    images: list[str] = []
    for img in soup.select(sel.DETAIL_IMAGE):
        src = img.get("src")
        if src and is_product_image(src):
            url = _absolute(src)
            if url not in images:
                images.append(url)
    images.sort(key=lambda u: 0 if "xy_item" in u else 1)  # 主图优先
    seller_link = soup.select_one(sel.DETAIL_SELLER_LINK)
    seller_uid = extract_user_id(seller_link.get("href")) if seller_link else None
    seller_name, positive_rate, sold_count = _parse_seller_block(seller_link)
    nick_el = soup.select_one(sel.DETAIL_SELLER_NICK)
    if nick_el:
        seller_name = nick_el.get_text(strip=True) or seller_name
    credit_el = soup.select_one(sel.DETAIL_CREDIT_LABEL)
    credit_label = credit_el.get_text(strip=True) if credit_el else None
    return ListingDetail(
        media=extract_media_candidates(html),
        offers=parse_offer_candidates(html),
        description=desc[:2000],
        image_urls=images[:8],
        variants=variants,
        seller_uid=seller_uid,
        seller_name=seller_name,
        credit_label=credit_label,
        positive_rate=positive_rate,
        sold_count=sold_count,
    )


def extract_user_id(href: str) -> Optional[str]:
    match = re.search(r"userId=([^&]+)", href or "")
    return match.group(1) if match else None


def is_product_image(url: str) -> bool:
    """真实商品图判定：alicdn 产品图路径含 bao/uploaded；占位图/图标（tps-）一律排除。"""
    return "bao/uploaded" in (url or "")


def _parse_seller_block(
    seller_link,
) -> tuple[Optional[str], Optional[float], Optional[int]]:
    if seller_link is None:
        return None, None, None
    block_text = seller_link.get_text(" ", strip=True)
    first_line = seller_link.get_text("\n", strip=True).splitlines()
    name = first_line[0] if first_line else None
    positive_rate = None
    sold_count = None
    m = re.search(r"好评率\s*([\d.]+)%", block_text)
    if m:
        positive_rate = float(m.group(1)) / 100
    m = re.search(r"卖出\s*(\d+)\s*件", block_text)
    if m:
        sold_count = int(m.group(1))
    return name, positive_rate, sold_count


_TAG_NAMES = ("沟通愉快", "收货快", "回复快", "下单爽快", "描述真实", "发货快")


def parse_seller_html(html: str, seller_uid: str) -> SellerData:
    soup = BeautifulSoup(html, "html.parser")
    body = soup.get_text("\n", strip=True)
    positive = None
    total = None
    m = re.search(r"好评\s*(\d+)", body)
    if m:
        positive = int(m.group(1))
    m = re.search(r"信用及评价\s*(\d+)", body)
    if m:
        total = int(m.group(1))
    tags = []
    for tag in _TAG_NAMES:
        m = re.search(re.escape(tag) + r"\s*(\d+)", body)
        if m:
            tags.append(f"{tag} {m.group(1)}")
    return SellerData(
        seller_uid=seller_uid, positive_count=positive, total_count=total, tags=tags
    )
