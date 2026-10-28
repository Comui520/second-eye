from goodprice.crawler.offers import parse_offer_candidates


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


def test_manual_quote_cannot_override_unknown_native_sku_identity():
    from datetime import datetime, timedelta, timezone

    from goodprice.offers.pricing import decide_price, offer_fingerprint
    from goodprice.offers.types import QuoteInput

    now = datetime.now(timezone.utc)
    offer = parse_offer_candidates(_current_detail(extra="<button>选择规格</button>"))[0]
    quote = QuoteInput("default", 25000, now, now + timedelta(days=1), offer_fingerprint(offer))
    assert decide_price(offer, quote, now, 1200).state != "exact"


def test_reads_actual_sku_combinations_not_price_range():
    html = '''<main data-item-detail>
      <div data-sku-id="part" data-attributes='{"型号":"配件"}' data-price="99"></div>
      <div data-sku-id="128" data-attributes='{"型号":"iPhone 15","容量":"128GB"}' data-price="1200"></div>
      <div data-sku-id="256" data-attributes='{"型号":"iPhone 15","容量":"256GB"}' data-price="1500"></div>
      </main><aside><div data-sku-id="ad" data-price="1"></div></aside>'''
    offers = parse_offer_candidates(html)
    assert [o.key for o in offers] == ["sku:part", "sku:128", "sku:256"]
    assert offers[2].claims[0].amount_cents == 150000


def test_only_range_is_not_exact_sku():
    offers = parse_offer_candidates('<main data-item-detail><span data-item-price>850 - 1299</span></main>')
    assert len(offers) == 1
    assert offers[0].claims[0].kind == "range_or_from"
    assert offers[0].claims[0].amount_cents is None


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
