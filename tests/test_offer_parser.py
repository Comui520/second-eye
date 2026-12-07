import pytest

from goodprice.crawler.offers import parse_offer_candidates


def test_native_detail_split_digits_and_sibling_unit_are_exact():
    from datetime import datetime, timezone

    from goodprice.offers.pricing import decide_price

    for markup, expected in [
        ('<span>9</span><span>136</span>', 913600),
        ('<span>1</span><span>.04</span><span>万</span>', 1040000),
    ]:
        offer = parse_offer_candidates(_current_detail(markup))[0]
        assert decide_price(offer, None, datetime.now(timezone.utc), 1200).amount_cents == expected
    html = _current_detail("1.04").replace('</div></div></div>', '</div><span>万</span></div></div></div>', 1)
    offer = parse_offer_candidates(html)[0]
    assert decide_price(offer, None, datetime.now(timezone.utc), 1200).amount_cents == 1040000


def _current_detail(price="230", extra="", description="功能正常，无明显损坏"):
    # Sanitized structure observed on two real Goofish pages, 2026-10-28.
    return f'''<div class="item-main-container--fixture">
      <div class="item-main-info--fixture">
        <div class="tips--fixture"><div><div class="value--fixture">
          <span>¥</span><div class="price--fixture">{price}</div>
        </div></div></div>{extra}<span class="desc--fixture">{description}</span>
        <button>立即购买</button>
      </div></div><aside><div class="price--fixture">9</div></aside>'''


def test_current_goofish_single_price_is_scoped_to_main_product():
    from datetime import datetime, timezone

    from goodprice.offers.matching import match_variant
    from goodprice.offers.pricing import decide_price

    offer = parse_offer_candidates(_current_detail())[0]
    decision = decide_price(offer, None, datetime.now(timezone.utc), 1200)
    assert decision.state == "exact"
    assert decision.amount_cents == 23000
    assert decision.source == "dom"
    assert offer.key == "default" and not offer.attributes
    assert match_variant("256GB", offer.attributes, "256GB 手机") == "uncertain"
    with_metadata = _current_detail().replace('</div></div></div>', '</div></div><span>包邮</span><span>86浏览</span></div>', 1)
    metadata_offer = parse_offer_candidates(with_metadata)[0]
    assert decide_price(metadata_offer, None, datetime.now(timezone.utc), 1200).amount_cents == 23000


def test_current_goofish_ranges_inquiries_and_ambiguous_prices_stay_unverified():
    from datetime import datetime, timezone

    from goodprice.offers.pricing import decide_price

    samples = [
        _current_detail("230起"),
        _current_detail("230 - 300"),
        _current_detail(description="标价非售价，价格私聊咨询"),
        _current_detail(extra='<button>选择规格</button>'),
        '<main data-item-detail><span data-item-price>¥1.2万元</span><button data-sku-selector>选择套餐</button></main>',
        _current_detail(extra='<div class="tips--second"><div class="value--second"><div class="price--second">300</div></div></div>'),
        _current_detail().replace('</div></div></div>', '<span>起</span></div></div></div>', 1),
        _current_detail().replace('</div></div></div>', '<span>-300</span></div></div></div>', 1),
        _current_detail().replace('</div></div></div>', '</div></div><span>价格面议</span></div>', 1),
        '''<div class="item-main-info--fixture"><aside data-recommend>
           <div class="value--fixture"><div class="price--fixture">9</div></div>
           </aside></div>''',
    ]
    for html in samples:
        offers = parse_offer_candidates(html)
        assert all(decide_price(o, None, datetime.now(timezone.utc), 1200).state != "exact" for o in offers)


def test_current_price_metadata_does_not_invalidate_manual_quotes():
    from datetime import datetime, timedelta, timezone

    from goodprice.offers.pricing import decide_price, offer_fingerprint
    from goodprice.offers.types import QuoteInput

    now = datetime.now(timezone.utc)
    for text in ["230起", "230 - 300", "230；价格面议"]:
        first = _current_detail(text).replace('</div></div></div>', '</div></div><span>包邮 86浏览</span></div>', 1)
        before = parse_offer_candidates(first)[0]
        after = parse_offer_candidates(first.replace("86浏览", "87浏览"))[0]
        assert offer_fingerprint(before) == offer_fingerprint(after)
        quote = QuoteInput("default", 25000, now, now + timedelta(days=1), offer_fingerprint(before))
        assert decide_price(after, quote, now, 1200).state == "exact"


@pytest.mark.parametrize("html", [
    _current_detail(extra="<button>选择规格</button>"),
    '<main data-item-detail><button data-sku-selector>选择套餐</button></main>',
])
def test_manual_quote_cannot_override_unknown_native_sku_identity(html):
    from datetime import datetime, timedelta, timezone

    from goodprice.offers.pricing import decide_price, offer_fingerprint
    from goodprice.offers.types import QuoteInput

    now = datetime.now(timezone.utc)
    offer = parse_offer_candidates(html)[0]
    quote = QuoteInput("default", 25000, now, now + timedelta(days=1), offer_fingerprint(offer))
    assert decide_price(offer, quote, now, 1200).state != "exact"


def test_reads_actual_sku_combinations_not_price_range():
    from datetime import datetime, timezone

    from goodprice.offers.pricing import decide_price

    html = '''<main data-item-detail>
      <div data-sku-id="part" data-attributes='{"型号":"配件"}' data-price="99"></div>
      <div data-sku-id="body" data-name="单机身" data-attributes='{"套餐":"单机身"}'
           data-price="1.2万元"></div>
      <div data-sku-id="kit" data-name="套机" data-attributes='{"套餐":"套机","镜头":"24–70mm"}'
           data-price="16000"></div>
      <div data-item-media><img data-sku-id="kit" src="/fixture.jpg"></div>
      <aside data-recommend><div data-sku-id="ad" data-price="1"></div></aside>
      </main>'''
    offers = parse_offer_candidates(html)
    now = datetime.now(timezone.utc)
    assert [o.key for o in offers] == ["sku:part", "sku:body", "sku:kit"]
    assert [(o.name, decide_price(o, None, now, 1200).amount_cents) for o in offers] == [
        ("", 9900), ("单机身", 1200000), ("套机", 1600000),
    ]


def test_only_range_is_not_exact_sku():
    offers = parse_offer_candidates('<main data-item-detail><span data-item-price>850 - 1299</span></main>')
    assert len(offers) == 1
    assert offers[0].claims[0].kind == "range_or_from"
    assert offers[0].claims[0].amount_cents is None


@pytest.mark.parametrize(("markup", "expected"), [
    ("1.2万元起", (1200000, None)),
    ("12,000元 – ¥1.6万元", (1200000, 1600000)),
    ("1.2~1.6万元", (1200000, 1600000)),
    ("<span>1</span><span>.2</span></div><span>万元起</span><div>", (1200000, None)),
])
def test_native_price_bounds_keep_currency_magnitude(markup, expected):
    claim = parse_offer_candidates(_current_detail(markup))[0].claims[0]
    assert claim.kind == "range_or_from"
    assert claim.amount_cents is None
    assert (claim.min_cents, claim.max_cents) == expected


def test_reads_product_scoped_structured_options_even_with_listing_headline():
    html = _current_detail("1.2万起", extra='''<button>选择套餐</button>
      <script type="application/ld+json">{
        "@type": "Product", "offers": [
          {"@type": "Offer", "sku": "body", "name": "单机身",
           "price": "1.2万元", "priceCurrency": "CNY",
           "itemOffered": {"additionalProperty": [{"name": "套餐", "value": "单机身"}]}},
          {"@type": "Offer", "sku": "kit", "name": "套机",
           "price": "16000", "priceCurrency": "CNY",
           "itemOffered": {"additionalProperty": [{"name": "套餐", "value": "套机"}, {"name": "镜头", "value": "24-70mm"}]}}
        ]}</script>''')
    offers = parse_offer_candidates(html)
    assert [(o.key, o.name, dict(o.attributes), o.claims[0].amount_cents) for o in offers] == [
        ("sku:body", "单机身", {"套餐": "单机身"}, 1200000),
        ("sku:kit", "套机", {"套餐": "套机", "镜头": "24-70mm"}, 1600000),
    ]


def test_inquiry_and_unknown_do_not_invent_prices():
    inquiry = parse_offer_candidates('''<main data-item-detail><p data-item-description>所有标价非售价，私聊咨询价格</p>
      <span data-item-price>1</span></main>''')[0]
    assert any(c.kind == "inquiry" for c in inquiry.claims)
    assert parse_offer_candidates("<body>推荐商品99元</body>")[0].claims[0].kind == "unknown"


def test_collision_and_truncation_are_not_claimed_complete():
    offers = parse_offer_candidates('<main data-item-detail>' +
        ''.join(f'<div data-sku-id="{i}" data-price="100"></div>' for i in range(21)) + '</main>')
    assert len(offers) == 20
    assert all(any(c.kind == "unknown" and "不完整" in c.text for c in o.claims) for o in offers)
    duplicate = parse_offer_candidates('''<main data-item-detail>
      <div data-sku-id="1" data-price="100"></div><div data-sku-id="1" data-price="200"></div></main>''')
    assert len(duplicate) == 1
    assert duplicate[0].claims[-1].kind == "conflict"


def test_jsonld_product_used_and_global_disclaimer_not_ignored():
    html = '''<main data-item-detail><script type="application/ld+json">{
      "@type":"Product","description":"标价非售价，咨询价格",
      "offers":{"@type":"Offer","price":"1500","priceCurrency":"CNY"}}
      </script></main>'''
    offer = parse_offer_candidates(html)[0]
    assert any(c.kind == "inquiry" for c in offer.claims)
