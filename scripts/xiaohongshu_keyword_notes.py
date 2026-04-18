#!/usr/bin/env python3
"""Crawl XiaoHongShu (RED) notes by keyword from the web search page.

Compliance-first design:
- Requires user manual login in a visible browser.
- Does not bypass CAPTCHA/risk controls.
- Extracts only list-page metadata that is visible in browser.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import re
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Iterable

from playwright.async_api import TimeoutError as PlaywrightTimeoutError
from playwright.async_api import async_playwright


BASE_URL = "https://www.xiaohongshu.com"


@dataclass
class NoteItem:
    keyword: str
    title: str
    url: str
    note_id: str
    author: str
    like_text: str


def normalize_url(href: str) -> str:
    if href.startswith("http"):
        return href
    return f"{BASE_URL}{href}"


def extract_note_id(url: str) -> str:
    m = re.search(r"/explore/([a-zA-Z0-9]+)", url)
    return m.group(1) if m else ""


async def wait_for_login(page, timeout_sec: int) -> None:
    print("[1/4] 已打开小红书，请在浏览器中手动完成登录。")
    print("      登录完成后，回到终端按 Enter 继续…")
    loop = asyncio.get_running_loop()
    await loop.run_in_executor(None, input)

    # Best-effort sanity check: home page loaded with cards.
    try:
        await page.wait_for_selector('section.note-item, div.note-item', timeout=timeout_sec * 1000)
    except PlaywrightTimeoutError:
        # Not fatal. Search page might still work.
        pass


async def goto_search(page, keyword: str, timeout_sec: int) -> None:
    print(f"[2/4] 进入关键词搜索页：{keyword}")
    await page.goto(f"{BASE_URL}/search_result?keyword={keyword}", wait_until="domcontentloaded")
    await page.wait_for_timeout(2500)

    # Prefer notes tab when available.
    note_tab = page.get_by_role("tab", name=re.compile("笔记|note", re.I))
    if await note_tab.count() > 0:
        await note_tab.first.click()
        await page.wait_for_timeout(1500)

    # Wait for card list.
    await page.wait_for_selector('section.note-item, div.note-item, [class*="note-item"]', timeout=timeout_sec * 1000)


async def auto_scroll(page, rounds: int, pause_ms: int) -> None:
    print(f"[3/4] 开始滚动加载，轮数={rounds}")
    for i in range(rounds):
        await page.mouse.wheel(0, 2800)
        await page.wait_for_timeout(pause_ms)
        if (i + 1) % 5 == 0:
            print(f"      已滚动 {i + 1}/{rounds}")


async def collect_notes(page, keyword: str, limit: int) -> list[NoteItem]:
    # Multiple selector strategies for UI changes.
    card_locator = page.locator('section.note-item, div.note-item, [class*="note-item"]')
    count = await card_locator.count()
    items: list[NoteItem] = []
    seen: set[str] = set()

    for idx in range(count):
        card = card_locator.nth(idx)
        link = card.locator('a[href*="/explore/"]')
        if await link.count() == 0:
            continue

        href = await link.first.get_attribute("href")
        if not href:
            continue
        url = normalize_url(href)
        if url in seen:
            continue

        title = ""
        author = ""
        like_text = ""

        title_locators: Iterable[str] = (
            '[class*="title"]',
            'a[href*="/explore/"] span',
            'img[alt]',
        )
        for selector in title_locators:
            loc = card.locator(selector)
            if await loc.count() > 0:
                text = (await loc.first.inner_text()).strip() if selector != 'img[alt]' else (await loc.first.get_attribute('alt') or '').strip()
                if text:
                    title = text
                    break

        author_locators: Iterable[str] = (
            '[class*="author"]',
            'a[href*="/user/profile"]',
        )
        for selector in author_locators:
            loc = card.locator(selector)
            if await loc.count() > 0:
                text = (await loc.first.inner_text()).strip()
                if text:
                    author = text
                    break

        like_locators: Iterable[str] = (
            '[class*="like"]',
            '[class*="interact"]',
        )
        for selector in like_locators:
            loc = card.locator(selector)
            if await loc.count() > 0:
                text = (await loc.first.inner_text()).strip()
                if text:
                    like_text = text
                    break

        seen.add(url)
        items.append(
            NoteItem(
                keyword=keyword,
                title=title,
                url=url,
                note_id=extract_note_id(url),
                author=author,
                like_text=like_text,
            )
        )

        if len(items) >= limit:
            break

    return items


def write_csv(rows: list[NoteItem], output: Path) -> None:
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(
            f,
            fieldnames=["keyword", "title", "url", "note_id", "author", "like_text"],
        )
        writer.writeheader()
        for r in rows:
            writer.writerow(asdict(r))


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="按关键词采集小红书可见笔记元数据")
    parser.add_argument("keyword", help="搜索关键词")
    parser.add_argument("--limit", type=int, default=80, help="最多采集多少条（默认 80）")
    parser.add_argument("--scroll-rounds", type=int, default=20, help="滚动加载轮数（默认 20）")
    parser.add_argument("--scroll-pause-ms", type=int, default=1200, help="每轮滚动后等待毫秒（默认 1200）")
    parser.add_argument("--timeout", type=int, default=25, help="关键等待超时秒数（默认 25）")
    parser.add_argument("--output", default="output/xiaohongshu_notes.csv", help="CSV 输出路径")
    return parser.parse_args()


async def run(args: argparse.Namespace) -> int:
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=False)
        context = await browser.new_context()
        page = await context.new_page()

        print("[0/4] 打开首页")
        await page.goto(BASE_URL, wait_until="domcontentloaded")
        await wait_for_login(page, timeout_sec=args.timeout)
        await goto_search(page, args.keyword, timeout_sec=args.timeout)
        await auto_scroll(page, rounds=args.scroll_rounds, pause_ms=args.scroll_pause_ms)

        print("[4/4] 抽取笔记卡片…")
        rows = await collect_notes(page, keyword=args.keyword, limit=args.limit)
        out = Path(args.output)
        write_csv(rows, out)

        print(f"完成：共采集 {len(rows)} 条，输出 {out}")
        await context.close()
        await browser.close()

    return 0


def main() -> int:
    args = parse_args()
    return asyncio.run(run(args))


if __name__ == "__main__":
    raise SystemExit(main())
