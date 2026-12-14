from __future__ import annotations

import asyncio
import random
import re
import unicodedata
from dataclasses import dataclass, field

from playwright.async_api import Locator, Page

DEFAULT_PAUSE_MIN_MS = 500
DEFAULT_PAUSE_MAX_MS = 700

COUNTRY_SELECTORS = [
    "form.form-shipping-address select[name='country_id']",
    "select[name='country_id']",
    "select[name='country']",
    "select[name='billing[country_id]']",
    "select[name='shipping[country_id]']",
]

POSTCODE_SELECTORS = [
    "form.form-shipping-address input[name='postcode']",
    "input[name='postcode']",
    "input[name='zip']",
    "input[name='zipcode']",
    "input[name='billing[postcode]']",
    "input[name='shipping[postcode]']",
]

CITY_SELECTORS = [
    "form.form-shipping-address input[name='city']",
    "input[name='city']",
    "input[name='town']",
    "input[name='billing[city]']",
    "input[name='shipping[city]']",
]

STREET_SELECTORS = [
    "form.form-shipping-address input[name='street[0]']",
    "input[name='street[0]']",
    "input[name='street[]']",
    "input[name='street']",
    "input[name='address1']",
    "input[name='billing[street][]']",
    "input[name='shipping[street][]']",
    "input[id='billing:street1']",
    "input[id='shipping:street1']",
]

HOUSE_NO_SELECTORS = [
    "input[name='house_no']",
    "input[name='house_number']",
    "input[name='houseNumber']",
    "input[name='street_number']",
    "input[name='streetNumber']",
]

SUGGESTION_BOX_SELECTORS = [
    ".q-autocomplete-suggestions",
    ".q-autocomplete-container",
    "[role='listbox']",
    ".autocomplete-suggestions",
    ".ui-autocomplete",
]

SUGGESTION_OPTION_SELECTORS = [
    ".q-autocomplete-suggestion",
    "[role='option']",
    "li[data-value]",
    ".autocomplete-suggestion",
    ".ui-menu-item",
]

COUNTRY_VALUES = {
    "deutschland": "DE",
    "germany": "DE",
    "de": "DE",
}


@dataclass
class AddressEntryResult:
    country: str = ""
    postcode: str = ""
    city: str = ""
    street: str = ""
    house_no: str = ""
    city_autofilled: bool = False
    city_suggested: bool = False
    street_suggested: bool = False
    house_no_separate: bool = False
    values: dict[str, str] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)


def normalize_text(value: str | None) -> str:
    text = unicodedata.normalize("NFKC", str(value or "")).casefold().strip()
    text = text.replace("ß", "ss")
    text = re.sub(r"\s+", " ", text)
    return text


def normalize_street(value: str | None) -> str:
    text = normalize_text(value)
    text = text.replace("straße", "strasse").replace("strasse", "str").replace("str.", "str")
    text = re.sub(r"[^\w\s]", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def _match_score(candidate: str | None, target: str, kind: str) -> int:
    candidate_norm = normalize_text(candidate)
    target_norm = normalize_text(target)

    if kind == "street":
        candidate_norm = normalize_street(candidate)
        target_norm = normalize_street(target)

    if not candidate_norm or not target_norm:
        return 0

    if candidate_norm == target_norm:
        return 100

    if candidate_norm.startswith(target_norm) or target_norm.startswith(candidate_norm):
        return 80

    if target_norm in candidate_norm or candidate_norm in target_norm:
        return 60

    return 0


async def first_visible(page: Page, selectors: list[str]) -> Locator | None:
    for selector in selectors:
        locator = page.locator(selector)
        count = await locator.count()
        for index in range(count):
            item = locator.nth(index)
            try:
                if await item.is_visible():
                    return item
            except Exception:
                continue
    return None


async def read_value(locator: Locator | None) -> str:
    if locator is None:
        return ""
    try:
        return (await locator.input_value()).strip()
    except Exception:
        return ""


async def _visible_boxes(page: Page) -> list[Locator]:
    boxes: list[Locator] = []
    seen: set[int] = set()

    for selector in SUGGESTION_BOX_SELECTORS:
        locator = page.locator(selector)
        count = await locator.count()
        for index in range(count):
            box = locator.nth(index)
            try:
                if not await box.is_visible():
                    continue
                handle = id(box)
                if handle in seen:
                    continue
                seen.add(handle)
                boxes.append(box)
            except Exception:
                continue

    return boxes


async def _visible_options(page: Page) -> list[Locator]:
    options: list[Locator] = []

    for box in await _visible_boxes(page):
        for selector in SUGGESTION_OPTION_SELECTORS:
            locator = box.locator(selector)
            count = await locator.count()
            for index in range(count):
                option = locator.nth(index)
                try:
                    if await option.is_visible():
                        options.append(option)
                except Exception:
                    continue

    if options:
        return options

    for selector in [*SUGGESTION_OPTION_SELECTORS, "[role='listbox'] li", "[role='option']"]:
        locator = page.locator(selector)
        count = await locator.count()
        for index in range(count):
            option = locator.nth(index)
            try:
                if await option.is_visible():
                    options.append(option)
            except Exception:
                continue

    return options


async def _option_value(option: Locator) -> str:
    for attribute in ("val", "data-value", "value", "aria-label"):
        try:
            value = await option.get_attribute(attribute)
            if value:
                return value.strip()
        except Exception:
            continue
    try:
        return (await option.inner_text()).strip()
    except Exception:
        return ""


async def find_suggestion(page: Page, target: str, kind: str) -> Locator | None:
    options = await _visible_options(page)
    best: tuple[int, Locator] | None = None

    for option in options:
        value = await _option_value(option)
        score = _match_score(value, target, kind)

        if score == 0 and kind == "street":
            try:
                text = await option.inner_text()
            except Exception:
                text = ""
            score = _match_score(text, target, kind)

        if score <= 0:
            continue

        if best is None or score > best[0]:
            best = (score, option)
            if score == 100:
                break

    return best[1] if best is not None else None


async def clear_field(page: Page, locator: Locator) -> None:
    await locator.scroll_into_view_if_needed()
    await locator.click()
    await page.keyboard.press("Control+A")
    await page.keyboard.press("Backspace")
    await locator.fill("")

    value = await read_value(locator)

    if value:
        await locator.evaluate(
            """element => {
                element.value = '';
                element.dispatchEvent(new Event('input', {bubbles: true}));
                element.dispatchEvent(new Event('change', {bubbles: true}));
                element.dispatchEvent(new KeyboardEvent('keyup', {bubbles: true}));
            }"""
        )
        await page.wait_for_timeout(150)


async def type_letter_by_letter(page: Page, locator: Locator, text: str, kind: str, result: AddressEntryResult) -> bool:
    await clear_field(page, locator)

    found: Locator | None = None

    for index, char in enumerate(text):
        await locator.type(char, delay=40)
        await page.wait_for_timeout(random.randint(DEFAULT_PAUSE_MIN_MS, DEFAULT_PAUSE_MAX_MS))

        found = await find_suggestion(page, text, kind)
        if found is not None:
            await found.click()
            await page.wait_for_timeout(400)
            return True

        if index == len(text) - 1:
            await page.wait_for_timeout(700)
            found = await find_suggestion(page, text, kind)
            if found is not None:
                await found.click()
                await page.wait_for_timeout(400)
                return True

    return False


async def reset_address_fields(page: Page) -> None:
    for selectors in (POSTCODE_SELECTORS, CITY_SELECTORS, STREET_SELECTORS, HOUSE_NO_SELECTORS):
        locator = await first_visible(page, selectors)
        if locator is not None and await read_value(locator):
            await clear_field(page, locator)
            await page.wait_for_timeout(200)

    house_no = await find_house_number_field(page)
    if house_no is not None and await read_value(house_no):
        await clear_field(page, house_no)
        await page.wait_for_timeout(200)

    await page.wait_for_timeout(500)


async def set_country(page: Page, country: str = "Deutschland") -> str:
    select = await first_visible(page, COUNTRY_SELECTORS)
    if select is None:
        raise RuntimeError("Не найден select страны на checkout")

    await select.scroll_into_view_if_needed()
    await select.click()
    await page.wait_for_timeout(200)

    value = COUNTRY_VALUES.get(normalize_text(country), "DE")

    try:
        await select.select_option(value=value)
    except Exception:
        try:
            await select.select_option(label=country)
        except Exception:
            await select.select_option(label="Germany")

    await page.wait_for_timeout(1200)

    selected = await read_value(select)
    if selected and selected.upper() not in {"DE", "DEU"}:
        raise RuntimeError(f"Страна не переключилась на Deutschland: {selected}")

    return selected or value


async def wait_city_autofill(page: Page, locator: Locator, timeout_ms: int = 6000) -> str:
    deadline = asyncio.get_running_loop().time() + timeout_ms / 1000

    while asyncio.get_running_loop().time() < deadline:
        value = await read_value(locator)
        if value:
            return value
        await page.wait_for_timeout(250)

    return ""


async def find_house_number_field(page: Page) -> Locator | None:
    direct = await first_visible(page, HOUSE_NO_SELECTORS)

    if direct is not None:
        return direct

    locator = page.locator("form.form-shipping-address input[type='text'], .checkout-shipping-address input[type='text'], input[type='text']")

    for index in range(await locator.count()):
        field = locator.nth(index)
        try:
            if not await field.is_visible():
                continue
            label = await field.evaluate(
                """element => {
                    const wrapper = element.closest('.field');
                    const label = wrapper ? wrapper.querySelector('label') : null;
                    const forLabel = element.id ? document.querySelector(`label[for="${element.id}"]`) : null;
                    return (label?.innerText || forLabel?.innerText || '').trim();
                }"""
            )
        except Exception:
            continue

        normalized = normalize_text(label)

        if re.search(r"hausnummer|hausnr|house\s*(number|no)|street\s*(number|no)", normalized):
            return field

    return None


async def fill_house_number(page: Page, street: Locator, house_no: str, result: AddressEntryResult) -> None:
    separate = await find_house_number_field(page)

    if separate is not None:
        await clear_field(page, separate)
        await separate.type(house_no, delay=100)
        result.house_no_separate = True
        return

    current = await read_value(street)

    if normalize_text(house_no) in normalize_text(current).split():
        return

    separator = "" if current.endswith(" ") else " "
    await street.click()
    await street.type(separator + house_no, delay=120)
    await page.wait_for_timeout(300)


async def enter_postal_address(page: Page, address: dict, *, country: str = "Deutschland", postcode_timeout_ms: int = 6000) -> AddressEntryResult:
    result = AddressEntryResult(
        country=country,
        postcode=str(address.get("postcode") or "").strip(),
        city=str(address.get("city") or "").strip(),
        street=str(address.get("street") or "").strip(),
        house_no=str(address.get("house_no") or "").strip(),
    )

    result.country = await set_country(page, country)

    postcode = await first_visible(page, POSTCODE_SELECTORS)
    city = await first_visible(page, CITY_SELECTORS)
    street = await first_visible(page, STREET_SELECTORS)

    if postcode is None or city is None or street is None:
        missing = [name for name, locator in (("postcode", postcode), ("city", city), ("street", street)) if locator is None]
        raise RuntimeError(f"Не найдены поля адреса: {', '.join(missing)}")

    await clear_field(page, city)
    await clear_field(page, postcode)
    await page.wait_for_timeout(500)

    if await read_value(postcode):
        await clear_field(page, postcode)
        await page.wait_for_timeout(300)

    await postcode.scroll_into_view_if_needed()
    await postcode.click()
    await postcode.type(result.postcode, delay=90)

    autofilled_city = await wait_city_autofill(page, city, timeout_ms=postcode_timeout_ms)
    result.city_autofilled = bool(autofilled_city)

    if autofilled_city and _match_score(autofilled_city, result.city, "city") == 0:
        result.errors.append(f"Автозаполнение города дало '{autofilled_city}', ожидался '{result.city}'")
        result.city_autofilled = False

    if not result.city_autofilled:
        result.city_suggested = await type_letter_by_letter(page, city, result.city, "city", result)
        if not result.city_suggested:
            await city.fill(result.city)
            await page.wait_for_timeout(300)

    result.street_suggested = await type_letter_by_letter(page, street, result.street, "street", result)
    if not result.street_suggested:
        await street.fill(result.street)
        await page.wait_for_timeout(300)

    await fill_house_number(page, street, result.house_no, result)

    house_field = await find_house_number_field(page)

    result.values = {
        "country": result.country,
        "postcode": await read_value(postcode),
        "city": await read_value(city),
        "street": await read_value(street),
        "house_no": await read_value(house_field) if house_field is not None else result.house_no,
    }

    return result
