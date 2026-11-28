import json
import re
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path
from urllib.parse import urlparse, parse_qsl, urlencode, urlunparse
from playwright.sync_api import sync_playwright

JST = timezone(timedelta(hours=9))
BASE_DIR = Path(__file__).resolve().parent
ITEMS_PATH = BASE_DIR / "items.json"
OUTPUT_PATH = BASE_DIR / "prices.json"


def with_cache_buster(url: str) -> str:
    parsed = urlparse(url)
    query = dict(parse_qsl(parsed.query))
    query["_t"] = str(int(time.time()))
    new_query = urlencode(query)
    return urlunparse(parsed._replace(query=new_query))


def parse_yen(text: str) -> int | None:
    match = re.search(r"([1-9][0-9,]*)\s*円", text.replace("\u3000", " "))
    if not match:
        return None
    return int(match.group(1).replace(",", ""))


def extract_homura_price(page) -> tuple[int | None, str]:
    """
    メイン商品エリアから買取価格（円）とページタイトルを抽出する。
    下部「強化買取商品」の金額を拾わないよう、本文テキストから「買取価格（税込）」付近を優先探索する。
    """
    title = page.locator("h1").first.inner_text().strip() if page.locator("h1").count() > 0 else ""

    # よくある価格要素の候補を順に確認
    selectors = [
        "text=買取価格（税込）",
        "text=買取金額（税込）",
    ]
    for sel in selectors:
        loc = page.locator(sel).first
        if loc.count() > 0:
            # 親要素または周辺テキストから金額を抽出
            parent_text = loc.locator("xpath=ancestor::*[self::div or self::section or self::tr][1]").inner_text()
            price = parse_yen(parent_text)
            if price is not None:
                return price, title

    # フォールバック：先頭〜中盤のテキストから「買取価格」直後の金額を探す
    body_text = page.locator("body").inner_text()
    idx = body_text.find("買取価格")
    if idx != -1:
        snippet = body_text[idx : idx + 120]
        price = parse_yen(snippet)
        if price is not None:
            return price, title

    return None, title


def load_previous_prices() -> dict:
    if OUTPUT_PATH.exists():
        with OUTPUT_PATH.open("r", encoding="utf-8") as f:
            return json.load(f)
    return {}


def main():
    with ITEMS_PATH.open("r", encoding="utf-8") as f:
        items = json.load(f)

    prev_data = load_previous_prices()
    prev_map = {row["id"]: row for row in prev_data.get("items", [])}
    now_jst = datetime.now(JST).isoformat()

    results = []

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            ),
            extra_http_headers={
                "Cache-Control": "no-cache, no-store, must-revalidate",
                "Pragma": "no-cache",
                "Expires": "0",
            },
        )
        page = context.new_page()

        for item in items:
            target_url = with_cache_buster(item["url"])
            price = None
            page_title = ""
            error_msg = None

            for attempt in range(1, 3):
                try:
                    page.goto(target_url, wait_until="domcontentloaded", timeout=30000)
                    page.wait_for_timeout(1500)
                    price, page_title = extract_homura_price(page)
                    if price is not None:
                        break
                    error_msg = "price_not_found"
                except Exception as e:
                    error_msg = f"error:{type(e).__name__}"
                time.sleep(2)

            prev_row = prev_map.get(item["id"], {})

            if price is not None:
                prev_price = prev_row.get("price")
                diff = (price - prev_price) if isinstance(prev_price, int) else 0
                results.append({
                    "id": item["id"],
                    "name": item["name"],
                    "condition": item["condition"],
                    "jan": item["jan"],
                    "store": item["store"],
                    "url": item["url"],
                    "page_title": page_title,
                    "price": price,
                    "prev_price": prev_price,
                    "diff": diff,
                    "status": "ok",
                    "updated_at": now_jst,
                })
            else:
                # 取得失敗時は前回価格を維持して壊さない
                results.append({
                    "id": item["id"],
                    "name": item["name"],
                    "condition": item["condition"],
                    "jan": item["jan"],
                    "store": item["store"],
                    "url": item["url"],
                    "page_title": page_title or prev_row.get("page_title", ""),
                    "price": prev_row.get("price"),
                    "prev_price": prev_row.get("prev_price"),
                    "diff": 0,
                    "status": error_msg or "failed",
                    "updated_at": prev_row.get("updated_at"),
                    "last_checked_at": now_jst,
                })

            time.sleep(2)

        browser.close()

    output = {
        "updated_at": now_jst,
        "items": results,
    }
    with OUTPUT_PATH.open("w", encoding="utf-8") as f:
        json.dump(output, f, ensure_ascii=False, indent=2)

    print(json.dumps(output, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
