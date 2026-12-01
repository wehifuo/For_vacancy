from __future__ import annotations

import argparse
import json
import os
import re
import sys
import asyncio
import shutil
import socket
import tempfile
import time

from browser_use import Agent, Browser, Tools
from pathlib import Path
from urllib.parse import unquote, urlparse
from dotenv import load_dotenv
from dataclasses import dataclass

import requests
from playwright.async_api import async_playwright

from js_snippets import DETECT_PAGE_JS, MAGENTO_CART_JS, STEALTH_JS

DEFAULT_URLS = "urls.txt"
DEFAULT_OUTPUT = "results.json"
DEFAULT_SCREENSHOT_DIR = "checkout_screenshots"
DEFAULT_MODEL = "deepseek-flash"
DEFAULT_MAX_STEPS = 80
DEFAULT_TIMEOUT = 300.0
PROMPT_FILE = Path(__file__).resolve().parent / "agent_prompt.txt"

CURRENT_URL = ""
CURRENT_CDP_URL = ""


@dataclass
class BrowserRuntime:
    playwright: object
    context: object
    cdp_url: str
    port: int
    profile_dir: Path
    temporary_profile: bool


async def launch_browser(args) -> BrowserRuntime:
    port = args.cdp_port or find_free_port()

    if args.profile_dir:
        profile_dir = Path(args.profile_dir).expanduser().resolve()
        temporary_profile = False
    else:
        profile_dir = Path(tempfile.mkdtemp(prefix="magento-agent-"))
        temporary_profile = True

    proxy = parse_proxy(args.proxy)
    playwright = await async_playwright().start()

    launch_kwargs = {
        "user_data_dir": str(profile_dir),
        "headless": args.headless,
        "viewport": {"width": 1440, "height": 900},
        "args": [
            f"--remote-debugging-port={port}",
            "--remote-allow-origins=*",
            "--no-sandbox",
            "--disable-dev-shm-usage",
            "--disable-blink-features=AutomationControlled",
        ],
    }

    if args.executable_path:
        launch_kwargs["executable_path"] = args.executable_path
    elif args.channel:
        launch_kwargs["channel"] = args.channel

    if proxy:
        launch_kwargs["proxy"] = proxy

    if args.user_agent:
        launch_kwargs["user_agent"] = args.user_agent

    try:
        context = await playwright.chromium.launch_persistent_context(**launch_kwargs)

        stealth_js = STEALTH_JS
        if args.stealth_js:
            stealth_js = Path(args.stealth_js).read_text(encoding="utf-8")

        await context.add_init_script(stealth_js)

        cookies = load_cookies(args.cookies)
        if cookies:
            await context.add_cookies(cookies)

        wait_for_cdp(port)

        return BrowserRuntime(
            playwright=playwright,
            context=context,
            cdp_url=f"http://127.0.0.1:{port}",
            port=port,
            profile_dir=profile_dir,
            temporary_profile=temporary_profile,
        )

    except Exception:
        await playwright.stop()
        if temporary_profile:
            shutil.rmtree(profile_dir, ignore_errors=True)
        raise


async def close_browser(runtime: BrowserRuntime) -> None:
    try:
        await runtime.context.close()
    finally:
        await runtime.playwright.stop()

        if runtime.temporary_profile:
            shutil.rmtree(runtime.profile_dir, ignore_errors=True)


async def open_url(runtime: BrowserRuntime, url: str) -> tuple[str, int | None, str | None]:
    page = runtime.context.pages[0] if runtime.context.pages else await runtime.context.new_page()
    response = await page.goto(url, wait_until="domcontentloaded", timeout=30_000)
    await page.bring_to_front()
    status = response.status if response else None
    server = response.headers.get("server") if response else None
    return page.url, status, server


async def probe_browser(args) -> None:
    runtime = await launch_browser(args)

    try:
        info = wait_for_cdp(runtime.port)
        print(
            json.dumps(
                {
                    "cdp_url": runtime.cdp_url,
                    "browser": info.get("Browser"),
                    "profile_dir": str(runtime.profile_dir),
                    "temporary_profile": runtime.temporary_profile,
                },
                indent=2,
                ensure_ascii=False,
            )
        )
    finally:
        await close_browser(runtime)


def _safe_int(value) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def normalize_cart_payload(data: dict | None) -> dict:
    if not isinstance(data, dict):
        return {"found": False, "in_cart": False, "summary_count": 0, "items_count": 0, "subtotal": None}

    cart = data.get("cart")

    if not isinstance(cart, dict):
        cart = data if "summary_count" in data else {}

    summary_count = _safe_int(cart.get("summary_count"))
    items = cart.get("items")
    items_count = _safe_int(cart.get("items_count"))

    if not items_count and isinstance(items, (list, dict)):
        items_count = len(items)

    subtotal = cart.get("subtotalAmount") or cart.get("subtotal")

    return {
        "found": True,
        "in_cart": summary_count > 0 or items_count > 0,
        "summary_count": summary_count,
        "items_count": items_count,
        "subtotal": subtotal,
    }


def host_matches(page_url: str, current_url: str) -> bool:
    page_host = (urlparse(page_url).hostname or "").lower()
    current_host = (urlparse(current_url).hostname or "").lower()

    if not page_host or not current_host:
        return False

    if page_host == current_host:
        return True

    page_host = page_host.removeprefix("www.")
    current_host = current_host.removeprefix("www.")

    return page_host == current_host or page_host.endswith("." + current_host)


async def read_magento_cart(current_url: str, cdp_url: str) -> dict:
    if not current_url or not cdp_url:
        return {"found": False, "in_cart": False, "summary_count": 0, "items_count": 0, "reason": "current_url or cdp_url is empty"}

    async with async_playwright() as p:
        browser = await p.chromium.connect_over_cdp(cdp_url)

        try:
            pages = [page for context in browser.contexts for page in context.pages]
            matched = [page for page in pages if host_matches(page.url, current_url)]

            if not matched:
                return {"found": False, "in_cart": False, "summary_count": 0, "items_count": 0, "reason": "no page for current host"}

            for page in matched:
                try:
                    raw = await page.evaluate(MAGENTO_CART_JS)
                except Exception:
                    continue

                if raw and raw.get("found"):
                    return normalize_cart_payload(raw.get("cart"))

            return {"found": False, "in_cart": False, "summary_count": 0, "items_count": 0, "reason": "mage-cache-storage not found"}

        finally:
            await browser.close()


async def detect_page_state(current_url: str, cdp_url: str, http_status: int | None = None, server: str | None = None) -> dict:
    async with async_playwright() as p:
        browser = await p.chromium.connect_over_cdp(cdp_url)

        try:
            pages = [page for context in browser.contexts for page in context.pages]
            matched = [page for page in pages if host_matches(page.url, current_url)]

            if not matched:
                return {"url": current_url, "platform": "Unknown", "cloudflare": False, "cloudflare_marker": "no page for host"}

            page = matched[0]

            for _ in range(10):
                try:
                    state = await page.evaluate(DETECT_PAGE_JS)
                except Exception as error:
                    state = {"url": current_url, "platform": "Unknown", "cloudflare": False, "error": str(error)}

                if state.get("platform") != "Unknown" or state.get("cloudflare"):
                    break

                await page.wait_for_timeout(500)

            cookie_names = {cookie["name"] for cookie in await page.context.cookies()}
            mage_cookie = any(name == "form_key" or name.startswith("mage-cache-") for name in cookie_names)

            if state.get("platform") == "Unknown" and mage_cookie:
                state["platform"] = "Magento"
                state["magento"] = True

            cloudflare = bool(state.get("cloudflare"))

            if http_status == 403 and "cloudflare" in (server or "").lower():
                cloudflare = True
                state["cloudflare_marker"] = "http-403"

            state["cloudflare"] = cloudflare
            state["cf_bm"] = "__cf_bm" in cookie_names
            state["cf_clearance"] = "cf_clearance" in cookie_names
            state["http_status"] = http_status

            return state

        finally:
            await browser.close()


tools = Tools()


@tools.action("Verify the Magento shopping cart. Reads mage-cache-storage from the current site's localStorage and reports found, in_cart, summary_count, items_count and subtotal.")
async def verify_magento_cart() -> str:
    result = await read_magento_cart(CURRENT_URL, CURRENT_CDP_URL)
    return json.dumps(result, ensure_ascii=False)


def build_agent_task(current_url: str, detection: dict) -> str:
    text = PROMPT_FILE.read_text(encoding="utf-8")
    platform = str(detection.get("platform", "Unknown"))
    cloudflare = str(bool(detection.get("cloudflare", False))).lower()

    return text.replace("{{CURRENT_URL}}", current_url).replace("{{PLATFORM}}", platform).replace("{{CLOUDFLARE}}", cloudflare)


def safe_domain(url: str) -> str:
    host = urlparse(url).hostname or "site"
    return re.sub(r"[^\w.-]+", "_", host)


async def save_checkout_screenshot(args, current_url: str, cdp_url: str, index: int) -> str | None:
    async with async_playwright() as p:
        browser = await p.chromium.connect_over_cdp(cdp_url)

        try:
            pages = [page for context in browser.contexts for page in context.pages]
            matched = [page for page in pages if host_matches(page.url, current_url)]
            checkout_pages = [page for page in matched if any(marker in page.url.lower() for marker in ("checkout", "onepage", "kasse", "cassa")) and "cart" not in page.url.lower()]

            if not checkout_pages:
                return None

            page = checkout_pages[0]
            directory = Path(args.screenshot_dir)
            directory.mkdir(parents=True, exist_ok=True)
            path = directory / f"{index:02d}_{safe_domain(current_url)}.png"

            await page.bring_to_front()
            await page.screenshot(path=str(path), full_page=False)
            return str(path)

        finally:
            await browser.close()


def write_results(path: str, results: list[dict]) -> None:
    output = Path(path)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(results, indent=2, ensure_ascii=False), encoding="utf-8")


async def process_url(args, url: str, index: int) -> dict:
    global CURRENT_URL, CURRENT_CDP_URL

    runtime = None
    browser = None
    result = None
    detection = {}
    cart = {"found": False, "in_cart": False, "summary_count": 0, "items_count": 0, "subtotal": None}
    screenshot = None
    status = "failed"
    failure = None
    current_url = url
    final_url = url

    try:
        runtime = await launch_browser(args)
        current_url, http_status, server = await open_url(runtime, url)
        final_url = current_url
        CURRENT_URL = current_url
        CURRENT_CDP_URL = runtime.cdp_url

        detection = await detect_page_state(current_url, runtime.cdp_url, http_status, server)
        print(json.dumps({"url": current_url, "detection": detection}, indent=2, ensure_ascii=False), flush=True)

        if detection.get("cloudflare"):
            status = "blocked"
        else:
            browser = Browser(cdp_url=runtime.cdp_url, keep_alive=True)
            llm = resolve_llm(args)
            task = build_agent_task(current_url, detection)

            agent = Agent(task=task, llm=llm, browser=browser, tools=tools, judge=False, use_vision=False)
            result = await agent.run(max_steps=args.max_steps, timeout=args.timeout)

            final_detection = await detect_page_state(final_url, runtime.cdp_url, http_status, server)

            if final_detection.get("platform") != "Unknown":
                detection = final_detection

            final_url = detection.get("url") or final_url

            if detection.get("cloudflare"):
                status = "blocked"
            elif detection.get("platform") != "Magento":
                status = "non_magento"
            else:
                cart = await read_magento_cart(final_url, runtime.cdp_url)

                if cart.get("in_cart"):
                    screenshot = await save_checkout_screenshot(args, final_url, runtime.cdp_url, index)
                    status = "success" if screenshot else "checkout_not_reached"
                else:
                    status = "cart_not_verified"

    except Exception as error:
        failure = str(error)
        status = "failed"

    finally:
        if browser is not None:
            try:
                await browser.stop()
            except Exception:
                pass

        if runtime is not None:
            await close_browser(runtime)

    return {
        "url": url,
        "final_url": final_url,
        "platform": detection.get("platform", "Unknown"),
        "cloudflare": bool(detection.get("cloudflare", False)),
        "status": status,
        "agent_status": result.status if result else None,
        "agent_success": result.success if result else None,
        "steps": result.steps if result else None,
        "error": failure or (result.error if result else None),
        "final_result": result.final_result() if result else None,
        "cart": cart,
        "screenshot": screenshot,
    }


async def run_agent_smoke(args, url: str) -> None:
    result = await process_url(args, url, 1)
    print(json.dumps(result, indent=2, ensure_ascii=False))


async def run_all(args, urls: list[str]) -> list[dict]:
    results = []

    for index, url in enumerate(urls, start=1):
        result = await process_url(args, url, index)
        results.append(result)
        write_results(args.output, results)
        print(json.dumps(result, indent=2, ensure_ascii=False), flush=True)

        if args.stop_on_success and result["status"] == "success":
            break

    return results


async def run_cart_check(args, url: str) -> None:
    runtime = await launch_browser(args)

    try:
        page = runtime.context.pages[0] if runtime.context.pages else await runtime.context.new_page()
        current_url, http_status, server = await open_url(runtime, url)

        for _ in range(20):
            result = await read_magento_cart(current_url, runtime.cdp_url)
            if result.get("found"):
                break
            await page.wait_for_timeout(1000)

        detection = await detect_page_state(current_url, runtime.cdp_url, http_status, server)

        if result.get("found") and detection.get("platform") == "Unknown":
            detection["platform"] = "Magento"
            detection["magento"] = True

        print(json.dumps({"detection": detection, "cart": result}, indent=2, ensure_ascii=False))
    finally:
        await close_browser(runtime)


def resolve_llm(args) -> str:
    if not os.environ.get("DEEPSEEK_API_KEY"):
        raise ValueError("DEEPSEEK_API_KEY не задан. Добавь его в .env")

    return f"deepseek:{args.model}"


def pre_parse_env(argv):
    pre = argparse.ArgumentParser(add_help=False)
    pre.add_argument("--env-file", default=".env")
    env_args, _ = pre.parse_known_args(argv)

    env_path = Path(env_args.env_file)

    if env_path.is_file():
        load_dotenv(env_path, override=False)

    return env_args.env_file


def parse_proxy(value: str | None):
    if not value:
        return None

    parsed = urlparse(value if "://" in value else "http://" + value)

    if not parsed.hostname:
        raise ValueError(f"Некорректный proxy: {value}")

    server = f"{parsed.scheme or 'http'}://{parsed.hostname}"

    if parsed.port:
        server += f":{parsed.port}"

    proxy = {"server": server}

    if parsed.username:
        proxy["username"] = unquote(parsed.username)

    if parsed.password:
        proxy["password"] = unquote(parsed.password)

    return proxy


def load_cookies(path: str | None):
    if not path:
        return []

    data = json.loads(Path(path).read_text(encoding="utf-8"))

    if isinstance(data, dict):
        data = data.get("cookies", [])

    if not isinstance(data, list):
        raise ValueError("cookies должны быть JSON-массивом")

    return data


def find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def wait_for_cdp(port: int, timeout: float = 30.0) -> dict:
    url = f"http://127.0.0.1:{port}/json/version"
    deadline = time.monotonic() + timeout
    last_error = None

    while time.monotonic() < deadline:
        try:
            response = requests.get(url, timeout=1)
            if response.ok:
                return response.json()
        except requests.RequestException as error:
            last_error = error

        time.sleep(0.25)

    raise RuntimeError(f"CDP не поднялся на порту {port}: {last_error}")


def normalize_url(line: str) -> str:
    line = line.strip()

    if "://" not in line:
        line = "https://" + line

    return line


def read_urls(path: Path) -> list[str]:
    if not path.is_file():
        raise FileNotFoundError(f"Файл URL не найден: {path}")

    urls = []

    for lineno, raw in enumerate(
        path.read_text(encoding="utf-8").splitlines(),
        start=1,
    ):
        line = raw.strip()

        if not line or line.startswith("#"):
            continue

        url = normalize_url(line)
        parsed = urlparse(url)

        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError(f"{path}:{lineno}: некорректный URL: {line}")

        urls.append(url)

    if not urls:
        raise ValueError(f"В файле {path} нет ни одного URL")

    return urls


def parse_args(argv=None):
    env_file = pre_parse_env(argv)

    parser = argparse.ArgumentParser(description="Magento add-to-cart AI agent")

    parser.add_argument("--urls", default=os.environ.get("MAGENTO_URLS", DEFAULT_URLS))
    parser.add_argument("--llm", choices=["auto", "deepseek", "openai", "anthropic", "google"], default=os.environ.get("MAGENTO_LLM", "auto"))
    parser.add_argument("--model", default=os.environ.get("MAGENTO_MODEL", DEFAULT_MODEL))
    parser.add_argument("--api-key")
    parser.add_argument("--cdp-port", type=int, default=int(os.environ.get("MAGENTO_CDP_PORT", "9222")))
    parser.add_argument("--profile-dir")
    parser.add_argument("--channel", choices=["chrome", "msedge"], default=os.environ.get("MAGENTO_CHANNEL") or None)
    parser.add_argument("--executable-path")
    parser.add_argument("--headless", action="store_true")
    parser.add_argument("--proxy")
    parser.add_argument("--user-agent")
    parser.add_argument("--cookies")
    parser.add_argument("--stealth-js")
    parser.add_argument("--max-steps", type=int, default=int(os.environ.get("MAGENTO_MAX_STEPS", DEFAULT_MAX_STEPS)))
    parser.add_argument("--timeout", type=float, default=float(os.environ.get("MAGENTO_TIMEOUT", DEFAULT_TIMEOUT)))
    parser.add_argument("--stop-on-success", action="store_true")
    parser.add_argument("--screenshot-dir", default=os.environ.get("MAGENTO_SCREENSHOT_DIR", DEFAULT_SCREENSHOT_DIR))
    parser.add_argument("--output", default=os.environ.get("MAGENTO_OUTPUT", DEFAULT_OUTPUT))
    parser.add_argument("--env-file", default=env_file)
    parser.add_argument("--dry-run", action="store_true", help="Показать конфигурацию и URL без запуска браузера")
    parser.add_argument("--probe-only", action="store_true", help="Запустить Chrome и проверить CDP")
    parser.add_argument("--smoke-test", action="store_true", help="Проверить Browser-Use (Deepseek)")
    parser.add_argument("--cart-check", action="store_true", help="Проверить чтение mage-cache-storage без LLM")

    args = parser.parse_args(argv)

    if args.api_key:
        os.environ["DEEPSEEK_API_KEY"] = args.api_key

    if args.max_steps < 1:
        parser.error("--max-steps должен быть >= 1")

    if args.timeout <= 0:
        parser.error("--timeout должен быть > 0")

    if args.cdp_port < 0:
        parser.error("--cdp-port не может быть отрицательным")

    return args


def main(argv=None) -> int:
    args = parse_args(argv)

    if args.probe_only:
        try:
            asyncio.run(probe_browser(args))
        except Exception as error:
            print(f"Ошибка запуска браузера: {error}", file=sys.stderr)
            return 1
        return 0

    try:
        urls = read_urls(Path(args.urls))
    except (OSError, ValueError) as error:
        print(f"Ошибка: {error}", file=sys.stderr)
        return 2

    if args.dry_run:
        print(
            json.dumps(
                {
                    "urls": urls,
                    "llm": args.llm,
                    "model": args.model,
                    "headless": args.headless,
                    "channel": args.channel,
                    "cdp_port": args.cdp_port,
                    "max_steps": args.max_steps,
                    "timeout": args.timeout,
                    "stop_on_success": args.stop_on_success,
                    "screenshot_dir": args.screenshot_dir,
                    "output": args.output,
                    "deepseek_key_present": bool(os.environ.get("DEEPSEEK_API_KEY")),
                },
                indent=2,
                ensure_ascii=False,
            )
        )
        return 0

    if args.cart_check:
        try:
            asyncio.run(run_cart_check(args, urls[0]))
        except Exception as error:
            print(f"Ошибка cart-check: {error}", file=sys.stderr)
            return 1

        return 0

    if args.smoke_test:
        try:
            asyncio.run(run_agent_smoke(args, urls[0]))
        except Exception as error:
            print(f"Ошибка smoke-test: {error}", file=sys.stderr)
            return 1

        return 0

    try:
        asyncio.run(run_all(args, urls))
    except Exception as error:
        print(f"Ошибка запуска: {error}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
