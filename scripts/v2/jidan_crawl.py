"""jidan.si（赛博鸡蛋）优惠条目爬虫。

数据来源：https://jidan.si/sitemap.xml 下的 /free/ 详情页。
页面为静态渲染，结构化字段齐全（JSON-LD Article + Offer），无需登录。

每页提取：
  - 标题 / 摘要 / 正文摘要（headline / description / about.description）
  - 平台名（about.offeredBy.name）
  - 官方领取链接（about.url）+ citation
  - 截止时间（about.validThrough）
  - 发布 / 更新时间（datePublished / dateModified）
  - 页面标签（免绑卡 / 需绑卡 / 方式 / 地区）

用法：
    python scripts/v2/jidan_crawl.py              # 全量（带本地缓存）
    python scripts/v2/jidan_crawl.py --limit 20   # 只爬前 20 条（调试）
    python scripts/v2/jidan_crawl.py --refresh    # 忽略缓存重抓

robots.txt：允许 /free/，禁止 /api/ /go/ /search——本脚本只访问 sitemap 与 /free/。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
from selectolax.lexbor import LexborHTMLParser

ROOT = Path(__file__).resolve().parent.parent.parent
OUT_FILE = ROOT / "data" / "jidan-offers.json"
CACHE_DIR = ROOT / ".cache" / "jidan"

BASE = "https://jidan.si"
SITEMAP = f"{BASE}/sitemap.xml"
CACHE_TTL_HOURS = 24
UA = (
    "Mozilla/5.0 (compatible; AI-Free-Aggregator/1.0; "
    "+https://github.com/ccbq2010/AI-free)"
)
CN_TZ = timezone(timedelta(hours=8))

_LD_RE = re.compile(
    r'<script[^>]*application/ld\+json[^>]*>(.*?)</script>', re.S | re.I)
_LOC_RE = re.compile(r"<loc>\s*(https://jidan\.si/free/[^<\s]+)\s*</loc>")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _client() -> httpx.Client:
    return httpx.Client(
        headers={"User-Agent": UA, "Accept": "text/html,application/xml,*/*"},
        timeout=25,
        follow_redirects=True,
    )


def fetch_sitemap(client: httpx.Client) -> list[str]:
    r = client.get(SITEMAP)
    r.raise_for_status()
    urls = _LOC_RE.findall(r.text)
    return sorted(set(urls))


def _cached_get(client: httpx.Client, url: str, refresh: bool) -> str | None:
    slug = url.rstrip("/").rsplit("/", 1)[-1]
    path = CACHE_DIR / f"{slug}.html"
    if not refresh and path.exists():
        age = _now().timestamp() - path.stat().st_mtime
        if age < CACHE_TTL_HOURS * 3600:
            return path.read_text(encoding="utf-8", errors="replace")
    try:
        r = client.get(url)
        r.raise_for_status()
    except Exception as e:  # noqa: BLE001
        print(f"  [WARN] {url}: {e}", file=sys.stderr)
        return None
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    path.write_text(r.text, encoding="utf-8")
    return r.text


def _ld_objects(html: str) -> list[dict]:
    out: list[dict] = []
    for raw in _LD_RE.findall(html):
        try:
            data = json.loads(raw.strip())
        except json.JSONDecodeError:
            continue
        out.extend(data if isinstance(data, list) else [data])
    return out


def _chips(html: str) -> list[str]:
    """页面头部摘要区的标签（方式：… / 免绑卡 / 地区：… 等）。"""
    tree = LexborHTMLParser(html)
    out: list[str] = []
    for node in tree.css("span"):
        t = node.text(strip=True)
        if not t or len(t) > 40:
            continue
        if t.startswith(("方式：", "地区：")) or t in (
            "免绑卡", "需绑卡", "需绑卡验证", "无需预充值", "免费",
        ):
            if t not in out:
                out.append(t)
    return out


def parse_page(html: str, url: str) -> dict | None:
    objs = _ld_objects(html)
    article = next((o for o in objs if o.get("@type") == "Article"), None)
    if not article:
        return None
    about = article.get("about") or {}
    offered_by = (about.get("offeredBy") or {}).get("name") or None

    crumbs = next((o for o in objs if o.get("@type") == "BreadcrumbList"), None)
    category = None
    platform_page = None
    if crumbs:
        items = crumbs.get("itemListElement") or []
        for it in items:
            name = it.get("name")
            item_url = it.get("item", "")
            if "/p/" in item_url:
                platform_page = item_url
            if it.get("position") == 2:
                category = name

    chips = _chips(html)
    bind_card = None
    if "免绑卡" in chips:
        bind_card = "none"
    elif "需绑卡" in chips or "需绑卡验证" in chips:
        bind_card = "required"
    kind = next((c.split("：", 1)[1] for c in chips if c.startswith("方式：")), None)
    region = next((c.split("：", 1)[1] for c in chips if c.startswith("地区：")), None)

    slug = url.rstrip("/").rsplit("/", 1)[-1]
    m = re.match(r"(\d+)", slug)
    jid = int(m.group(1)) if m else None

    deadline = about.get("validThrough")
    expired = None
    if deadline:
        try:
            dt = datetime.fromisoformat(deadline)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=CN_TZ)
            expired = dt <= _now()
        except ValueError:
            expired = None

    return {
        "id": jid,
        "slug": slug,
        "url": url,
        "title": article.get("headline") or "",
        "summary": article.get("description") or "",
        "benefit": about.get("description") or "",
        "platform": offered_by,
        "category": category,
        "platform_page": platform_page,
        "offer_url": about.get("url") or None,
        "citations": article.get("citation") or [],
        "deadline": deadline,
        "expired": expired,
        "bind_card": bind_card,
        "kind": kind,
        "region": region,
        "chips": chips,
        "published_at": article.get("datePublished"),
        "updated_at": article.get("dateModified"),
    }


def crawl(limit: int | None, refresh: bool, workers: int) -> list[dict]:
    with _client() as client:
        urls = fetch_sitemap(client)
        print(f"sitemap: {len(urls)} 个 /free/ 页面")
        if limit:
            urls = urls[-limit:]  # 编号最大的在前（最新）
        urls = sorted(urls, key=lambda u: int(re.match(r".*/(\d+)", u).group(1)),
                      reverse=True)
        CACHE_DIR.mkdir(parents=True, exist_ok=True)

        items: list[dict] = []
        errors = 0

        def work(u: str) -> dict | None:
            html = _cached_get(client, u, refresh)
            if html is None:
                return None
            return parse_page(html, u)

        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = [pool.submit(work, u) for u in urls]
            for i, fut in enumerate(as_completed(futs), 1):
                res = fut.result()
                if res is None:
                    errors += 1
                else:
                    items.append(res)
                if i % 50 == 0:
                    print(f"  ... {i}/{len(urls)} (ok {len(items)}, err {errors})")

    items.sort(key=lambda x: x["id"] or 0, reverse=True)
    print(f"抓取完成: ok={len(items)} err={errors}")
    return items


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0, help="只抓最新 N 条（调试）")
    ap.add_argument("--refresh", action="store_true", help="忽略缓存")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--out", default=str(OUT_FILE))
    args = ap.parse_args()

    t0 = time.time()
    items = crawl(args.limit or None, args.refresh, args.workers)
    if not items:
        print("没有解析出任何条目", file=sys.stderr)
        return 2

    active = [x for x in items if x["expired"] is False]
    expired = [x for x in items if x["expired"] is True]
    unknown = [x for x in items if x["expired"] is None]

    payload = {
        "source": "jidan.si",
        "source_url": BASE,
        "fetched_at": _now().strftime("%Y-%m-%dT%H:%M:%SZ"),
        "count": len(items),
        "active_count": len(active),
        "expired_count": len(expired),
        "unknown_count": len(unknown),
        "items": items,
    }
    out = Path(args.out)
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"写入 {out} ({len(items)} 条, active {len(active)}, "
          f"expired {len(expired)}, unknown {len(unknown)})  用时 {time.time()-t0:.1f}s")

    from collections import Counter
    top = Counter(x["platform"] for x in items).most_common(8)
    print("平台 TOP8:", top)
    print("分类:", Counter(x["category"] for x in items).most_common(8))
    print("绑卡:", Counter(x["bind_card"] for x in items).most_common())
    print("方式:", Counter(x["kind"] for x in items).most_common(6))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001
        print(f"[ERROR] {type(exc).__name__}: {exc}", file=sys.stderr)
        sys.exit(2)
