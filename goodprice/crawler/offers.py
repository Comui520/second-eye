"""Conservative, bounded offer parsing. Unsupported platform state stays unknown.

The data-* fixture format and Schema.org Product/Offer are supported adapters,
not a claim that every current Goofish SKU widget exposes these attributes.
"""
import json
import re
from dataclasses import replace
from datetime import datetime, timezone

from bs4 import BeautifulSoup

from goodprice.crawler import selectors as sel
from goodprice.offers.matching import stable_offer_key
from goodprice.offers.pricing import parse_money_cents, parse_price_bounds
from goodprice.offers.types import OfferCandidate, PriceClaim

_INQUIRY = re.compile(r"(?:标价.{0,5}(?:非|不代表|不为).{0,5}(?:售|价)|(?:价格|报价).{0,8}(?:私聊|咨询|面议)|(?:私聊|咨询).{0,8}(?:价格|报价))")
_SKU_PICKER = "[class*='sku--'], [class*='sku-'], [data-sku-selector]"
_SKU_PICKER_TEXT = re.compile(r"选择(?:规格|型号|容量|套餐)|多规格")


def _product_nodes(root, selector):
    return [node for node in root.select(selector) if not node.find_parent(["aside", "nav"])
            and not node.find_parent(attrs={"data-recommend": True})]


def _price_label(node):
    # Digits, decimal parts and the unit can be separate inline DOM nodes.
    text = node.get_text("", strip=True)
    current = node
    for _ in range(3):
        for sibling in current.next_siblings:
            suffix = sibling.get_text("", strip=True) if hasattr(sibling, "get_text") else str(sibling).strip()
            if not suffix:
                continue
            if re.fullmatch(r"万(?:元)?起?|元起?|起", suffix):
                return text + suffix
            break
        current = current.parent
        if current is None or any("tips--" in c for c in current.get("class", [])):
            break
    return text


def _claim(raw, source, now, evidence_id, scope=None):
    text = str(raw or "").strip()[:1000]
    kind, amount, low, high = "unknown", None, None, None
    if _INQUIRY.search(text):
        kind = "inquiry"
    elif bounds := parse_price_bounds(text):
        kind = "range_or_from"
        text, low, high = bounds
    else:
        try:
            amount = parse_money_cents(text)
            kind = "exact" if amount > 0 else "unknown"
        except ValueError:
            pass
    return PriceClaim(source, kind, text, now, evidence_id, amount, low, high, scope)


def parse_offer_candidates(html: str) -> list[OfferCandidate]:
    now = datetime.now(timezone.utc)
    soup = BeautifulSoup(html, "html.parser")
    root = soup.select_one("[data-item-detail], [class*='item-main-info--'], main, [class*='detail-container--']")
    result = []
    global_claims = ()
    headline_constraints = ()
    if root:
        description = root.select_one("[data-item-description], " + sel.DETAIL_DESC)
        disclaimer = description.get_text(" ", strip=True) if description else ""
        global_claims = ((_claim(disclaimer, "description", now, "description"),)
                         if _INQUIRY.search(disclaimer) else ())
        # Media can have a SKU association without being a separate offer.
        nodes = _product_nodes(root, "[data-sku-id]:not(img, video, source)")
        for i, node in enumerate(nodes[:21]):
            if i == 20:
                result = [replace(o, claims=(*o.claims, PriceClaim(
                    "dom", "unknown", "规格获取不完整", now, "truncated"))) for o in result]
                break
            try:
                attrs = json.loads(node.get("data-attributes", "{}"))
                if not isinstance(attrs, dict) or any(not isinstance(v, str) for v in attrs.values()):
                    continue
                key = stable_offer_key(node.get("data-sku-id"), attrs)
                if not key:
                    continue
                claim = _claim(node.get("data-price"), "sku", now, f"{key}:price", key)
                available = "unavailable" if node.get("data-available") == "false" else "unknown"
                if node.get("data-available") == "true":
                    available = "available"
                result.append(OfferCandidate(key, attrs, available, (claim, *global_claims),
                                             node.get("data-name", "")))
            except (ValueError, TypeError):
                continue
        if not nodes:
            info = root if any("item-main-info--" in c for c in root.get("class", [])) else root.select_one("[class*='item-main-info--']")
            prices = _product_nodes(root, "[data-item-price], " + sel.DETAIL_PRICE_RANGE)
            if not prices and info:
                prices = _product_nodes(info, "[class*='tips--'] [class*='value--'] [class*='price--']")
            price = prices[0] if prices else None
            scope = info or root
            ambiguous = (len(prices) > 1 or bool(_product_nodes(scope, _SKU_PICKER))
                         or bool(_SKU_PICKER_TEXT.search(scope.get_text(" ", strip=True))))
            if price or global_claims or ambiguous:
                claim = _claim(_price_label(price) if price else "", "dom", now, "detail:price")
                context = price.find_parent(class_=re.compile(r"tips--")) if price else None
                if context:
                    text = context.get_text(" ", strip=True).replace(
                        price.get_text(" ", strip=True), price.get_text("", strip=True), 1)[:1000]
                    contextual = _claim(text, "dom", now, "detail:price")
                    if contextual.kind == "inquiry":
                        claim = _claim(claim.text + "；价格面议", "dom", now, "detail:price")
                    elif contextual.kind == "range_or_from":
                        claim = contextual
                    elif re.search("询价|面议|定金|订金|首付|月供|另加|另付", text):
                        claim = replace(claim, kind="unknown", amount_cents=None, evidence_id="detail:price-context",
                                        text=claim.text + "；价格上下文需核验")
                if claim.kind == "inquiry" or claim.evidence_id == "detail:price-context":
                    headline_constraints = (claim,)
                if ambiguous:
                    claim = replace(claim, kind="unknown", amount_cents=None, evidence_id="truncated", text="多个主价格或规格身份待核验")
                result.append(OfferCandidate("default", {}, "unknown", (
                    claim,
                    *(headline_constraints if ambiguous else ()),
                    *global_claims), "默认商品"))
    default_headline = len(result) == 1 and result[0].key == "default"
    if not result or default_headline:
        products = []
        # A product-scoped set of identifiable options can accompany the listing headline.
        # Page-wide metadata by itself cannot be associated with an existing headline.
        scope = root if default_headline else soup
        for script in _product_nodes(scope, 'script[type="application/ld+json"]')[:10]:
            try:
                data = json.loads(script.string or "")
            except (ValueError, TypeError):
                continue
            items = data if isinstance(data, list) else [data]
            products.extend(d for d in items if isinstance(d, dict) and d.get("@type") == "Product")
        if len(products) == 1:
            product = products[0]
            offers = product.get("offers", [])
            offers = [offers] if isinstance(offers, dict) else offers
            if isinstance(offers, list) and (len(offers) > 1 or not default_headline):
                structured = []
                for i, data in enumerate(offers[:20]):
                    if (not isinstance(data, dict) or data.get("priceCurrency", "CNY") != "CNY"
                            or data.get("@type", "Offer") != "Offer"):
                        continue
                    attrs = data.get("itemOffered", {}).get("additionalProperty", []) if isinstance(data.get("itemOffered", {}), dict) else []
                    attrs = {str(a["name"]): str(a["value"]) for a in attrs
                             if isinstance(a, dict) and "name" in a and "value" in a} if isinstance(attrs, list) else {}
                    sku_id = data.get("sku")
                    key = stable_offer_key(sku_id if isinstance(sku_id, str) else None, attrs)
                    key = key or ("default" if len(offers) == 1 else None)
                    if key:
                        claim = _claim(data.get("price", ""), "sku", now, f"jsonld:{i}", key)
                        available = "unavailable" if "OutOfStock" in str(data.get("availability")) else "unknown"
                        if "InStock" in str(data.get("availability")):
                            available = "available"
                        description = str(product.get("description", ""))
                        disclaimers = (_claim(description, "description", now, "jsonld:description"),) if _INQUIRY.search(description) else ()
                        structured.append(OfferCandidate(
                            key, attrs, available, (claim, *disclaimers, *global_claims, *headline_constraints),
                            str(data.get("name", ""))))
                if structured:
                    if len(structured) < len(offers):
                        structured = [replace(o, claims=(*o.claims, PriceClaim(
                            "dom", "unknown", "规格获取不完整", now, "truncated"))) for o in structured]
                    result = structured
    if not result:
        result = [OfferCandidate("default", claims=(PriceClaim(
            "dom", "unknown", "未找到可核验的规格价格", now, "missing"),))]
    merged = {}
    for offer in result:
        if offer.key in merged:
            old = merged[offer.key]
            merged[offer.key] = replace(old, claims=(*old.claims, *offer.claims, PriceClaim(
                "dom", "conflict", "相同规格身份存在重复记录", now, "duplicate")))
        else:
            merged[offer.key] = offer
    return list(merged.values())


def parse_pc_detail_offers(payload, item_id: str, page_offers: list[OfferCandidate]) -> list[OfferCandidate]:
    """Read the SKU catalog observed during a normal load of this item's detail page."""
    if not isinstance(payload, dict):
        return []
    codes = payload.get("ret")
    if not isinstance(codes, list) or not codes or not all(
        isinstance(code, str) and code.split("::", 1)[0] == "SUCCESS" for code in codes
    ):
        return []
    data = payload.get("data")
    item = data.get("itemDO") if isinstance(data, dict) else None
    if not isinstance(item, dict) or str(item.get("itemId")) != item_id:
        return []
    rows = item.get("skuList") or item.get("idleItemSkuList")
    if not isinstance(rows, list) or not rows:
        return []

    general_constraints = tuple(dict.fromkeys(
        claim for offer in page_offers for claim in offer.claims
        if not claim.scope_key and (claim.kind == "inquiry" or claim.evidence_id == "detail:price-context")
    ))
    page_by_key = {offer.key: offer for offer in page_offers}
    observed_at = datetime.now(timezone.utc)
    offers = {}
    for row in rows:
        if not isinstance(row, dict) or str(row.get("itemId", item_id)) != item_id:
            return []
        sku_id = str(row.get("skuId", ""))
        properties = row.get("propertyList")
        if not re.fullmatch(r"[1-9][0-9]*", sku_id) or not isinstance(properties, list) or not properties:
            return []
        attributes = {}
        for prop in properties:
            if not isinstance(prop, dict):
                return []
            name = prop.get("propertyText")
            value = prop.get("actualValueText") or prop.get("valueText")
            if not isinstance(name, str) or not isinstance(value, str) or not name.strip() or not value.strip():
                return []
            attributes[name.strip()] = value.strip()
        if len(attributes) != len(properties):
            return []
        key = stable_offer_key(sku_id, attributes)
        if key in offers:
            return []
        price = row.get("priceInCent")
        if type(price) is int and 0 < price <= 10**12:
            claim = PriceClaim("sku", "exact", f"¥{price // 100}.{price % 100:02}", observed_at,
                               f"pc-detail:{key}", amount_cents=price, scope_key=key)
        else:
            claim = PriceClaim("sku", "unknown", "网页未提供此规格的标价", observed_at,
                               f"pc-detail:{key}", scope_key=key)
        quantity = row.get("quantity")
        if any(prop.get("enabled") is False for prop in properties) or (type(quantity) is int and quantity == 0):
            availability = "unavailable"
        elif type(quantity) is int and quantity > 0:
            availability = "available"
        else:
            availability = "unknown"
        visible_offer = page_by_key.get(key)
        visible_evidence = ()
        if visible_offer:
            visible_evidence = tuple(evidence for evidence in visible_offer.claims
                                     if evidence.kind in ("exact", "inquiry", "conflict")
                                     or evidence.evidence_id == "detail:price-context")
            if visible_offer.availability == "unavailable":
                availability = "unavailable"
        claims = tuple(dict.fromkeys((claim, *general_constraints, *visible_evidence)))
        offers[key] = OfferCandidate(key, attributes, availability, claims,
                                    " / ".join(attributes.values()))
    return list(offers.values())
