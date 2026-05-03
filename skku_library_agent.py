#!/usr/bin/env python3
"""SKKU library search helper using Playwright.

Usage examples:
  python skku_library_agent.py login
  python skku_library_agent.py search --keyword 수양론 --max-downloads 20
"""

from __future__ import annotations

import argparse
import csv
import random
import re
import time
from pathlib import Path
from typing import Dict, List, Optional
from urllib.parse import quote

from playwright.sync_api import BrowserContext, Page, sync_playwright

BASE_URL = "https://lib.skku.edu/hsc/search/i-discovery"
TAB_INDEX = 3
STORAGE_STATE_PATH = Path("storage_state.json")
RESULT_DIR = Path("results")
PAPERS_CSV = RESULT_DIR / "papers.csv"
FAILED_CSV = RESULT_DIR / "failed.csv"
DOWNLOAD_DIR = Path("downloads")


def build_search_url(keyword: str) -> str:
    query1 = f"AND,{keyword}"
    rq = "limiter:FT=y"
    return (
        f"{BASE_URL}?tabIndex={TAB_INDEX}"
        f"&query1={quote(query1, safe=',')}"
        f"&rq={quote(rq, safe='=:')}"
    )


def ensure_dirs() -> None:
    RESULT_DIR.mkdir(parents=True, exist_ok=True)
    DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)


def save_csv(path: Path, rows: List[Dict[str, str]], fieldnames: List[str]) -> None:
    with path.open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)


def run_login_flow(headless: bool = False) -> None:
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=headless)
        context = browser.new_context()
        page = context.new_page()

        page.goto("https://lib.skku.edu", wait_until="domcontentloaded")
        print("브라우저에서 직접 로그인해주세요.")
        print("로그인 완료 후 검색 가능한 화면이 보이면 엔터를 누르세요.")
        input()

        context.storage_state(path=str(STORAGE_STATE_PATH))
        print(f"세션 저장 완료: {STORAGE_STATE_PATH}")
        browser.close()


def extract_text_or_empty(el) -> str:
    if not el:
        return ""
    txt = el.inner_text().strip()
    return re.sub(r"\s+", " ", txt)


def collect_search_results(page: Page) -> List[Dict[str, str]]:
    page.wait_for_selector(".brief-list, .search-result-item, li[id^='item']", timeout=15000)

    items = page.locator("li[id^='item'], .search-result-item, .brief-list > li")
    results: List[Dict[str, str]] = []

    for i in range(items.count()):
        item = items.nth(i)

        title_el = item.locator("a.title, .title a, h3 a").first
        detail_url = title_el.get_attribute("href") or ""
        if detail_url and detail_url.startswith("/"):
            detail_url = "https://lib.skku.edu" + detail_url

        author_el = item.locator(".author, .meta .author, .itemAuthor").first
        year_el = item.locator(".year, .pub-year, .itemYear").first
        type_el = item.locator(".format, .material, .itemType").first

        title = extract_text_or_empty(title_el)
        author = extract_text_or_empty(author_el)
        year = extract_text_or_empty(year_el)
        material_type = extract_text_or_empty(type_el)

        if not title:
            continue

        results.append(
            {
                "title": title,
                "author": author,
                "year": year,
                "material_type": material_type,
                "detail_url": detail_url,
                "downloaded_file": "",
                "status": "collected",
                "reason": "",
            }
        )

    return results


def find_fulltext_link(detail_page: Page) -> Optional[str]:
    candidates = detail_page.locator("a:has-text('PDF'), a:has-text('원문보기'), a:has-text('Full Text')")
    for i in range(candidates.count()):
        a = candidates.nth(i)
        href = a.get_attribute("href")
        if href:
            return href
    return None


def download_from_detail(context: BrowserContext, row: Dict[str, str]) -> Dict[str, str]:
    page = context.new_page()
    try:
        page.goto(row["detail_url"], wait_until="domcontentloaded", timeout=30000)
        link = find_fulltext_link(page)
        if not link:
            row["status"] = "failed"
            row["reason"] = "No explicit PDF/fulltext link"
            return row

        if link.startswith("/"):
            link = "https://lib.skku.edu" + link

        with page.expect_download(timeout=30000) as download_info:
            page.goto(link, wait_until="domcontentloaded", timeout=30000)

        download = download_info.value
        filename = download.suggested_filename
        save_path = DOWNLOAD_DIR / filename
        download.save_as(str(save_path))

        row["downloaded_file"] = str(save_path)
        row["status"] = "downloaded"
        return row
    except Exception as e:
        row["status"] = "failed"
        row["reason"] = str(e)
        return row
    finally:
        page.close()


def run_search(keyword: str, max_downloads: int = 20, headless: bool = True) -> None:
    if not STORAGE_STATE_PATH.exists():
        raise FileNotFoundError(
            f"{STORAGE_STATE_PATH} not found. 먼저 `python skku_library_agent.py login` 을 실행하세요."
        )

    ensure_dirs()
    search_url = build_search_url(keyword)
    print(f"검색 URL: {search_url}")

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=headless)
        context = browser.new_context(storage_state=str(STORAGE_STATE_PATH), accept_downloads=True)
        page = context.new_page()

        page.goto(search_url, wait_until="domcontentloaded", timeout=45000)
        results = collect_search_results(page)

        downloaded = 0
        for row in results:
            if downloaded >= max_downloads:
                row["status"] = "skipped"
                row["reason"] = f"Reached max_downloads={max_downloads}"
                continue

            updated = download_from_detail(context, row)
            if updated["status"] == "downloaded":
                downloaded += 1
                delay = random.uniform(5, 15)
                print(f"다운로드 성공: {updated['title']} / {delay:.1f}초 대기")
                time.sleep(delay)

        save_csv(
            PAPERS_CSV,
            results,
            ["title", "author", "year", "material_type", "detail_url", "downloaded_file", "status", "reason"],
        )

        failed = [r for r in results if r["status"] == "failed"]
        save_csv(
            FAILED_CSV,
            failed,
            ["title", "author", "year", "material_type", "detail_url", "downloaded_file", "status", "reason"],
        )

        print(f"저장 완료: {PAPERS_CSV}, {FAILED_CSV}")
        browser.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="SKKU 도서관 검색 보조 에이전트")
    sub = parser.add_subparsers(dest="command", required=True)

    p_login = sub.add_parser("login", help="수동 로그인 후 storage_state.json 저장")
    p_login.add_argument("--headless", action="store_true", help="헤드리스 실행")

    p_search = sub.add_parser("search", help="키워드 검색 및 원문 다운로드")
    p_search.add_argument("--keyword", required=True, help="검색 키워드")
    p_search.add_argument("--max-downloads", type=int, default=20, help="최대 다운로드 수 (기본 20)")
    p_search.add_argument("--headed", action="store_true", help="브라우저 UI 표시")

    args = parser.parse_args()

    if args.command == "login":
        run_login_flow(headless=args.headless)
    elif args.command == "search":
        run_search(keyword=args.keyword, max_downloads=args.max_downloads, headless=not args.headed)


if __name__ == "__main__":
    main()
