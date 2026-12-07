from pathlib import Path

import pytest

from goodprice.crawler.parser import (
    extract_id,
    extract_user_id,
    is_product_image,
    parse_detail_html,
    parse_price,
    parse_search_html,
    parse_seller_html,
)

FIXTURE = Path(__file__).parent / "fixtures" / "xianyu_search.html"
DETAIL_FIXTURE = Path(__file__).parent / "fixtures" / "xianyu_detail.html"
VARIANT_FIXTURE = Path(__file__).parent / "fixtures" / "xianyu_detail_variants.html"
SELLER_FIXTURE = Path(__file__).parent / "fixtures" / "xianyu_seller.html"


def test_parse_price():
    assert parse_price("¥2999.00") == 2999.0
    assert parse_price(" 450 ") == 450.0
    with pytest.raises(ValueError):
        parse_price("面议")


@pytest.mark.parametrize("text, expected", [
    ("¥1.04万", 10400), ("1.2 万元", 12000), ("9136", 9136),
    ("¥10,400.50", 10400.5), ("￥１．０４万", 10400),
    ("1.2–1.6万元", 12000), ("1.2 万元起", 12000),
])
def test_parse_price_preserves_units_and_grouped_digits(text, expected):
    assert parse_price(text) == expected


def test_search_dom_price_unit_is_not_lost():
    html = '''<div data-spm="searchFeedList"><a href="/item?id=wan">
      <span class="main-title--x">相机</span>
      <div class="price-wrap--x">
        <span>¥</span><span>1</span>
        <span>.2</span><span>万元</span>
      </div>
    </a></div>'''
    assert parse_search_html(html)[0].price == 12000


def test_search_dom_keeps_the_range_for_display():
    html = '''<div data-spm="searchFeedList"><a href="/item?id=wan">
      <span class="main-title--x">相机组合</span>
      <div class="price-wrap--x"><span>¥1.2</span>–<span>1.6 万元</span></div>
    </a></div>'''
    item = parse_search_html(html)[0]
    assert item.price == 12000
    assert item.price_label == "¥12,000–¥16,000"


def test_extract_id():
    assert extract_id("https://www.goofish.com/item?id=1001") == "1001"
    assert extract_id("https://www.goofish.com/item/abc123?x=1") == "abc123"
    assert extract_id("https://www.goofish.com/other") is None


def test_parse_search_html():
    items = parse_search_html(FIXTURE.read_text(encoding="utf-8"))
    assert len(items) == 2
    first = items[0]
    assert first.external_id == "1001"
    assert first.title == "iPhone 13 128G 蓝色"
    assert first.price == 2999.0
    assert first.url == "https://www.goofish.com/item?id=1001&categoryId=1"
    assert first.image_urls == ["https://img.alicdn.com/bao/uploaded/1001.jpg"]
    # 搜索卡片里 seller-text-- 实际是地区文本，不是卖家昵称
    assert first.seller is None
    assert first.location == "杭州"
    second = items[1]
    assert second.external_id == "1002"
    assert second.price == 450.0
    assert second.seller is None
    assert second.location is None


def test_parse_search_html_drops_placeholder_images():
    html = """
    <div data-spm="searchFeedList">
      <a href="/item?id=1"><span class="main-title--xx">真图商品</span><div class="price-wrap--xx">¥100</div><img class="feeds-image--xx" src="https://img.alicdn.com/bao/uploaded/x.jpg"></a>
      <a href="/item?id=2"><span class="main-title--xx">占位图商品</span><div class="price-wrap--xx">¥200</div><img class="feeds-image--xx" src="https://img.alicdn.com/imgextra/i4/xx-2-tps-2-2.png"></a>
    </div>
    """
    items = parse_search_html(html)
    assert items[0].image_urls == ["https://img.alicdn.com/bao/uploaded/x.jpg"]
    assert items[1].image_urls == []


def test_parse_search_html_preserves_explicit_publication_time():
    from datetime import datetime

    html = '''<div data-spm="searchFeedList"><a href="/item?id=1">
      <span class="main-title--x">商品</span><div class="price-wrap--x">100</div>
      <time datetime="2026-11-08T11:59:00+08:00">1分钟前发布</time>
    </a></div>'''
    assert parse_search_html(html)[0].published_at == datetime(2026, 11, 8, 3, 59)


def test_parse_detail_html_main_image_first():
    html = """
    <html><body>
      <img class="ant-image-img" src="https://img.alicdn.com/bao/uploaded/album1.jpg">
      <img class="ant-image-img" src="https://img.alicdn.com/bao/uploaded/main1-xy_item.jpg">
      <img class="ant-image-img" src="https://img.alicdn.com/imgextra/i4/tps-2-2.png">
      <img class="ant-image-img" src="https://img.alicdn.com/bao/uploaded/main2-xy_item.jpg">
    </body></html>
    """
    detail = parse_detail_html(html)
    assert detail.image_urls == [
        "https://img.alicdn.com/bao/uploaded/main1-xy_item.jpg",
        "https://img.alicdn.com/bao/uploaded/main2-xy_item.jpg",
        "https://img.alicdn.com/bao/uploaded/album1.jpg",
    ]


def test_parse_detail_html():
    detail = parse_detail_html(DETAIL_FIXTURE.read_text(encoding="utf-8"))
    assert "屏幕完好" in detail.description
    assert "带原装盒" in detail.description
    assert detail.image_urls == [
        "https://img.alicdn.com/bao/uploaded/d1.jpg",
        "https://img.alicdn.com/bao/uploaded/d2.jpg",
    ]
    assert detail.seller_uid == "2672367114"
    assert detail.seller_name == "饼住呼吸"
    assert detail.credit_label == "卖家信用极好"
    assert detail.positive_rate == 1.0  # 好评率 100% 存为小数
    assert detail.sold_count == 264
    assert detail.variants == []


def test_parse_detail_html_price_range_as_variants():
    detail = parse_detail_html(VARIANT_FIXTURE.read_text(encoding="utf-8"))
    assert detail.variants == [
        {"name": "最低价", "price": 850.0},
        {"name": "最高价", "price": 1299.0},
    ]


def test_detail_reference_range_preserves_price_units():
    detail = parse_detail_html(
        '<div class="price--x windows--x">¥12,000元 – ¥1.6万元</div>')
    assert detail.variants == [
        {"name": "最低价", "price": 12000.0},
        {"name": "最高价", "price": 16000.0},
    ]


def test_extract_user_id():
    assert extract_user_id("https://www.goofish.com/personal?userId=2672367114") == "2672367114"
    assert extract_user_id("https://x/other") is None


def test_is_product_image_filters_placeholder():
    assert is_product_image("https://img.alicdn.com/bao/uploaded/i2/x.jpg") is True
    assert is_product_image("https://img.alicdn.com/imgextra/i4/xxx-2-tps-2-2.png") is False
    assert is_product_image("https://img.alicdn.com/imgextra/i1/xxx-tps-480-144.png") is False


def test_parse_seller_html():
    data = parse_seller_html(SELLER_FIXTURE.read_text(encoding="utf-8"), "2672367114")
    assert data.seller_uid == "2672367114"
    assert data.positive_count == 133
    assert data.total_count == 194
    assert any("沟通愉快 13" in t for t in data.tags)
