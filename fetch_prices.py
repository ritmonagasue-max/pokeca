import argparse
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


def parse_args():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--store",
        choices=["all", "kaitori_homura", "morimori_kaitori"],
        default="all",
        help="取得対象店舗（all / kaitori_homura / morimori_kaitori）",
    )
    return parser.parse_args()


def with_cache_buster(url: str) -> str:
    parsed = urlparse(url)
    query = dict(parse_qsl(parsed.query))
    query["_t"] = str(int(time.time()))
    new_query = urlencode(query)
    return urlunparse(parsed._replace(query=new_query))


def parse_yen(text: str) -> int | None:
    normalized = text.replace("\u3000", " ").replace(",", "")
    match = re.search(r"([1-9][0-9]*)\s*円", normalized)
    if not match:
        match = re.search(r"[¥￥]\s*([1-9][0-9]*)", normalized)
    if not match:
        return None
    return int(match.group(1))


def get_page_title(page) -> str:
    if page.locator("h1").count() > 0:
        t = page.locator("h1").first.inner_text().strip()
        if t:
            return t
    return page.title().strip()


def extract_homura_price(page) -> tuple[int | None, str]:
    title = get_page_title(page)

    for sel in ["text=買取価格（税込）", "text=買取金額（税込）"]:
        loc = page.locator(sel).first
        if loc.count() > 0:
            parent_text = loc.locator(
                "xpath=ancestor::*[self::div or self::section or self::tr][1]"
            ).inner_text()
            price = parse_yen(parent_text)
            if price is not None:
                return price, title

    body_text = page.locator("body").inner_text()
    idx = body_text.find("買取価格")
    if idx != -1:
        price = parse_yen(body_text[idx : idx + 120])
        if price is not None:
            return price, title

    return None, title


def extract_morimori_price(page, price_label: str = "通常") -> tuple[int | None, str]:
    title = get_page_title(page)
    body_text = page.locator("body").inner_text()

    if price_label in ("通常", "通常買取", ""):
        azukari_idx = body_text.find("※預かり買取価格")
        search_area = body_text[:azukari_idx] if azukari_idx != -1 else body_text

        matches = list(re.finditer(r"買取価格", search_area))
        for m in reversed(matches):
            snippet = search_area[m.start() : m.start() + 80]
            price = parse_yen(snippet)
            if price is not None:
                return price, title

    idx = body_text.find(price_label)
    if idx != -1:
        price = parse_yen(body_text[idx : idx + 150])
        if price is not None:
            return price, title

    return None, title


def resolve_store_and_type(item: dict) -> tuple[str | None, str | None]:
    item_type = item.get("type", "box")
    store = item.get("store")

    if item_type == "box":
        if store != "kaitori_homura":
            return None, "invalid_store_for_box"
        return "kaitori_homura", None

    if item_type == "psa":
        return "morimori_kaitori", None

    return None, "unknown_item_type"


def load_previous_prices() -> dict:
    if OUTPUT_PATH.exists():
        with OUTPUT_PATH.open("r", encoding="utf-8") as f:
            return json.load(f)
    return {}


def main():
    args = parse_args()
    with ITEMS_PATH.open("r", encoding="utf-8") as f:
        items = json.load(f)

    prev_data = load_previous_prices()
    prev_map = {row["id"]: row for row in prev_data.get("items", [])}
    now_jst = datetime.now(JST).isoformat()

    updated_rows = {}

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            ),
            locale="ja-JP",
            timezone_id="Asia/Tokyo",
            viewport={"width": 1280, "height": 800},
        )
        page = context.new_page()

        for item in items:
            item_type = item.get("type", "box")
            resolved_store, rule_err = resolve_store_and_type(item)
            prev_row = prev_map.get(item["id"], {})

            if args.store != "all" and resolved_store != args.store:
                continue

            if rule_err or not resolved_store:
                updated_rows[item["id"]] = {
                    "id": item["id"],
                    "name": item["name"],
                    "type": item_type,
                    "condition": item.get("condition", ""),
                    "jan": item.get("jan", ""),
                    "store": item.get("store", ""),
                    "url": item.get("url", ""),
                    "page_title": prev_row.get("page_title", ""),
                    "price": prev_row.get("price"),
                    "prev_price": prev_row.get("prev_price"),
                    "diff": 0,
                    "status": f"error:{rule_err}",
                    "updated_at": prev_row.get("updated_at"),
                    "last_checked_at": now_jst,
                }
                continue

            target_url = (
                item["url"]
                if resolved_store == "morimori_kaitori"
                else with_cache_buster(item["url"])
            )
            price = None
            page_title = ""
            error_msg = None

            for attempt in range(1, 3):
                try:
                    page.goto(target_url, wait_until="domcontentloaded", timeout=30000)
                    page.wait_for_timeout(1500)
                    if resolved_store == "kaitori_homura":
                        price, page_title = extract_homura_price(page)
                    elif resolved_store == "morimori_kaitori":
                        price, page_title = extract_morimori_price(
                            page, item.get("price_label", "通常")
                        )
                    if price is not None:
                        break
                    error_msg = "price_not_found"
                except Exception as e:
                    short_err = str(e).splitlines()[0][:120] if str(e) else ""
                    error_msg = f"error:{type(e).__name__}:{short_err}"
                    print(f"[{item['id']}] attempt {attempt} error: {repr(e)}")
                time.sleep(2)

            if price is not None:
                prev_price = prev_row.get("price")
                diff = (price - prev_price) if isinstance(prev_price, int) else 0
                updated_rows[item["id"]] = {
                    "id": item["id"],
                    "name": item["name"],
                    "type": item_type,
                    "condition": item.get("condition", ""),
                    "jan": item.get("jan", ""),
                    "store": resolved_store,
                    "url": item["url"],
                    "page_title": page_title,
                    "price": price,
                    "prev_price": prev_price,
                    "diff": diff,
                    "status": "ok",
                    "updated_at": now_jst,
                }
            else:
                updated_rows[item["id"]] = {
                    "id": item["id"],
                    "name": item["name"],
                    "type": item_type,
                    "condition": item.get("condition", ""),
                    "jan": item.get("jan", ""),
                    "store": resolved_store,
                    "url": item["url"],
                    "page_title": page_title or prev_row.get("page_title", ""),
                    "price": prev_row.get("price"),
                    "prev_price": prev_row.get("prev_price"),
                    "diff": 0,
                    "status": error_msg or "failed",
                    "updated_at": prev_row.get("updated_at"),
                    "last_checked_at": now_jst,
                }

            time.sleep(2)

        browser.close()

    merged_map = dict(prev_map)
    merged_map.update(updated_rows)
    final_items = [
        merged_map[item["id"]] for item in items if item["id"] in merged_map
    ]

    output = {
        "updated_at": now_jst,
        "items": final_items,
    }
    with OUTPUT_PATH.open("w", encoding="utf-8") as f:
        json.dump(output, f, ensure_ascii=False, indent=2)

    print(json.dumps(output, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
