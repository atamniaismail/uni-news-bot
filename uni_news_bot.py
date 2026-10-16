import argparse
import asyncio
import hashlib
import html
import json
import logging
import os
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable
from urllib.parse import urljoin

import httpx
from bs4 import BeautifulSoup
from dotenv import load_dotenv
from playwright.async_api import (
    BrowserContext,
    Page,
    TimeoutError as PlaywrightTimeoutError,
    async_playwright,
)


BASE_DIR = Path(__file__).resolve().parent
DEFAULT_NEWS_URL = "https://univ-soukahras.dz/ar/secure/news"
NEWS_LINK_SELECTOR = "a[href*='/secure/news-view/']"
IGNORED_TEXT_PARTS = (
    "تسجيل الخروج",
    "تسجيل الدخول",
    "logout",
    "login",
    "password",
    "كلمة المرور",
)
IGNORED_URL_PARTS = (
    "/logout",
    "/login",
    "/password",
    "secure/logout",
)


@dataclass(frozen=True)
class Settings:
    telegram_bot_token: str
    telegram_chat_id: str
    telegram_extra_chat_ids: tuple[str, ...]
    univ_news_url: str
    news_item_selector: str
    check_interval_seconds: int
    browser_state_file: Path
    seen_file: Path
    error_state_file: Path
    error_notify_cooldown_seconds: int


@dataclass(frozen=True)
class NewsItem:
    item_id: str
    title: str
    url: str


def load_settings(require_telegram: bool = True) -> Settings:
    load_dotenv(BASE_DIR / ".env")

    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    extra_chat_ids = tuple(
        value.strip()
        for value in os.getenv("TELEGRAM_EXTRA_CHAT_IDS", "").split(",")
        if value.strip()
    )

    if require_telegram:
        if not token:
            raise RuntimeError("Missing TELEGRAM_BOT_TOKEN in uni_news_bot/.env")
        if not chat_id:
            raise RuntimeError("Missing TELEGRAM_CHAT_ID in uni_news_bot/.env")

    state_file = Path(os.getenv("BROWSER_STATE_FILE", "storage_state.json"))
    seen_file = Path(os.getenv("SEEN_FILE", "seen_news.json"))
    error_state_file = Path(os.getenv("ERROR_STATE_FILE", "error_state.json"))

    if not state_file.is_absolute():
        state_file = BASE_DIR / state_file
    if not seen_file.is_absolute():
        seen_file = BASE_DIR / seen_file
    if not error_state_file.is_absolute():
        error_state_file = BASE_DIR / error_state_file

    return Settings(
        telegram_bot_token=token,
        telegram_chat_id=chat_id,
        telegram_extra_chat_ids=extra_chat_ids,
        univ_news_url=os.getenv("UNIV_NEWS_URL", DEFAULT_NEWS_URL).strip() or DEFAULT_NEWS_URL,
        news_item_selector=os.getenv("NEWS_ITEM_SELECTOR", "").strip(),
        check_interval_seconds=int(os.getenv("CHECK_INTERVAL_SECONDS", "300")),
        browser_state_file=state_file,
        seen_file=seen_file,
        error_state_file=error_state_file,
        error_notify_cooldown_seconds=int(os.getenv("ERROR_NOTIFY_COOLDOWN_SECONDS", "1800")),
    )


async def send_telegram_message(settings: Settings, text: str) -> None:
    api_url = f"https://api.telegram.org/bot{settings.telegram_bot_token}/sendMessage"

    async with httpx.AsyncClient(timeout=30) as client:
        for chat_id in (settings.telegram_chat_id, *settings.telegram_extra_chat_ids):
            payload = {
                "chat_id": chat_id,
                "text": text,
                "parse_mode": "HTML",
                "disable_web_page_preview": False,
            }
            response = await client.post(api_url, json=payload)
            if response.is_error:
                try:
                    error_data = response.json()
                    description = error_data.get("description", response.text)
                except ValueError:
                    description = response.text

                error = RuntimeError(
                    f"Telegram send failed for chat {chat_id}: "
                    f"HTTP {response.status_code}: {description}"
                )
                if chat_id == settings.telegram_chat_id:
                    raise error

                logging.warning("Skipping extra Telegram chat %s: %s", chat_id, error)

def load_seen(path: Path) -> set[str]:
    if not path.exists():
        return set()

    with path.open("r", encoding="utf-8") as file:
        data = json.load(file)

    if isinstance(data, list):
        return {str(item) for item in data}
    return set()


def save_seen(path: Path, seen: Iterable[str]) -> None:
    path.write_text(
        json.dumps(sorted(seen), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def load_json_object(path: Path) -> dict:
    if not path.exists():
        return {}

    try:
        with path.open("r", encoding="utf-8") as file:
            data = json.load(file)
    except (OSError, json.JSONDecodeError):
        return {}

    return data if isinstance(data, dict) else {}


def save_json_object(path: Path, data: dict) -> None:
    path.write_text(
        json.dumps(data, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def fingerprint(title: str, url: str) -> str:
    value = f"{title.strip()}|{url.strip()}"
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def clean_text(value: str) -> str:
    return " ".join(value.split())


def console_print(value: str) -> None:
    sys.stdout.buffer.write(value.encode("utf-8", errors="replace") + b"\n")


def is_ignored_item(title: str, url: str) -> bool:
    lowered_title = title.casefold()
    lowered_url = url.casefold()

    return any(part.casefold() in lowered_title for part in IGNORED_TEXT_PARTS) or any(
        part.casefold() in lowered_url for part in IGNORED_URL_PARTS
    )


def news_view_link_count(element) -> int:
    hrefs = {
        link.get("href")
        for link in element.select("a[href*='/secure/news-view/']")
        if link.get("href")
    }
    return len(hrefs)


def best_news_text_from_link(link) -> str:
    text = clean_text(link.get_text(" ", strip=True))
    best_text = text

    parent = link.parent
    depth = 0
    while parent is not None and getattr(parent, "name", None) != "[document]" and depth < 8:
        if hasattr(parent, "select"):
            link_count = news_view_link_count(parent)
            if link_count > 1:
                break

            parent_text = clean_text(parent.get_text(" ", strip=True))
            if len(parent_text) > len(best_text):
                best_text = parent_text

        parent = parent.parent
        depth += 1

    return best_text


def extract_news_items(page_html: str, base_url: str, selector: str = "") -> list[NewsItem]:
    soup = BeautifulSoup(page_html, "html.parser")

    for removable in soup.select("script, style, nav, footer, header, form, aside"):
        removable.decompose()

    raw_items = []

    if selector:
        raw_items = soup.select(selector)
    else:
        raw_items = soup.select("a[href*='/secure/news-view/']")
        raw_items.extend(soup.select("a[href*='/ar/secure/news-view/']"))
        raw_items.extend(soup.select("a[href*='/fr/secure/news-view/']"))
        raw_items.extend(soup.select("a[href*='/en/secure/news-view/']"))
        if not raw_items:
            raw_items = soup.select("article, .news-item, .post, .card, .media, tr, li")
        if not raw_items:
            raw_items = soup.select("a[href]")

    items: list[NewsItem] = []
    seen_keys: set[str] = set()
    seen_urls: set[str] = set()

    for element in raw_items:
        link = element if element.name == "a" else element.select_one("a[href]")
        url = urljoin(base_url, link.get("href")) if link and link.get("href") else base_url

        if "/secure/news-view/" in url and url in seen_urls:
            continue

        if link and "/secure/news-view/" in url:
            text = best_news_text_from_link(link)
        else:
            text = clean_text(element.get_text(" ", strip=True))

        if len(text) < 8 and link:
            container = link.find_parent(["article", "li", "tr", "div"])
            if container:
                text = clean_text(container.get_text(" ", strip=True))

        if len(text) < 8:
            continue

        title = text[:220]
        if is_ignored_item(title, url):
            continue

        key = fingerprint(title, url)
        if key in seen_keys:
            continue

        seen_keys.add(key)
        seen_urls.add(url)
        items.append(NewsItem(item_id=key, title=title, url=url))

    return items


async def new_context(
    settings: Settings, headless: bool, browser_channel: str | None = None
) -> BrowserContext:
    playwright = await async_playwright().start()
    launch_kwargs = {"headless": headless}
    if browser_channel is None and os.name == "nt":
        browsers_dir = Path(os.environ.get("LOCALAPPDATA", "")) / "ms-playwright"
        chromium_paths = sorted(
            browsers_dir.glob("chromium-*/chrome-win64/chrome.exe"), reverse=True
        )
        if chromium_paths:
            launch_kwargs["executable_path"] = str(chromium_paths[0])
        else:
            browser_channel = "chrome"
    if browser_channel:
        launch_kwargs["channel"] = browser_channel
    if browser_channel:
        launch_kwargs["args"] = ["--disable-blink-features=AutomationControlled"]
        launch_kwargs["ignore_default_args"] = ["--enable-automation"]
    browser = await playwright.chromium.launch(**launch_kwargs)

    kwargs = {
        "locale": "ar-DZ",
        "timezone_id": "Africa/Algiers",
    }
    if settings.browser_state_file.exists():
        kwargs["storage_state"] = str(settings.browser_state_file)

    context = await browser.new_context(**kwargs)
    context.set_default_timeout(45_000)

    context._univ_playwright = playwright  # type: ignore[attr-defined]
    return context


async def close_context(context: BrowserContext) -> None:
    browser = context.browser
    playwright = getattr(context, "_univ_playwright", None)
    await context.close()
    await browser.close()
    if playwright:
        await playwright.stop()


async def open_news_page(context: BrowserContext, settings: Settings) -> Page:
    page = await context.new_page()
    await page.goto(settings.univ_news_url, wait_until="domcontentloaded")
    try:
        await page.wait_for_selector(NEWS_LINK_SELECTOR, timeout=15_000)
    except PlaywrightTimeoutError:
        logging.warning("News links were not visible after initial page load.")
    return page


async def init_login(settings: Settings) -> None:
    chrome_candidates = [
        Path(os.environ.get("PROGRAMFILES", "")) / "Google/Chrome/Application/chrome.exe",
        Path(os.environ.get("PROGRAMFILES(X86)", "")) / "Google/Chrome/Application/chrome.exe",
        Path(os.environ.get("LOCALAPPDATA", "")) / "Google/Chrome/Application/chrome.exe",
        Path(os.environ.get("PROGRAMFILES", "")) / "BraveSoftware/Brave-Browser/Application/brave.exe",
        Path(os.environ.get("LOCALAPPDATA", "")) / "BraveSoftware/Brave-Browser/Application/brave.exe",
        Path(os.environ.get("PROGRAMFILES(X86)", "")) / "Microsoft/Edge/Application/msedge.exe",
        Path(os.environ.get("PROGRAMFILES", "")) / "Microsoft/Edge/Application/msedge.exe",
    ]
    chrome_path = next((path for path in chrome_candidates if path.exists()), None)
    if chrome_path is None:
        raise RuntimeError("Neither Google Chrome, Brave, nor Edge was found on this computer")

    profile_dir = BASE_DIR / "chrome_login_profile"
    process = subprocess.Popen(
        [
            str(chrome_path),
            "--remote-debugging-port=9222",
            f"--user-data-dir={profile_dir}",
            "--no-first-run",
            settings.univ_news_url,
        ]
    )
    playwright = await async_playwright().start()
    browser = None
    try:
        for _ in range(30):
            try:
                browser = await playwright.chromium.connect_over_cdp("http://127.0.0.1:9222")
                break
            except Exception:
                await asyncio.sleep(1)
        if browser is None:
            raise RuntimeError("Could not connect to the Chrome login window")

        context = browser.contexts[0]
        session_saved = False
        stop_snapshots = asyncio.Event()

        async def save_session_snapshot() -> None:
            nonlocal session_saved
            try:
                await context.storage_state(path=str(settings.browser_state_file))
                session_saved = True
            except Exception:
                # The browser can close immediately after login; retain the last snapshot.
                pass

        async def save_session_until_stopped() -> None:
            while not stop_snapshots.is_set():
                await save_session_snapshot()
                try:
                    await asyncio.wait_for(stop_snapshots.wait(), timeout=1)
                except asyncio.TimeoutError:
                    pass

        snapshot_task = asyncio.create_task(save_session_until_stopped())
        print("Log in manually in the opened Chrome window.")
        print("After the news page loads successfully, return here and press Enter.")
        await asyncio.to_thread(input)
        await save_session_snapshot()
        stop_snapshots.set()
        await snapshot_task
        if not session_saved:
            raise RuntimeError(
                "Chrome closed before any login session could be saved. "
                "Wait until the news page appears before closing Chrome."
            )
        print(f"Saved login session to: {settings.browser_state_file}")
    finally:
        if browser:
            await browser.close()
        await playwright.stop()
        if process.poll() is None:
            process.terminate()

async def fetch_items(settings: Settings, headless: bool = True) -> list[NewsItem]:
    if not settings.browser_state_file.exists():
        raise RuntimeError("No browser session found. Run: python uni_news_bot.py init-login")

    # Cloudflare blocks the local hidden browser, while a visible browser is accepted.
    if os.name == "nt":
        headless = False
    context = await new_context(settings, headless=headless)
    try:
        page = await open_news_page(context, settings)
        content = await page.content()
        title = await page.title()
        current_url = page.url

        if "/login" in current_url.lower() or await page.locator("input[type='password']").count() > 0:
            raise RuntimeError(
                f"Session expired or login is required (URL: {current_url}). "
                "Run: python uni_news_bot.py init-login"
            )

        if "Just a moment..." in title or "Cloudflare" in title:
            raise RuntimeError(f"Cloudflare challenge encountered on page: '{title}' ({current_url})")

        items = extract_news_items(content, settings.univ_news_url, settings.news_item_selector)
        if not items:
            raise RuntimeError(
                f"No news items could be extracted from {current_url} (Page title: '{title}'). "
                "The page structure may have changed or the session may have been rejected."
            )

        logging.info("Extracted %d announcements from %s (Page title: '%s')", len(items), current_url, title)
        return items
    finally:
        await close_context(context)



def format_message(item: NewsItem) -> str:
    title = html.escape(item.title)
    url = html.escape(item.url, quote=True)
    return f"إعلان جامعي جديد\n\n<b>{title}</b>\n\n{url}"


def format_error_message(error: Exception) -> str:
    message = html.escape(str(error)[:1500])
    return f"تنبيه من بوت الإعلانات\n\nفشل فحص صفحة إعلانات الجامعة:\n\n<code>{message}</code>"


def format_recovery_message() -> str:
    return "تنبيه من بوت الإعلانات\n\nعاد فحص صفحة إعلانات الجامعة للعمل بنجاح."


async def check_once(settings: Settings, notify_existing: bool, send_latest: bool = False) -> int:
    items = await fetch_items(settings)
    if not items:
        raise RuntimeError("No news items were detected on the university page.")

    if send_latest:
        latest = items[0]
        await send_telegram_message(settings, format_message(latest))
        logging.info("Sent latest Telegram notification: %s", latest.title)
        return 1

    seen = load_seen(settings.seen_file)
    new_items = [item for item in items if item.item_id not in seen]

    if not seen and not notify_existing:
        save_seen(settings.seen_file, {item.item_id for item in items})
        logging.info("Initial run: saved %s existing items without sending.", len(items))
        return 0

    logging.info(
        "Total announcements on page: %d | Previously seen: %d | New items: %d",
        len(items),
        len(seen),
        len(new_items),
    )

    for item in reversed(new_items):
        await send_telegram_message(settings, format_message(item))
        logging.info("Sent Telegram notification: %s", item.title)
        seen.add(item.item_id)
        save_seen(settings.seen_file, seen)

    seen.update(item.item_id for item in items)
    save_seen(settings.seen_file, seen)
    return len(new_items)


async def notify_check_failure(settings: Settings, error: Exception) -> None:
    now = int(time.time())
    state = load_json_object(settings.error_state_file)
    last_error = str(state.get("last_error", ""))
    last_sent_at = int(state.get("last_sent_at", 0) or 0)
    current_error = str(error)

    should_send = (
        current_error != last_error
        or now - last_sent_at >= settings.error_notify_cooldown_seconds
    )

    state.update(
        {
            "healthy": False,
            "last_error": current_error,
            "last_failed_at": now,
        }
    )

    if should_send:
        try:
            await send_telegram_message(settings, format_error_message(error))
            state["last_sent_at"] = now
        except Exception:
            logging.exception("Failed to send Telegram error notification")

    save_json_object(settings.error_state_file, state)


async def notify_recovery_if_needed(settings: Settings) -> None:
    state = load_json_object(settings.error_state_file)
    if state.get("healthy") is False:
        try:
            await send_telegram_message(settings, format_recovery_message())
        except Exception:
            logging.exception("Failed to send Telegram recovery notification")

    save_json_object(
        settings.error_state_file,
        {
            "healthy": True,
            "last_error": "",
            "last_sent_at": int(state.get("last_sent_at", 0) or 0),
        },
    )


async def preview_items(settings: Settings, limit: int) -> None:
    items = await fetch_items(settings)
    if not items:
        print("No news items were detected.")
        return

    for index, item in enumerate(items[:limit], start=1):
        console_print(f"{index}. {item.title}")
        console_print(f"   {item.url}")


async def inspect_first_news(settings: Settings) -> None:
    context = await new_context(settings, headless=True)
    try:
        page = await open_news_page(context, settings)
        link = page.locator("a[href*='/secure/news-view/']").first
        count = await page.locator("a[href*='/secure/news-view/']").count()
        console_print(f"news links: {count}")

        if count == 0:
            return

        for selector in [
            "xpath=.",
            "xpath=..",
            "xpath=../..",
            "xpath=../../..",
            "xpath=../../../..",
            "xpath=../../../../..",
        ]:
            element = link.locator(selector)
            text = clean_text(await element.inner_text(timeout=5_000))
            html_snippet = clean_text(await element.evaluate("el => el.outerHTML", timeout=5_000))
            console_print("---")
            console_print(text[:500])
            console_print(html_snippet[:700])
    finally:
        await close_context(context)


async def run_forever(settings: Settings) -> None:
    while True:
        try:
            count = await check_once(settings, notify_existing=False)
            logging.info("Check finished. New items: %s", count)
            await notify_recovery_if_needed(settings)
        except Exception as error:
            logging.exception("Check failed")
            await notify_check_failure(settings, error)

        await asyncio.sleep(settings.check_interval_seconds)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="University news Telegram notifier")
    subparsers = parser.add_subparsers(dest="command", required=True)

    subparsers.add_parser("init-login", help="Open a browser and save the logged-in session")

    check_parser = subparsers.add_parser("check", help="Run one check")
    check_parser.add_argument(
        "--notify-existing",
        action="store_true",
        help="Send Telegram messages for currently visible items even on first run",
    )
    check_parser.add_argument(
        "--send-latest",
        action="store_true",
        help="Send only the latest visible news item, even if it was already seen",
    )

    preview_parser = subparsers.add_parser("preview", help="Print detected news items without sending")
    preview_parser.add_argument("--limit", type=int, default=10, help="How many items to print")

    subparsers.add_parser("inspect", help="Print HTML around the first detected news link")

    subparsers.add_parser("run", help="Run forever and check periodically")
    return parser.parse_args()


async def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)

    args = parse_args()
    settings = load_settings(require_telegram=(args.command != "init-login"))

    if args.command == "init-login":
        await init_login(settings)
    elif args.command == "check":
        try:
            count = await check_once(
                settings,
                notify_existing=args.notify_existing,
                send_latest=args.send_latest,
            )
            print(f"New items: {count}")
            await notify_recovery_if_needed(settings)
        except Exception as error:
            logging.exception("Check failed: %s", error)
            await notify_check_failure(settings, error)
            raise
    elif args.command == "preview":
        await preview_items(settings, limit=args.limit)
    elif args.command == "inspect":
        await inspect_first_news(settings)
    elif args.command == "run":
        await run_forever(settings)


if __name__ == "__main__":
    asyncio.run(main())











