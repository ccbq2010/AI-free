#!/usr/bin/env python3
"""把 jidan.si 优惠动态里的新平台补成 platforms-v2.json 平台卡片。

数据源：data/jidan-offers.json（由 scripts/v2/jidan_crawl.py 每日抓取）
输出：追加到 data/platforms-v2.json（幂等：已存在平台不会重复添加）

规则：
  - 只看「免费」类目（免费试用额度 / 免费模型试用 / 新用户免费活动），
    排除付费折扣；排除已过期/截止日已过的条目
  - 平台去重复用 scripts/v2/dedup.py：id / 规范名 / 域名 三重判断
  - 显式排除非 AI 的品类（eSIM、网盘等）
  - 每个平台选一条代表作：数值型权益 > 新用户向 > 非「重置/抽奖/限时」
  - 生成的条目带 source="jidan" 标记；check_expiry_v2 对它跳过 URL 探测，
    只保留 deadline 判定（见该脚本说明）
  - 反向同步：check_expiry_v2 会把到期的 jidan 卡片自动置 status="expired"；
    本脚本每次运行也检查这些已下架卡片——只要 jidan 又有该平台的在架免费
    优惠，就把卡片复活（status 改回 active、字段换成新 offer）并追加说明
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from collections import defaultdict
from datetime import date
from pathlib import Path
from urllib.parse import urlparse

SCRIPT_DIR = Path(__file__).resolve().parent
ROOT = SCRIPT_DIR.parent.parent
JIDAN_FILE = ROOT / "data" / "jidan-offers.json"
PLATFORMS_FILE = ROOT / "data" / "platforms-v2.json"

sys.path.insert(0, str(SCRIPT_DIR))
from dedup import name_key, is_same_platform, slugify  # noqa: E402

FREE_CATEGORIES = {"免费试用额度", "免费模型试用", "新用户免费活动"}

# 非 AI 品类（eSIM / 网盘 等），不进这个站
EXCLUDE_PLATFORMS = {
    "Almond eSIM",
    "PrivJet",
    "Jetpac",
    "Travelgoogoo",
    "115生活",
    # 与既有 / 同批平台重复（同一家公司同一产品）：
    # 「月之暗面」= Kimi（platform.kimi.com / platform.moonshot.cn），「ChatGLM」= 智谱 GLM
    "月之暗面",
    "ChatGLM",
}

TRANSIENT_RE = re.compile(
    r"(重置|抽奖|今天|今日|明天|节日|假期|圣诞|黑五|双11|双12|年末|限时|截止|之前|至 ?\d|周内|本周|今晚|秒杀|限量|领取后|到期|最后)"
)
VALUE_RE = re.compile(r"(\$|美元|￥|¥|\d+\s*元|Tokens?|Credits?|积分|额度|免费|会员|席位|GB|小时|天|个月|年)", re.I)
NEWUSER_RE = re.compile(r"(新用户|新人|注册|首月|首单|首购|学生|免费版|免费计划|登录)")


def _today() -> str:
    return date.today().isoformat()


def _pick_offer(offers: list[dict]) -> dict:
    """从同一平台的多条优惠里选一条最适合当卡片门面的。"""
    today = date.today()

    def score(o: dict) -> float:
        txt = (o.get("benefit") or "") + " " + (o.get("title") or "")
        s = 0.0
        if VALUE_RE.search(txt):
            s += 2
        if NEWUSER_RE.search(txt):
            s += 1
        if TRANSIENT_RE.search(txt):
            s -= 2
        # 快过期的活动不适合当平台门面（7 天内还会让卡片带「剩 N 天」）
        dl = _offer_date(o)
        if dl:
            days_left = (date.fromisoformat(dl) - today).days
            if days_left <= 14:
                s -= 3
            elif days_left <= 45:
                s -= 1
        # 仅限学生的权益代表性弱一些
        if "学生" in txt:
            s -= 1
        s += min(len(o.get("benefit") or "") / 40, 1.0)
        return s

    return max(offers, key=lambda o: (score(o), o.get("published_at") or ""))


def _offer_date(o: dict) -> str | None:
    """deadline 取 ISO 日期前缀（YYYY-MM-DD）。"""
    dl = o.get("deadline")
    if not dl:
        return None
    m = re.match(r"^\s*(\d{4}-\d{2}-\d{2})", str(dl))
    return m.group(1) if m else None


def _build_index(existing: list[dict]) -> tuple[set[str], set[str], list[str]]:
    ids = {p.get("id") for p in existing if p.get("id")}
    domains = {
        urlparse(p.get("url") or "").netloc.lower()
        for p in existing if p.get("url")
    }
    keys = [name_key(p.get("name") or "") for p in existing if p.get("name")]
    return ids, domains, keys


def _covered(name: str, offer_url: str, ids: set[str], domains: set[str], keys: list[str]) -> bool:
    nk = name_key(name)
    if offer_url and urlparse(offer_url).netloc.lower() in domains:
        return True
    return any(is_same_platform(nk, ok) for ok in keys)


def _live_platforms() -> dict[str, list[dict]]:
    """在架免费优惠按平台分组（新增与复活共用同一份视图）。"""
    if not JIDAN_FILE.exists():
        raise SystemExit(f"缺少 {JIDAN_FILE}，先跑 scripts/v2/jidan_crawl.py")
    offers = json.loads(JIDAN_FILE.read_text(encoding="utf-8")).get("items") or []
    lb = [o for o in offers if o.get("category") in FREE_CATEGORIES and not o.get("expired")]
    by_plat: dict[str, list[dict]] = defaultdict(list)
    today = _today()
    for o in lb:
        plat = (o.get("platform") or "").strip()
        if not plat or not (o.get("title") or "").strip() or not (o.get("offer_url") or "").strip():
            continue
        dl = _offer_date(o)
        if dl and dl < today:
            continue
        by_plat[plat].append(o)
    return by_plat


def _card_payload(offers_p: list[dict]) -> dict:
    """同平台多条在架优惠 → 卡片字段（新增与复活共用，保证口径一致）。"""
    # 平台域名的规范化：用所有 offer_url 里最常见的域名来判断是否已覆盖
    dom_counts: dict[str, int] = defaultdict(int)
    for o in offers_p:
        dom_counts[urlparse(o["offer_url"]).netloc.lower()] += 1
    top_dom = max(dom_counts, key=lambda d: dom_counts[d])
    top_url = next(
        (o["offer_url"] for o in offers_p
         if urlparse(o["offer_url"]).netloc.lower() == top_dom),
        offers_p[0]["offer_url"],
    )
    chosen = _pick_offer(offers_p)
    benefit = (chosen.get("benefit") or "").strip() or (chosen.get("title") or "").strip()
    if len(benefit) > 120:
        benefit = benefit[:117].rstrip("，、；; ") + "…"
    dl = _offer_date(chosen)
    kind = (chosen.get("kind") or "").strip()
    category = chosen.get("category") or ""
    provider = " · ".join(x for x in (kind, category) if x) or "AI 服务"
    return {
        "chosen": chosen,
        "top_url": top_url,
        "fields": {
            "provider": provider,
            "benefit": benefit,
            "benefit_highlight": [],
            "url": chosen.get("offer_url") or top_url,
            "tags": [category] if category else [],
            "deadline": dl,
            "deadline_iso": dl,
            "deadline_kind": "date" if dl else "long_term",
        },
    }


def build_entries(by_plat: dict[str, list[dict]], existing: list[dict]) -> list[dict]:
    ids, domains, keys = _build_index(existing)
    today = _today()
    entries: list[dict] = []
    for plat in sorted(by_plat):
        if plat in EXCLUDE_PLATFORMS:
            continue
        offers_p = by_plat[plat]
        payload = _card_payload(offers_p)
        chosen = payload["chosen"]
        if _covered(plat, payload["top_url"], ids, domains, keys):
            continue

        pid = slugify(plat, chosen.get("offer_url") or payload["top_url"])
        if pid in ids:
            pid = f"{pid}-jidan"
        note = (
            f"{today} 自 jidan.si 优惠动态自动收录（该平台共 {len(offers_p)} 条相关优惠）："
            f"{chosen.get('title') or ''}｜详情 {chosen.get('url') or ''}"
        )
        entries.append({
            "id": pid,
            "name": plat,
            **payload["fields"],
            "referral": {"type": "none"},
            "status": "active",
            "note": note,
            "verified_at": today,
            "tier": "normal",
            "source": "jidan",
        })
        ids.add(pid)
        # 注意：不要往 keys 里追加新平台名。否则「谷歌」先进来后会给后面
        # 的「谷歌云」判重（CJK 前缀 2 字即视为同平台），把 Google Cloud
        # 这种独立产品线误杀；同一批里 jidan 本身就是按平台拆开的。
    return entries


def _revive_candidates(card: dict, by_plat: dict[str, list[dict]]) -> list[dict]:
    """给一张已下架的 jidan 卡片找当前在架的同平台优惠。

    只认两种强信号：平台名归一后完全相等；或领取链接域名完全相同。
    刻意不用 is_same_platform 的前缀近似——CJK 2 字前缀会把「谷歌云」的
    offer 复活到「谷歌」卡片上，宁可漏复活也不张冠李戴。
    """
    nk = name_key(card.get("name") or "")
    dom = urlparse(card.get("url") or "").netloc.lower()
    hit: list[dict] = []
    for plat, offers in by_plat.items():
        if (nk and name_key(plat) == nk) or (
            dom and any(urlparse(o["offer_url"]).netloc.lower() == dom for o in offers)
        ):
            hit.extend(offers)
    return hit


def find_revivals(
    existing: list[dict], by_plat: dict[str, list[dict]]
) -> list[tuple[dict, dict]]:
    """已下架卡片（source=jidan、status=expired、到期自动下架）→ 平台有在架优惠则可复活。"""
    out: list[tuple[dict, dict]] = []
    for card in existing:
        if card.get("source") != "jidan" or card.get("status") != "expired":
            continue
        # 只复活「deadline 到期自动下架」的；人工因别的原因下架的不碰
        if (card.get("expired_reason") or "deadline_passed") != "deadline_passed":
            continue
        offers = _revive_candidates(card, by_plat)
        if not offers:
            continue
        payload = _card_payload(offers)
        payload["count"] = len(offers)
        out.append((card, payload))
    return out


def apply_revival(card: dict, payload: dict, today: str) -> None:
    """把复活字段写回卡片，并保留原下架记录在 note 里（可追溯）。"""
    old_dl = card.get("deadline_iso") or card.get("deadline") or "未定"
    old_at = card.get("expired_at") or "—"
    chosen = payload["chosen"]
    card.pop("expired_at", None)
    card.pop("expired_reason", None)
    card.update(payload["fields"])
    card["status"] = "active"
    card["verified_at"] = today
    card["note"] = (card.get("note") or "").rstrip() + (
        f" ｜ {today} 复活：jidan 出现新的在架免费优惠（{chosen.get('title') or ''}"
        f"｜详情 {chosen.get('url') or ''}），原截止 {old_dl}（{old_at} 自动置 expired），"
        f"状态改回 active，字段按新优惠重写。"
    )


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--write", action="store_true",
                    help="把新条目 / 复活结果写入 data/platforms-v2.json")
    args = ap.parse_args()

    by_plat = _live_platforms()
    existing = json.loads(PLATFORMS_FILE.read_text(encoding="utf-8"))
    entries = build_entries(by_plat, existing)
    revivals = find_revivals(existing, by_plat)
    today = _today()

    print(f"[jidan->platforms] 新增候选平台：{len(entries)}")
    for e in entries[:15]:
        print(f"  {e['id']:<24} {e['name']:<20} {e['benefit'][:50]}")
    if len(entries) > 15:
        print(f"  ... 共 {len(entries)} 条")
    print(f"[jidan->platforms] 可复活平台：{len(revivals)}")
    for card, payload in revivals[:15]:
        print(f"  {card['id']:<24} {card['name']:<20} {payload['fields']['benefit'][:50]}")
    if len(revivals) > 15:
        print(f"  ... 共 {len(revivals)} 条")

    if not args.write:
        print("（dry-run，加 --write 才会写入）")
        return
    if not entries and not revivals:
        print("没有新平台需要并入，也没有已下架卡片可复活。")
        return

    for card, payload in revivals:
        apply_revival(card, payload, today)
    existing.extend(entries)
    PLATFORMS_FILE.write_text(
        json.dumps(existing, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(f"已写入：新增 {len(entries)} 条、复活 {len(revivals)} 条，platforms-v2.json 现有 {len(existing)} 条")


if __name__ == "__main__":
    main()
