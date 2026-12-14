from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import shutil
import sys
import time
import traceback
from pathlib import Path
from urllib.parse import urlparse

from dotenv import load_dotenv
from playwright.async_api import BrowserContext, Page, TimeoutError as PlaywrightTimeoutError, async_playwright
from psycopg2.extras import RealDictCursor

from address_entry import CITY_SELECTORS, COUNTRY_SELECTORS, POSTCODE_SELECTORS, STREET_SELECTORS, enter_postal_address, first_visible, reset_address_fields
from db import CompanyStatus, connect, init_db
from enrich_companies import process_company
from js_snippets import DETECT_PAGE_JS, MAGENTO_CART_JS, STEALTH_JS
from video_client import UploadVideo

DEFAULT_EXTENSION_DIR = "./extensions/qwfv-integration-chrome-extension-1.0.0"
DEFAULT_PROFILE_DIR = "./.chrome-profile"
DEFAULT_VIDEO_DIR = "./address_videos"
DEFAULT_OUTPUT = "address_results.json"
DEFAULT_TIMEOUT = 90.0
AUTHOR_PREFIX = "Глушец"

ADDRESS_FIELDS = ("postcode", "city", "street", "house_no")

COOKIE_SELECTORS = [
    "button:has-text('Alle akzeptieren')",
    "button:has-text('Alles akzeptieren')",
    "button:has-text('Alle zulassen')",
    "button:has-text('Akzeptiere alles')",
    "button:has-text('Auswahl erlauben')",
    "button:has-text('Alle Cookies akzeptieren')",
    "button:has-text('Akzeptieren')",
    "button:has-text('Zustimmen')",
    "button:has-text('Einverstanden')",
    "button:has-text('Accept all')",
    "button:has-text('Accept All')",
    "button:has-text('I agree')",
    "#onetrust-accept-btn-handler",
    "#CybotCookiebotDialogBodyLevelButtonLevelOptinAllowAll",
    "#c-p-bn",
    "#CybotCookiebotDialogBodyButtonAccept",
    "button[aria-label='Accept all']",
    "button[aria-label='Alle akzeptieren']",
]

ADD_TO_CART_SELECTORS = [
    "button#product-addtocart-button",
    "button.tocart",
    "button.addtocart",
    "button.btn-cart",
    ".action.primary.tocart",
    "button:has-text('In den Warenkorb')",
    "button:has-text('Add to Cart')",
    "button:has-text('Add to cart')",
    "button:has-text('Add to basket')",
    "button:has-text('Kaufen')",
]

PRODUCT_LINK_SELECTORS = [
    ".product-item a.product-item-link",
    ".product-item-info a.product-item-link",
    ".product-item-info a",
    "li.product a",
    ".productbox a",
    "a.product-item-photo",
    "a.product-image",
    "a[href*='/product']",
    "a[href$='.html']",
]

CHECKOUT_BUTTON_SELECTORS = [
    "button[data-role='proceed-to-checkout']",
    "a[href*='/checkout']:has-text('Zur Kasse')",
    "a[href*='/checkout']:has-text('Checkout')",
    "button:has-text('Zur Kasse')",
    "button:has-text('Proceed to Checkout')",
    "button:has-text('Checkout')",
]

EXCLUDED_LINK_PARTS = (
    "cart",
    "checkout",
    "kasse",
    "login",
    "account",
    "customer",
    "wishlist",
    "agb",
    "datenschutz",
    "privacy",
    "impressum",
    "kontakt",
    "contact",
    "newsletter",
    "blog",
    "versand",
    "faq",
    "ueber-uns",
    "geschenkidee",
    "jubilaeum",
    "javascript:",
    "mailto:",
    "tel:",
)


def safe_filename(value: str) -> str:
    name = re.sub(r"[^\w.-]+", "_", value, flags=re.UNICODE).strip("._")
    return name[:120] or "company"


def has_text(value) -> bool:
    return value is not None and bool(str(value).strip())


def as_text(value) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def write_results(path: str, results: list[dict]) -> None:
    output = Path(path)
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_name(output.name + ".tmp")
    temporary.write_text(json.dumps(results, indent=2, ensure_ascii=False), encoding="utf-8")
    temporary.replace(output)


def resolve_extension_dir(value: str) -> Path:
    candidate = Path(value).expanduser().resolve()
    if (candidate / "manifest.json").is_file():
        return candidate

    fallback = Path("./extensions").resolve()
    if (fallback / "manifest.json").is_file():
        return fallback

    if fallback.is_dir():
        manifests = sorted(fallback.glob("*/manifest.json"))
        if len(manifests) == 1:
            return manifests[0].parent

    raise FileNotFoundError(f"В каталоге расширения нет manifest.json: {candidate}")


def select_companies(conn, company: str | None = None, limit: int | None = None) -> list[dict]:
    sql = """
        SELECT c.*
        FROM companies c
        LEFT JOIN videos v
               ON v.company_name = c.company_name
              AND COALESCE(BTRIM(v.video_url), '') <> ''
        WHERE v.company_name IS NULL
    """
    params: list = []

    if company:
        sql += " AND c.company_name = %s"
        params.append(company)

    sql += " ORDER BY c.id"

    if limit is not None:
        sql += " LIMIT %s"
        params.append(limit)

    with conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute(sql, params)
        return [dict(row) for row in cur.fetchall()]


def fetch_company(conn, company_id: int) -> dict | None:
    with conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute("SELECT * FROM companies WHERE id = %s", (company_id,))
        row = cur.fetchone()
        return dict(row) if row else None


def address_complete(address: dict) -> bool:
    return all(has_text(address.get(field)) for field in ADDRESS_FIELDS)


def update_company_address(conn, company_id: int, address: dict, status: int) -> None:
    values = [as_text(address.get(field)) for field in ADDRESS_FIELDS]
    values.extend([int(status), company_id])

    with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE companies
            SET postcode = CASE WHEN postcode IS NULL OR BTRIM(postcode) = '' THEN %s ELSE postcode END,
                city = CASE WHEN city IS NULL OR BTRIM(city) = '' THEN %s ELSE city END,
                street = CASE WHEN street IS NULL OR BTRIM(street) = '' THEN %s ELSE street END,
                house_no = CASE WHEN house_no IS NULL OR BTRIM(house_no) = '' THEN %s ELSE house_no END,
                status = %s,
                updated_at = NOW()
            WHERE id = %s
            """,
            values,
        )


def ensure_address(conn, row: dict) -> dict:
    current = {field: as_text(row.get(field)) for field in ADDRESS_FIELDS}
    missing_before = [field for field in ADDRESS_FIELDS if not current[field]]
    source = "db"

    if missing_before:
        print(f"[{row['id']}] {row['company_name']}: Impressum fallback: {', '.join(missing_before)}", flush=True)
        process_company(conn, row)
        fresh = fetch_company(conn, row["id"]) or row
        payload = fresh.get("raw_json") or {}
        extracted = payload.get("postal_address") if isinstance(payload, dict) else {}
        extracted = extracted if isinstance(extracted, dict) else {}

        address = {}
        for field in ADDRESS_FIELDS:
            address[field] = current[field] or as_text(extracted.get(field))

        source = "db+impressum" if any(current[field] for field in ADDRESS_FIELDS) else "impressum"
        status = int(CompanyStatus.OK) if address_complete(address) else int(CompanyStatus.ADDRESS_INCOMPLETE)
        update_company_address(conn, row["id"], address, status)
        return {
            "address": address,
            "source": source,
            "status": status,
            "complete": address_complete(address),
            "missing_before": missing_before,
        }

    status = int(CompanyStatus.OK)
    update_company_address(conn, row["id"], current, status)
    return {
        "address": current,
        "source": source,
        "status": status,
        "complete": True,
        "missing_before": [],
    }


def site_origin(url: str) -> str:
    parsed = urlparse(url)
    return f"{parsed.scheme}://{parsed.netloc}"


async def close_overlays(page: Page) -> None:
    try:
        await page.keyboard.press("Escape")
        await page.wait_for_timeout(250)
    except Exception:
        pass

    for selector in COOKIE_SELECTORS:
        locator = page.locator(selector).first
        try:
            if await locator.count() and await locator.is_visible():
                await locator.click(timeout=3000)
                await page.wait_for_timeout(700)
                return
        except Exception:
            continue


async def detect_extension(context: BrowserContext, page: Page, timeout_ms: int = 10000) -> tuple[str | None, str | None]:
    deadline = asyncio.get_running_loop().time() + timeout_ms / 1000

    while asyncio.get_running_loop().time() < deadline:
        for worker in context.service_workers:
            parts = worker.url.split("/")
            if len(parts) > 2 and parts[0] == "chrome-extension:":
                return parts[2], "service_worker"

        try:
            links = await page.eval_on_selector_all("link[rel='stylesheet']", "els => els.map(e => e.href)")
        except Exception:
            links = []

        for link in links:
            if link.startswith("chrome-extension://"):
                return link.split("/")[2], "content_script"

        await page.wait_for_timeout(500)

    return None, None


async def detect_page(page: Page) -> dict:
    state = {}

    for _ in range(10):
        try:
            state = await page.evaluate(DETECT_PAGE_JS)
        except Exception as error:
            state = {"platform": "Unknown", "cloudflare": False, "error": str(error)}

        if state.get("platform") != "Unknown" or state.get("cloudflare"):
            break

        await page.wait_for_timeout(500)

    if state.get("platform") == "Unknown":
        cookies = {cookie["name"] for cookie in await page.context.cookies()}
        if any(name == "form_key" or name.startswith("mage-cache-") for name in cookies):
            state["platform"] = "Magento"
            state["magento"] = True

    return state


async def read_cart(page: Page) -> dict:
    try:
        raw = await page.evaluate(MAGENTO_CART_JS)
    except Exception as error:
        return {"found": False, "in_cart": False, "summary_count": 0, "error": str(error)}

    if not raw or not raw.get("found"):
        return {"found": False, "in_cart": False, "summary_count": 0}

    cart = raw.get("cart") or {}
    summary_count = int(cart.get("summary_count") or 0)
    items = cart.get("items") or []
    items_count = int(cart.get("items_count") or 0)

    if not items_count and isinstance(items, (list, dict)):
        items_count = len(items)

    return {
        "found": True,
        "in_cart": summary_count > 0 or items_count > 0,
        "summary_count": summary_count,
        "items_count": items_count,
    }


async def wait_for_cart(page: Page, timeout_ms: int = 20000) -> dict:
    deadline = asyncio.get_running_loop().time() + timeout_ms / 1000
    last = {"found": False, "in_cart": False, "summary_count": 0}

    while asyncio.get_running_loop().time() < deadline:
        last = await read_cart(page)
        if last.get("in_cart"):
            return last

        counter = page.locator(".counter-number, .minicart-items .count, [data-block='minicart'] .counter-number").first
        try:
            if await counter.count() and await counter.is_visible():
                text = (await counter.inner_text()).strip()
                if text.isdigit() and int(text) > 0:
                    return {"found": True, "in_cart": True, "summary_count": int(text), "items_count": int(text)}
        except Exception:
            pass

        await page.wait_for_timeout(500)

    return last


async def product_candidates(page: Page) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()

    async def collect(selector: str) -> None:
        locator = page.locator(selector)
        count = await locator.count()
        for index in range(count):
            item = locator.nth(index)
            try:
                href = await item.evaluate("el => el.href || el.getAttribute('href')")
            except Exception:
                continue
            if not href or href in seen:
                continue
            if href.startswith(("#", "javascript:", "mailto:", "tel:")):
                continue
            try:
                in_navigation = await item.evaluate(
                    "el => !!el.closest('nav, header, footer, .navigation, .nav-sections, .header, .footer')"
                )
            except Exception:
                in_navigation = False
            if in_navigation:
                continue
            lowered = href.lower()
            if any(part in lowered for part in EXCLUDED_LINK_PARTS):
                continue
            seen.add(href)
            result.append(href)

    for selector in PRODUCT_LINK_SELECTORS:
        try:
            await collect(selector)
        except Exception:
            continue

    return result


async def on_product_page(page: Page) -> bool:
    url = (page.url or "").lower()
    if any(part in url for part in ("/checkout", "/cart", "/customer", "/wishlist")):
        return False

    button = await first_visible(
        page,
        [
            "#product-addtocart-button",
            "button#product-addtocart-button",
            "form#product_addtocart_form",
            "button.tocart",
            "button.addtocart",
            "button.btn-cart",
            ".product-info-main .action.primary.tocart",
        ],
    )
    return button is not None


async def find_add_to_cart(page: Page) -> object | None:
    for selector in ADD_TO_CART_SELECTORS:
        locator = page.locator(selector)
        count = await locator.count()
        for index in range(min(count, 12)):
            item = locator.nth(index)
            try:
                if not await item.is_visible():
                    continue
                if await item.evaluate(
                    "el => !!(el.closest('.product-item, .product-item-info, li.product, .productbox, .products-grid'))"
                ):
                    continue
                tabindex = await item.get_attribute("tabindex")
                if tabindex == "-1":
                    continue
                await item.scroll_into_view_if_needed(timeout=3000)
                box = await item.bounding_box()
                if not box or box["width"] <= 0 or box["height"] <= 0:
                    continue
                return item
            except Exception:
                continue
    return None


async def choose_required_options(page: Page) -> None:
    form = page.locator("form#product_addtocart_form").first
    scope = form if await form.count() else page

    try:
        date_input = scope.locator("#searchdate-console").first
        date_option = scope.locator(".add-to-cart-dropdown li[data-state='1'][data-content]").first
        if await date_input.count() and await date_input.is_visible() and await date_option.count():
            date_text = (await date_option.locator("[data-action='newspaper-start']").first.inner_text()).strip()
            await date_input.click()
            await date_input.fill(date_text)
            await page.wait_for_timeout(500)
            visible_option = scope.locator(".add-to-cart-dropdown li[data-state='1'][data-content]:visible").first
            if await visible_option.count():
                await visible_option.scroll_into_view_if_needed()
                await visible_option.click()
                await page.wait_for_timeout(500)
    except Exception:
        pass

    try:
        swatch_link = scope.locator(".configurable-swatch-list a.swatch-link").first
        if await swatch_link.count() and await swatch_link.is_visible():
            await swatch_link.scroll_into_view_if_needed()
            await swatch_link.click()
            await page.wait_for_timeout(500)
    except Exception:
        pass

    attributes = scope.locator(".swatch-attribute")
    for index in range(await attributes.count()):
        attribute = attributes.nth(index)
        try:
            selected = attribute.locator(".swatch-attribute-selected-option").first
            if await selected.count() and (await selected.inner_text()).strip():
                continue
            option = attribute.locator(".swatch-option:not(.disabled)").first
            if await option.count() and await option.is_visible():
                await option.scroll_into_view_if_needed()
                await option.click()
                await page.wait_for_timeout(500)
        except Exception:
            continue

    selects = scope.locator("select[required], select.super-attribute-select, select.swatch-select, select.product-custom-option, select.admin__control-select")
    for index in range(await selects.count()):
        select = selects.nth(index)
        try:
            current = (await select.input_value()).strip()
            if current and current != "0":
                continue
            options = select.locator("option")
            for option_index in range(await options.count()):
                option = options.nth(option_index)
                value = (await option.get_attribute("value") or "").strip()
                disabled = await option.get_attribute("disabled")
                if value and value != "0" and disabled is None:
                    try:
                        await select.select_option(value=value, timeout=3000)
                    except Exception:
                        await select.evaluate(
                            """(el, value) => {
                                el.value = value;
                                el.dispatchEvent(new Event('change', {bubbles: true}));
                            }""",
                            value,
                        )
                    await page.wait_for_timeout(300)
                    break
        except Exception:
            continue

    text_inputs = scope.locator("input[type='text'][required], input[type='text'][aria-required='true'], input[type='text'].product-custom-option, textarea[required], textarea.product-custom-option")
    for index in range(await text_inputs.count()):
        field = text_inputs.nth(index)
        try:
            if not await field.is_visible():
                continue
            if (await field.input_value()).strip():
                continue
            await field.fill("RAL 7016")
            await page.wait_for_timeout(200)
        except Exception:
            continue

    checked_names: set[str] = set()
    radios = scope.locator("input[type='radio']")
    for index in range(await radios.count()):
        radio = radios.nth(index)
        try:
            name = await radio.get_attribute("name") or f"radio-{index}"
            if name in checked_names:
                continue
            if await radio.is_visible() and await radio.is_enabled():
                if await radio.is_checked():
                    checked_names.add(name)
                    continue
                await radio.check()
                checked_names.add(name)
                await page.wait_for_timeout(250)
        except Exception:
            continue


async def verify_cart_page(page: Page, origin: str, timeout: float) -> dict:
    if "/checkout/cart" not in page.url:
        try:
            await page.goto(origin.rstrip("/") + "/checkout/cart/", wait_until="domcontentloaded", timeout=int(min(timeout, 45) * 1000))
            await page.wait_for_timeout(1500)
        except Exception:
            return {"found": False, "in_cart": False, "summary_count": 0}

    try:
        data = await page.evaluate(
            """() => {
                const empty = document.querySelector('.cart-empty, .block-cart-failed');
                const rows = document.querySelectorAll('tbody.cart.item, tr.item-info, .cart-items .item, .cart.item, .cart.table-wrapper tbody tr');
                const deleteButtons = document.querySelectorAll('a.action.action-delete, .cart.item .action-delete, a[href*="/cart/delete/"]');
                const cartInputs = document.querySelectorAll('input[name="cart[]"], input[name="cart"]');
                const text = (document.body?.innerText || "").slice(0, 8000);
                return {
                    empty: !!empty,
                    noItemsText: /Sie haben keine Artikel im Warenkorb|Ihr Warenkorb ist leer/i.test(text),
                    rows: rows.length,
                    deletes: deleteButtons.length,
                    cartInputs: cartInputs.length,
                    text,
                };
            }"""
        )
    except Exception:
        return {"found": False, "in_cart": False, "summary_count": 0}

    text = data.get("text") or ""
    matches = [int(value) for value in re.findall(r"(\d+)\s+Artikel", text, re.I)]
    text_count = max(matches) if matches else 0
    count = max(int(data.get("rows") or 0), int(data.get("deletes") or 0), int(data.get("cartInputs") or 0), text_count)
    in_cart = count > 0 and not data.get("empty") and not data.get("noItemsText")
    return {"found": True, "in_cart": in_cart, "summary_count": count, "items_count": count}


async def add_product_to_cart(page: Page, timeout: float, origin: str = "", wait_ms: int = 12000) -> dict:
    button = await find_add_to_cart(page)
    if button is None:
        return {"found": False, "in_cart": False, "summary_count": 0, "reason": "no add-to-cart button"}

    await choose_required_options(page)
    await button.scroll_into_view_if_needed()
    try:
        await button.click(timeout=int(min(timeout, 20) * 1000))
    except Exception as error:
        return {"found": False, "in_cart": False, "summary_count": 0, "reason": f"add-to-cart click failed: {error}"}

    await page.wait_for_timeout(1500)
    cart = await wait_for_cart(page, timeout_ms=wait_ms)
    if cart.get("in_cart"):
        return cart

    if origin:
        cart = await verify_cart_page(page, origin, timeout)
        if cart.get("in_cart"):
            return cart

    return cart


async def open_product(page: Page, timeout: float) -> bool:
    if await on_product_page(page) and await find_add_to_cart(page) is not None:
        return True

    queue = await product_candidates(page)
    visited: set[str] = set()
    attempts = 0

    while queue and attempts < 10:
        candidate = queue.pop(0)
        if candidate in visited:
            continue
        visited.add(candidate)
        attempts += 1

        try:
            await page.goto(candidate, wait_until="domcontentloaded", timeout=int(min(timeout, 60) * 1000))
            await page.wait_for_timeout(1500)
            await close_overlays(page)
        except Exception:
            continue

        if await on_product_page(page) and await find_add_to_cart(page) is not None:
            return True

        sub_candidates = await product_candidates(page)
        new_candidates = [item for item in sub_candidates if item not in visited and item not in queue][:20]
        if new_candidates:
            queue = new_candidates + queue

    return False


async def address_form_ready(page: Page) -> bool:
    country = await first_visible(page, COUNTRY_SELECTORS)
    postcode = await first_visible(page, POSTCODE_SELECTORS)
    city = await first_visible(page, CITY_SELECTORS)
    street = await first_visible(page, STREET_SELECTORS)
    return country is not None and postcode is not None and city is not None and street is not None


async def advance_checkout_step(page: Page) -> bool:
    try:
        guest_radio = page.locator("input[name='checkout_method'][value='guest']").first
        guest_button = page.locator("#onepage-guest-register-button").first
        if await guest_button.count() and await guest_button.is_visible():
            if await guest_radio.count() and await guest_radio.is_visible() and not await guest_radio.is_checked():
                await guest_radio.check()
            await guest_button.scroll_into_view_if_needed()
            await guest_button.click()
            await page.wait_for_timeout(2000)
            return True
    except Exception:
        pass

    selectors = [
        "button:has-text('Fortsetzen')",
        "button:has-text('FORTSETZEN')",
        "button:has-text('Fortfahren')",
        "button:has-text('FORFAHREN')",
        "button:has-text('Weiter')",
        "button:has-text('Continue')",
        "a:has-text('Weiter')",
        "button:has-text('Nächster Schritt')",
        "button:has-text('Zur Lieferadresse')",
        "a:has-text('Als Gast zur Kasse gehen')",
        "button:has-text('Als Gast zur Kasse gehen')",
        "a:has-text('Continue as Guest')",
        "button:has-text('Continue as Guest')",
    ]

    for selector in selectors:
        locator = page.locator(selector).first
        try:
            if not await locator.count() or not await locator.is_visible() or not await locator.is_enabled():
                continue
            text = (await locator.inner_text()).strip().lower()
            if any(word in text for word in ("bestell", "kaufen", "zahlungspflichtig", "abschicken", "order", "pay now")):
                continue
            await locator.scroll_into_view_if_needed()
            await locator.click(timeout=5000)
            await page.wait_for_timeout(2500)
            return True
        except Exception:
            continue

    return False


async def wait_for_address_form(page: Page, timeout_ms: int = 45000) -> bool:
    deadline = asyncio.get_running_loop().time() + timeout_ms / 1000
    step_attempts = 0

    while asyncio.get_running_loop().time() < deadline:
        if await address_form_ready(page):
            form = page.locator("form.form-shipping-address").first
            try:
                if await form.count():
                    await form.scroll_into_view_if_needed()
                else:
                    field = await first_visible(page, ["input[name='postcode']", "select[name='country_id']"])
                    if field is not None:
                        await field.scroll_into_view_if_needed()
            except Exception:
                pass
            return True

        if "/checkout/cart" in page.url:
            for selector in CHECKOUT_BUTTON_SELECTORS:
                locator = page.locator(selector).first
                try:
                    if await locator.count() and await locator.is_visible():
                        await locator.click(timeout=5000)
                        break
                except Exception:
                    continue
        elif step_attempts < 4:
            if await advance_checkout_step(page):
                step_attempts += 1
                continue

        await page.wait_for_timeout(750)

    return False


async def go_to_checkout(page: Page, origin: str, timeout: float) -> bool:
    for selector in CHECKOUT_BUTTON_SELECTORS:
        locator = page.locator(selector).first
        try:
            if await locator.count() and await locator.is_visible():
                await locator.scroll_into_view_if_needed()
                await locator.click(timeout=5000)
                await page.wait_for_timeout(2500)
                break
        except Exception:
            continue

    if not await address_form_ready(page):
        try:
            await page.goto(origin.rstrip("/") + "/checkout/#shipping", wait_until="domcontentloaded", timeout=int(timeout * 1000))
        except Exception:
            return False

    await close_overlays(page)
    return await wait_for_address_form(page)


async def retry_other_products(page: Page, web: str, origin: str, timeout: float) -> dict:
    last = {"found": False, "in_cart": False, "summary_count": 0}
    try:
        await page.goto(web, wait_until="domcontentloaded", timeout=int(timeout * 1000))
        await page.wait_for_timeout(1500)
        await close_overlays(page)
        candidates = await product_candidates(page)
    except Exception:
        return last

    for candidate in candidates[1:6]:
        try:
            await page.goto(candidate, wait_until="domcontentloaded", timeout=int(min(timeout, 60) * 1000))
            await page.wait_for_timeout(1500)
            await close_overlays(page)
            if not await on_product_page(page):
                continue
            last = await add_product_to_cart(page, timeout, origin, wait_ms=5000)
            if last.get("in_cart"):
                return last
        except Exception:
            continue

    return last


async def prepare_checkout(page: Page, web: str, timeout: float) -> tuple[bool, str | None, dict]:
    origin = site_origin(web)
    await page.goto(web, wait_until="domcontentloaded", timeout=int(timeout * 1000))
    await page.wait_for_timeout(2000)
    await close_overlays(page)

    state = await detect_page(page)
    if state.get("cloudflare"):
        return False, "blocked", state

    if state.get("platform") != "Magento":
        return False, "non_magento", state

    opened = await open_product(page, timeout)
    if not opened:
        return False, "cart_not_verified", state

    cart = await add_product_to_cart(page, timeout, origin)
    if not cart.get("in_cart"):
        cart = await retry_other_products(page, web, origin, timeout)
    if not cart.get("in_cart"):
        return False, "cart_not_verified", state

    if not await go_to_checkout(page, origin, timeout):
        return False, "checkout_not_reached", state

    await page.wait_for_timeout(2000)
    await reset_address_fields(page)
    await page.bring_to_front()
    return True, None, state


def result_base(row: dict, extension_id: str | None) -> dict:
    return {
        "company_name": row["company_name"],
        "company_id": row["id"],
        "status": "failed",
        "video_path": None,
        "video_url": None,
        "address_source": None,
        "address": None,
        "country": None,
        "city_autofilled": False,
        "city_suggested": False,
        "street_suggested": False,
        "house_no_separate": False,
        "extension_id": extension_id,
        "error": None,
        "duration_sec": None,
    }


async def capture_company(context: BrowserContext, args, row: dict, address_info: dict, extension_id: str | None) -> dict:
    result = result_base(row, extension_id)
    result["address_source"] = address_info["source"]
    result["address"] = address_info["address"]
    result["country"] = "Deutschland"
    started = time.monotonic()

    page = context.pages[-1] if context.pages else await context.new_page()
    recording = False
    video_path: Path | None = None

    try:
        ready, error_status, state = await prepare_checkout(page, row["web"], args.timeout)
        result["platform"] = state.get("platform")
        result["cloudflare"] = bool(state.get("cloudflare"))

        if not ready:
            result["status"] = error_status or "checkout_not_reached"
            result["error"] = f"checkout preparation failed: {error_status}"
            return result

        video_dir = Path(args.video_dir).expanduser().resolve()
        video_dir.mkdir(parents=True, exist_ok=True)
        video_path = video_dir / f"{AUTHOR_PREFIX}_{safe_filename(row['company_name'])}_{int(time.time())}.webm"
        video_path.unlink(missing_ok=True)

        page = context.pages[-1]
        await page.screencast.show_actions(cursor="pointer", duration=600)
        await page.screencast.start(path=str(video_path), size={"width": args.width, "height": args.height}, fps=25)
        recording = True

        entry = await enter_postal_address(page, address_info["address"])
        result.update(
            {
                "city_autofilled": entry.city_autofilled,
                "city_suggested": entry.city_suggested,
                "street_suggested": entry.street_suggested,
                "house_no_separate": entry.house_no_separate,
                "country": "Deutschland",
                "field_values": entry.values,
                "address_entry_errors": entry.errors,
            }
        )

        await page.wait_for_timeout(1500)
        await page.screencast.stop()
        recording = False

        if not video_path.is_file() or video_path.stat().st_size == 0:
            result["status"] = "recording_failed"
            result["error"] = "screencast did not write a video file"
            return result

        result["video_path"] = str(video_path)

        if args.skip_upload:
            result["status"] = "success"
            return result

        if not args.server:
            result["status"] = "upload_failed"
            result["error"] = "SERVER_URL/--server is not set"
            return result

        video_url = UploadVideo(args.server, video_path, row["company_name"])
        result["video_url"] = video_url
        result["status"] = "success"
        return result

    except PlaywrightTimeoutError as error:
        result["status"] = "failed"
        result["error"] = f"timeout: {error}"
        return result
    except Exception as error:
        result["status"] = "failed"
        result["error"] = str(error)
        if args.verbose:
            traceback.print_exc()
        return result
    finally:
        if recording:
            try:
                await page.screencast.stop()
            except Exception:
                pass
        result["duration_sec"] = round(time.monotonic() - started, 2)
        try:
            await page.close()
        except Exception:
            pass


async def run(args) -> int:
    load_dotenv(args.env_file, override=False)

    args.extension_dir = args.extension_dir or os.environ.get("QWFV_EXTENSION_DIR") or DEFAULT_EXTENSION_DIR
    args.profile_dir = args.profile_dir or os.environ.get("QWFV_PROFILE_DIR") or DEFAULT_PROFILE_DIR
    args.video_dir = args.video_dir or os.environ.get("QWFV_VIDEO_DIR") or DEFAULT_VIDEO_DIR

    if not os.environ.get("DB_HOST"):
        print("DB_* переменные не заданы. Проверь .env", file=sys.stderr)
        return 2

    extension_dir = resolve_extension_dir(args.extension_dir)

    if not args.server:
        args.server = os.environ.get("SERVER_URL")

    init_db()
    conn = connect()
    conn.autocommit = True

    results: list[dict] = []
    exit_code = 0
    context: BrowserContext | None = None
    playwright = None
    extension_id: str | None = None

    try:
        rows = select_companies(conn, company=args.company, limit=args.limit)
        print(f"Компаний к обработке: {len(rows)}", flush=True)

        if not rows:
            write_results(args.output, results)
            return 0

        profile_dir = Path(args.profile_dir).expanduser().resolve()

        if args.fresh_profile:
            shutil.rmtree(profile_dir, ignore_errors=True)

        profile_dir.mkdir(parents=True, exist_ok=True)

        playwright = await async_playwright().start()
        context = await playwright.chromium.launch_persistent_context(
            str(profile_dir),
            headless=False,
            viewport={"width": args.width, "height": args.height},
            locale="de-DE",
            args=[
                f"--disable-extensions-except={extension_dir}",
                f"--load-extension={extension_dir}",
                "--no-sandbox",
                "--disable-dev-shm-usage",
                "--disable-blink-features=AutomationControlled",
            ],
        )
        await context.add_init_script(STEALTH_JS)

        first_page = context.pages[0] if context.pages else await context.new_page()
        probe_url = next((row["web"] for row in rows if has_text(row.get("web"))), "https://example.com")
        await first_page.goto(probe_url, wait_until="domcontentloaded", timeout=int(args.timeout * 1000))
        await first_page.wait_for_timeout(1000)
        extension_id, extension_method = await detect_extension(context, first_page)

        print(f"Extension: {extension_id or 'NOT LOADED'} ({extension_method or 'none'})", flush=True)

        if not extension_id:
            print("QWFV extension не загрузилось в persistent Chromium", file=sys.stderr)
            return 3

        for index, row in enumerate(rows, start=1):
            print(f"\n[{index}/{len(rows)}] {row['company_name']}", flush=True)

            if not has_text(row.get("web")):
                result = result_base(row, extension_id)
                result["status"] = "no_website"
                result["error"] = "web is empty"
                results.append(result)
                write_results(args.output, results)
                continue

            address_info = ensure_address(conn, row)

            if not address_info["complete"]:
                result = result_base(row, extension_id)
                result["status"] = "address_incomplete"
                result["address_source"] = address_info["source"]
                result["address"] = address_info["address"]
                result["error"] = "postcode/city/street/house_no still incomplete after Impressum fallback"
                results.append(result)
                write_results(args.output, results)
                continue

            result = await capture_company(context, args, row, address_info, extension_id)
            results.append(result)
            write_results(args.output, results)

            print(f"{row['company_name']}: {result['status']} {result['video_url'] or ''}", flush=True)

            if args.stop_on_first and result["status"] == "success":
                break

            if result["status"] == "failed":
                exit_code = 1

    except Exception as error:
        print(f"Fatal: {error}", file=sys.stderr)
        if args.verbose:
            traceback.print_exc()
        return 1
    finally:
        if context is not None:
            try:
                await context.close()
            except Exception:
                pass
        if playwright is not None:
            try:
                await playwright.stop()
            except Exception:
                pass
        conn.close()

    write_results(args.output, results)
    return exit_code


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Запись ввода почтового адреса на Magento checkout с QWFV-расширением")
    parser.add_argument("--company")
    parser.add_argument("--limit", type=int)
    parser.add_argument("--extension-dir", default=None)
    parser.add_argument("--profile-dir", default=None)
    parser.add_argument("--server", default=None)
    parser.add_argument("--video-dir", default=None)
    parser.add_argument("--width", type=int, default=1280)
    parser.add_argument("--height", type=int, default=720)
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT)
    parser.add_argument("--stop-on-first", action="store_true")
    parser.add_argument("--env-file", default=".env")
    parser.add_argument("--output", default=DEFAULT_OUTPUT)
    parser.add_argument("--fresh-profile", action="store_true")
    parser.add_argument("--skip-upload", action="store_true")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args(argv)

    if args.limit is not None and args.limit <= 0:
        parser.error("--limit должен быть больше 0")

    if args.width <= 0 or args.height <= 0:
        parser.error("--width/--height должны быть больше 0")

    if args.timeout <= 0:
        parser.error("--timeout должен быть больше 0")

    return args


def main(argv=None) -> int:
    return asyncio.run(run(parse_args(argv)))


if __name__ == "__main__":
    raise SystemExit(main())
