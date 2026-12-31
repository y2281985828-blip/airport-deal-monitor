#!/usr/bin/env python3
"""Airport Deal Monitor 2.0

Collect *publicly visible* promotion information for proxy-subscription ("机场")
and VPN providers, store it in SQLite (with history), and export a JSON feed
for the static GitHub Pages site.

Safety boundaries (by design):
  * Only fetches public pages / raw README files. No login, no CAPTCHA bypass,
    no account registration, no order submission.
  * Never marks a coupon as "valid" without evidence. Status values are:
      待验证 / 来源页面确认 / 结算页面确认 / 已过期
"""
from __future__ import annotations

import hashlib
import html
import json
import os
import re
import sqlite3
import sys
import time
import xml.etree.ElementTree as ET
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse, urlunparse

import requests
from bs4 import BeautifulSoup

ROOT = Path(__file__).resolve().parent
DB_PATH = ROOT / "data" / "deals.db"
OVERRIDES_PATH = ROOT / "data" / "overrides.json"
JSON_PATH = ROOT / "web" / "deals.json"
SOURCES_PATH = ROOT / "sources.json"
OFFICIAL_PATH = ROOT / "official_offers.json"

CST = timezone(timedelta(hours=8))
TIMEOUT = 25
UA_BROWSER = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36 AirportDealMonitor/2.0"
)
UA_PLAIN = "AirportDealMonitor/2.0 (public promotion monitor; contact: github repo)"

# GitHub Actions cron in .github/workflows/monitor.yml: "17 */6 * * *" (UTC)
SCHEDULE_MINUTE = 17
SCHEDULE_HOURS = (0, 6, 12, 18)
SCHEDULE_CRON = "17 */6 * * *"

CAT_FREE_TRIAL = "免费试用"
CAT_FREE_PLAN = "免费套餐"
CAT_NEWBIE = "新人福利"
CAT_COUPON = "优惠码/折扣"
CAT_LIMITED = "限时活动"
CATEGORY_ORDER = [CAT_FREE_TRIAL, CAT_FREE_PLAN, CAT_NEWBIE, CAT_COUPON, CAT_LIMITED]

STATUS_PENDING = "待验证"
STATUS_SOURCE = "来源页面确认"
STATUS_CHECKOUT = "结算页面确认"
STATUS_EXPIRED = "已过期"

RISK_THIRD_PARTY = "第三方汇总信息，非服务商官方页面，请以官网结算页为准"
RISK_UNVERIFIED_OFFICIAL = "官方页面暂未检测到原文，可能已调整或结束"
RISK_MISSING = "本次检查未在来源中发现，可能已下架"

# 免费试用筛选：只保留时长为「明确标注 >= 7 天」的试用；1 天 / 24 小时 / 3 小时 / 未标注时长的试用不导出到网页。
TRIAL_MIN_DAYS = 7
_TRIAL_CN_NUM = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
_TRIAL_DURATION_PATTERNS = [
    (re.compile(r"(?<![\d年月])(\d+(?:\.\d+)?)\s*[-–]?\s*(?:天|日)"), 1.0),
    (re.compile(r"(?<![\d.])(\d+(?:\.\d+)?)\s*[-–]?\s*(?:个小时|小时|h(?![a-z]))", re.I), 1 / 24),
    (re.compile(r"(\d+(?:\.\d+)?)\s*[-–]?\s*(?:周|星期|weeks?(?![a-z]))", re.I), 7.0),
    (re.compile(r"(\d+(?:\.\d+)?)\s*个月"), 30.0),
    (re.compile(r"(\d+(?:\.\d+)?)\s*[-–]?\s*days?(?![a-z])", re.I), 1.0),
    (re.compile(r"(\d+(?:\.\d+)?)\s*[-–]?\s*hours?(?![a-z])", re.I), 1 / 24),
    (re.compile(r"(\d+(?:\.\d+)?)\s*[-–]?\s*months?(?![a-z])", re.I), 30.0),
    (re.compile(r"(\d+(?:\.\d+)?)\s*(?:分钟|minutes?(?![a-z])|mins?(?![a-z]))", re.I), 1 / 1440),
]
_TRIAL_CN_DAY_RE = re.compile(r"([一二两三四五六七八九十])天")
_TRIAL_CN_WEEK_RE = re.compile(r"([一二两三四五六七八九十])周")


def trial_duration_days(text: str) -> float | None:
    """从优惠文案中解析试用时长（天）。没有明确时长时返回 None。"""
    t = clean_text(text or "")
    if not t:
        return None
    vals: list[float] = []
    for rx, mult in _TRIAL_DURATION_PATTERNS:
        for m in rx.finditer(t):
            try:
                vals.append(float(m.group(1)) * mult)
            except ValueError:
                continue
    for m in _TRIAL_CN_DAY_RE.finditer(t):
        n = _TRIAL_CN_NUM.get(m.group(1))
        if n:
            vals.append(float(n))
    for m in _TRIAL_CN_WEEK_RE.finditer(t):
        n = _TRIAL_CN_NUM.get(m.group(1))
        if n:
            vals.append(float(n) * 7.0)
    if not vals:
        return None
    return round(max(vals), 2)


def trial_kept(deal: dict) -> bool:
    """免费试用类：仅保留明确标注 >= TRIAL_MIN_DAYS 天的条目；其他分类不受影响。"""
    if deal.get("category") != CAT_FREE_TRIAL:
        return True
    days = trial_duration_days(" ".join(str(x or "") for x in (deal.get("title"), deal.get("description"), deal.get("evidence"))))
    return days is not None and days >= TRIAL_MIN_DAYS

# ---------------------------------------------------------------------------
# Text patterns
# ---------------------------------------------------------------------------
FREE_TRIAL_RE = re.compile(
    r"免费试用|免费体验|免费测试|试用|体验流量|体验套餐|体验金|注册送|注册即送|注册可试用|"
    r"free\s*trial|free\s*test", re.I)
FREE_PLAN_RE = re.compile(
    r"免费套餐|永久免费|长期免费|免费额度|免费流量|白嫖|免费机场|free\s*plan|free\s*tier|"
    r"free\s*forever|always\s*free|free\s*\d+\s*gb", re.I)
NEW_USER_RE = re.compile(
    r"新人|新用户|新注册|首次|首购|首单|首月|welcome|new\s*user|sign[\s-]?up", re.I)
DISCOUNT_RE = re.compile(
    r"优惠码|折扣码|优惠券|折扣|折|立减|满减|优惠|促销|特惠|特价|限时|活动|返现|"
    r"discount|coupon|promo|%\s*off|\boff\b", re.I)
SIGNAL_RE = re.compile(
    r"试用|体验|免费|白嫖|优惠|折扣|折|立减|满减|送|赠|新人|新用户|首购|首月|促销|"
    r"特惠|特价|活动|返现|coupon|promo|free|trial|discount|\boff\b", re.I)
EXPIRED_FLAG_RE = re.compile(r"已过期|已失效|已结束|过期|expired", re.I)
LONG_TERM_RE = re.compile(r"长期有效|永久有效|长期|永久|不限时|ongoing|forever", re.I)

COUPON_TEXT_RE = re.compile(
    r"(?:优惠码|折扣码|优惠券|试用券|券码|coupon\s*code|promo\s*code|coupon|promo)"
    r"\s*(?:为|是)?\s*[:：]?\s*[`*'\"“”「」『』]?\s*"
    r"([A-Za-z0-9\u4e00-\u9fff][A-Za-z0-9\u4e00-\u9fff_\-]{1,23})", re.I)
COUPON_STOPWORDS = {
    "无需", "无需优惠码", "无", "暂无", "优惠", "活动", "如下", "详见", "请", "使用", "无效",
    "已过期", "过期", "更多", "说明", "规则", "官网", "结算", "以下", "领取", "一个", "即可",
    "the", "code", "here", "now", "off", "for", "and", "free", "none",
}

DATE_YMD_RE = re.compile(r"(20\d{2})\s*[-/.年]\s*(\d{1,2})\s*[-/.月]\s*(\d{1,2})\s*[日号]?")
DATE_MD_RE = re.compile(r"(?<![\d年])(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]")
DATE_DOT_RE = re.compile(r"(?<![\d.¥￥$€])(\d{1,2})\.(\d{1,2})(?![\d.%]|[/GgTtMm元块折])")

MD_LINK_RE = re.compile(r"\[([^\]]*)\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
TABLE_SEP_RE = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)+\|?\s*$")


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------
def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def sha1(text: str, n: int = 16) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:n]


def normalize_text(text: str) -> str:
    return re.sub(r"[^\w\u4e00-\u9fff]+", "", (text or "").lower())


def provider_key(name: str) -> str:
    s = (name or "").lower().strip()
    s = re.sub(r"[\s·•\-_|/\\（）()【】\[\]「」『』:：,，、！!？?]+", "", s)
    s = re.sub(r"(机场|加速器|专线|梯子|节点|vpn|network|cloud)+$", "", s)
    return s or normalize_text(name)


def normalize_url(url: str) -> str:
    p = urlparse((url or "").strip())
    if p.scheme not in ("http", "https") or not p.netloc:
        raise ValueError("仅支持 http/https 来源")
    return urlunparse((p.scheme, p.netloc.lower(), p.path or "/", p.params, p.query, ""))


def clean_text(value: str) -> str:
    v = html.unescape(value or "")
    v = re.sub(r"<br\s*/?>", " ", v, flags=re.I)
    v = re.sub(r"\s+", " ", v)
    return v.strip()


def cell_text(cell: str):
    """Markdown table cell -> (plain text, [links])."""
    s = cell or ""
    links = [m.group(2) for m in MD_LINK_RE.finditer(s)]
    s = MD_LINK_RE.sub(lambda m: m.group(1), s)
    s = re.sub(r"<br\s*/?>", " ", s, flags=re.I)
    s = s.replace("`", "").replace("*", "").replace("~~", "").replace("~", "")
    s = re.sub(r"<[^>]+>", " ", s)
    s = clean_text(s)
    return s.strip(" |"), links


def clean_provider(text: str) -> str:
    p = clean_text(text)
    p = p.strip(" -*|·•:：")
    p = re.sub(r"^(?:(?:\d{1,2}|[①-⑳]|No\.?\s*\d+)\s*[.、:：)）]\s*|\d{1,2}\s+(?=[\u4e00-\u9fffA-Za-z]))", "", p, flags=re.I)
    return p[:60].strip()


# ---------------------------------------------------------------------------
# Date / expiry parsing
# ---------------------------------------------------------------------------
def _mk_date(y: int, m: int, d: int):
    try:
        return date(y, m, d)
    except ValueError:
        return None


def parse_expiry(text: str, today: date):
    """Return (expiry_text, expires_at_iso or None, is_long_term, explicitly_expired)."""
    raw = clean_text(text)
    if not raw:
        return None, None, False, False
    is_long = bool(LONG_TERM_RE.search(raw)) and not DATE_YMD_RE.search(raw) and not DATE_MD_RE.search(raw) and not DATE_DOT_RE.search(raw)
    explicit_expired = bool(re.search(r"已过期|已失效|已结束|expired", raw, re.I))

    found = []
    for m in DATE_YMD_RE.finditer(raw):
        d = _mk_date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        if d:
            found.append((m.start(), d))
    for m in DATE_MD_RE.finditer(raw):
        d = _mk_date(today.year, int(m.group(1)), int(m.group(2)))
        if d and (today - d).days > 60:
            d = _mk_date(today.year + 1, int(m.group(1)), int(m.group(2)))
        if d:
            found.append((m.start(), d))
    for m in DATE_DOT_RE.finditer(raw):
        mm, dd = int(m.group(1)), int(m.group(2))
        if not (1 <= mm <= 12 and 1 <= dd <= 31):
            continue
        d = _mk_date(today.year, mm, dd)
        if d and (today - d).days > 60:
            d = _mk_date(today.year + 1, mm, dd)
        if d:
            found.append((m.start(), d))

    expiry_text = raw[:40]
    if is_long and not found:
        return "长期有效", None, True, False
    if not found:
        return (expiry_text if explicit_expired else None), None, False, explicit_expired
    # Use the last date mentioned (promo ranges are written "start - end").
    found.sort(key=lambda x: x[0])
    end_date = found[-1][1]
    return expiry_text, end_date.isoformat(), False, explicit_expired


# ---------------------------------------------------------------------------
# Classification & coupon extraction
# ---------------------------------------------------------------------------
def classify_offer(text: str, coupon: str | None) -> str:
    t = text or ""
    if FREE_TRIAL_RE.search(t):
        return CAT_FREE_TRIAL
    if FREE_PLAN_RE.search(t):
        return CAT_FREE_PLAN
    if coupon:
        return CAT_NEWBIE if NEW_USER_RE.search(t) else CAT_COUPON
    if NEW_USER_RE.search(t) and re.search(r"折|优惠|送|赠|福利|首", t):
        return CAT_NEWBIE
    if DISCOUNT_RE.search(t):
        return CAT_COUPON
    return CAT_LIMITED


def clean_coupon_value(raw: str) -> str | None:
    s = clean_text(raw).strip(" `*~\"'“”「」『』:：")
    if not s or s in {"-", "—", "–", "无", "暂无", "N/A", "n/a"}:
        return None
    if re.search(r"无需|不需要|不用|暂无|没有|无优惠码", s):
        return None
    s = re.sub(r"\s+", " ", s)
    if len(s) < 2 or len(s) > 32:
        return None
    if s.lower() in COUPON_STOPWORDS:
        return None
    if not re.search(r"[A-Za-z0-9\u4e00-\u9fff]", s):
        return None
    return s


def extract_coupon(text: str) -> str | None:
    t = clean_text(text)
    if not t:
        return None
    for m in COUPON_TEXT_RE.finditer(t):
        val = clean_coupon_value(m.group(1))
        if val and val.lower() not in COUPON_STOPWORDS:
            # Avoid capturing generic prose such as "优惠码活动" / "优惠码使用说明"
            if re.search(r"(活动|说明|无效|过期|如下|规则)$", val):
                continue
            return val
    return None


def has_signal(text: str) -> bool:
    return bool(SIGNAL_RE.search(text or ""))


# ---------------------------------------------------------------------------
# Item builder
# ---------------------------------------------------------------------------
def build_item(provider, region, offer_text, *, coupon=None, expiry_raw="", provider_url=None,
               force_trial=False, extra_text="") -> dict | None:
    provider = clean_provider(provider)
    offer_text = clean_text(offer_text)
    extra_text = clean_text(extra_text)
    if not provider or not offer_text:
        return None
    if not coupon:
        coupon = extract_coupon(offer_text + " " + extra_text)
    full_text = " ".join(x for x in (offer_text, extra_text) if x)
    category = classify_offer(full_text, coupon)
    if force_trial and category not in (CAT_FREE_TRIAL, CAT_FREE_PLAN):
        category = CAT_FREE_TRIAL
    expiry_text, expires_at, is_long, explicit_expired = parse_expiry(expiry_raw, datetime.now(CST).date())
    if not expiry_raw:
        # Only try to mine a date out of the offer text when it looks like an expiry hint.
        if re.search(r"有效期|截止|到期|至\s*20\d{2}|至\s*\d{1,2}\s*月", full_text):
            expiry_text, expires_at, is_long, explicit_expired = parse_expiry(full_text, datetime.now(CST).date())
    desc = full_text[:240]
    summary = re.sub(r"^(?:试用券|优惠券|优惠码|折扣码)\s*[:：]\s*", "", offer_text)
    title = f"{provider}｜{summary[:46]}"
    if coupon and coupon.lower() not in summary.lower():
        title += f"（码：{coupon}）"
    return {
        "provider": provider,
        "provider_key": provider_key(provider),
        "region": region,
        "category": category,
        "title": title[:120],
        "coupon": coupon,
        "description": desc,
        "evidence": full_text[:300],
        "expires_at": expires_at,
        "expiry_text": expiry_text,
        "is_long_term": is_long,
        "explicit_expired": explicit_expired,
        "provider_url": provider_url,
    }


# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------
SCHEMA = """
CREATE TABLE IF NOT EXISTS deals (
  id TEXT PRIMARY KEY,
  provider TEXT NOT NULL,
  provider_key TEXT NOT NULL,
  region TEXT NOT NULL,
  title TEXT NOT NULL,
  category TEXT NOT NULL,
  coupon_code TEXT,
  description TEXT NOT NULL,
  evidence TEXT,
  source_id TEXT NOT NULL,
  source_name TEXT NOT NULL,
  source_url TEXT NOT NULL,
  provider_url TEXT,
  trust_level TEXT NOT NULL DEFAULT 'third_party',
  status TEXT NOT NULL DEFAULT '待验证',
  status_note TEXT,
  risk_flag TEXT,
  expires_at TEXT,
  expiry_text TEXT,
  first_seen TEXT NOT NULL,
  last_seen TEXT NOT NULL,
  last_checked TEXT NOT NULL,
  missing_count INTEGER NOT NULL DEFAULT 0,
  content_hash TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_deals_source ON deals(source_id);
CREATE INDEX IF NOT EXISTS idx_deals_status ON deals(status);
CREATE INDEX IF NOT EXISTS idx_deals_last_seen ON deals(last_seen);

CREATE TABLE IF NOT EXISTS deal_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  deal_id TEXT NOT NULL,
  event TEXT NOT NULL,
  detail TEXT,
  at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_deal ON deal_events(deal_id);

CREATE TABLE IF NOT EXISTS source_checks (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id INTEGER,
  source_id TEXT NOT NULL,
  source_name TEXT NOT NULL,
  url TEXT NOT NULL,
  checked_at TEXT NOT NULL,
  ok INTEGER NOT NULL,
  http_status INTEGER,
  items_seen INTEGER DEFAULT 0,
  items_new INTEGER DEFAULT 0,
  error TEXT
);
CREATE INDEX IF NOT EXISTS idx_checks_source ON source_checks(source_id);

CREATE TABLE IF NOT EXISTS runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  started_at TEXT NOT NULL,
  finished_at TEXT,
  ok INTEGER NOT NULL DEFAULT 0,
  sources_total INTEGER DEFAULT 0,
  sources_ok INTEGER DEFAULT 0,
  sources_error INTEGER DEFAULT 0,
  deals_total INTEGER DEFAULT 0,
  deals_active INTEGER DEFAULT 0,
  deals_new INTEGER DEFAULT 0,
  marked_expired INTEGER DEFAULT 0,
  note TEXT
);

CREATE TABLE IF NOT EXISTS providers (
  provider_key TEXT PRIMARY KEY,
  provider TEXT NOT NULL,
  region TEXT NOT NULL,
  source_count INTEGER DEFAULT 0,
  deal_count INTEGER DEFAULT 0,
  active_count INTEGER DEFAULT 0,
  coupon_count INTEGER DEFAULT 0,
  first_seen TEXT,
  last_seen TEXT
);
"""

DEAL_COLUMNS = [
    "id", "provider", "provider_key", "region", "title", "category", "coupon_code",
    "description", "evidence", "source_id", "source_name", "source_url", "provider_url",
    "trust_level", "status", "status_note", "risk_flag", "expires_at", "expiry_text",
    "first_seen", "last_seen", "last_checked", "missing_count", "content_hash",
]


def db():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    # Migrate / reset an old v1 table if its schema is incompatible.
    cur = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='deals'")
    if cur.fetchone():
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(deals)")}
        if "provider_key" not in cols or "source_id" not in cols:
            conn.execute("DROP TABLE IF EXISTS deals")
    conn.executescript(SCHEMA)
    conn.commit()
    return conn


def add_event(conn, deal_id: str, event: str, detail: str, at: str):
    conn.execute("INSERT INTO deal_events(deal_id, event, detail, at) VALUES (?,?,?,?)",
                 (deal_id, event, (detail or "")[:300], at))


def upsert_deal(conn, source: dict, item: dict, now_dt: datetime, run_stats: dict):
    """Insert or update one parsed deal item. Returns ('new'|'updated'|'unchanged')."""
    now_s = iso(now_dt)
    today = now_dt.astimezone(CST).date().isoformat()
    trust = source.get("trust", "third_party")
    base_status = STATUS_SOURCE if trust == "official" else STATUS_PENDING
    coupon = item.get("coupon")
    if coupon:
        ident = f"{source['id']}|{item['provider_key']}|{item['category']}|{str(coupon).lower()}"
    else:
        ident = f"{source['id']}|{item['provider_key']}|{item['category']}|{sha1(normalize_text(item['description']), 12)}"
    deal_id = sha1(ident, 16)
    content_hash = sha1(f"{item['title']}|{item['description']}|{item.get('expires_at') or ''}|{coupon or ''}", 16)

    expires_at = item.get("expires_at")
    expired_now = bool(expires_at and expires_at < today) or bool(item.get("explicit_expired"))

    row = conn.execute("SELECT * FROM deals WHERE id=?", (deal_id,)).fetchone()
    if row is None:
        if trust == "official":
            status = STATUS_SOURCE
            risk = None
        else:
            status = STATUS_PENDING
            risk = RISK_THIRD_PARTY
        status_note = None
        if expired_now:
            status = STATUS_EXPIRED
            status_note = f"已过有效期（{expires_at}）" if expires_at and expires_at < today else "来源标注已过期"
        conn.execute(f"""
          INSERT INTO deals ({','.join(DEAL_COLUMNS)})
          VALUES ({','.join('?' * len(DEAL_COLUMNS))})
        """, (
            deal_id, item["provider"], item["provider_key"], item["region"], item["title"],
            item["category"], coupon, item["description"], item["evidence"], source["id"],
            source["name"], source.get("homepage") or source["url"], item.get("provider_url"),
            trust, status, status_note, risk, expires_at, item.get("expiry_text"), now_s, now_s,
            now_s, 0, content_hash))
        detail = "来源：" + source["name"]
        if expired_now:
            detail += "；来源标注/日期显示已过期"
        add_event(conn, deal_id, "首次发现", detail, now_s)
        run_stats["new"] += 1
        return "new"

    old = dict(row)
    prev_status = old["status"]
    prev_hash = old["content_hash"]

    # Re-evaluate status.
    if expired_now:
        status = STATUS_EXPIRED
        note = old["status_note"] if prev_status == STATUS_EXPIRED else (
            f"已过有效期（{expires_at}）" if expires_at and expires_at < today else "来源标注已过期")
    elif prev_status == STATUS_EXPIRED:
        status = base_status
        note = None
    elif trust == "official":
        status = STATUS_SOURCE if prev_status in (STATUS_SOURCE, STATUS_PENDING) else prev_status
        note = None
    elif prev_status == STATUS_PENDING:
        status = base_status
        note = None
    else:
        status = prev_status  # e.g. 结算页面确认 stays unless expired
        note = old["status_note"]

    risk = old["risk_flag"]
    if trust == "official":
        risk = None
    elif risk in (None, RISK_UNVERIFIED_OFFICIAL, RISK_MISSING) or prev_status == STATUS_EXPIRED:
        risk = RISK_THIRD_PARTY
    if expired_now:
        risk = risk or None

    updated = {
        "provider": item["provider"],
        "region": item["region"],
        "title": item["title"],
        "category": item["category"],
        "coupon_code": coupon,
        "description": item["description"],
        "evidence": item["evidence"],
        "source_name": source["name"],
        "source_url": source.get("homepage") or source["url"],
        "provider_url": item.get("provider_url") or old["provider_url"],
        "status": status,
        "status_note": note,
        "risk_flag": risk,
        "expires_at": expires_at,
        "expiry_text": item.get("expiry_text"),
        "last_seen": now_s,
        "last_checked": now_s,
        "missing_count": 0,
        "content_hash": content_hash,
    }
    sets = ",".join(f"{k}=?" for k in updated)
    conn.execute(f"UPDATE deals SET {sets} WHERE id=?", (*updated.values(), deal_id))

    if prev_hash != content_hash:
        add_event(conn, deal_id, "信息更新", "来源页面的优惠描述有变化", now_s)
    if status != prev_status:
        detail = f"{prev_status} → {status}"
        if note:
            detail += f"（{note}）"
        add_event(conn, deal_id, "状态变更", detail, now_s)
        if status == STATUS_EXPIRED:
            run_stats["marked_expired"] += 1
    if prev_status == STATUS_EXPIRED and status != STATUS_EXPIRED:
        add_event(conn, deal_id, "恢复有效", "优惠重新出现在来源页面", now_s)
    return "updated"


# ---------------------------------------------------------------------------
# Markdown parsing
# ---------------------------------------------------------------------------
def parse_markdown_tables(text: str):
    """Return list of tables: {headings: [...], header: [...], rows: [[...]], provider_url}."""
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    tables = []
    heading_stack = []  # list of (level, text)
    ctx_url = None
    i = 0
    n = len(lines)
    while i < n:
        line = lines[i]
        m = re.match(r"^(#{1,6})\s+(.*)$", line)
        if m:
            level = len(m.group(1))
            title = clean_text(m.group(2))
            heading_stack = [(lv, t) for lv, t in heading_stack if lv < level]
            heading_stack.append((level, title))
            ctx_url = None
            i += 1
            continue
        if re.search(r"官网", line) and not line.strip().startswith("|"):
            lm = MD_LINK_RE.search(line)
            if lm:
                ctx_url = lm.group(2)
        if line.strip().startswith("|") and i + 1 < n and TABLE_SEP_RE.match(lines[i + 1]):
            header = split_table_row(line)
            rows = []
            j = i + 2
            while j < n and lines[j].strip().startswith("|"):
                cells = split_table_row(lines[j])
                if cells and any(c.strip() for c in cells):
                    rows.append(cells)
                j += 1
            tables.append({
                "headings": [t for _, t in heading_stack],
                "header": header,
                "rows": rows,
                "provider_url": ctx_url,
            })
            i = j
            continue
        i += 1
    return tables


def split_table_row(line: str):
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|"):
        s = s[:-1]
    s = s.replace("\\|", "\u0001")
    return [c.replace("\u0001", "|") for c in s.split("|")]


def detect_columns(headers):
    cols = {}
    for i, h in enumerate(headers):
        hh = re.sub(r"\s+", "", h or "")
        if not hh:
            continue
        if re.search(r"^排名$|^序号$|^编号$|^排序$|^#", hh):
            continue
        if "date" not in cols and re.search(r"更新日期|发布日期|^日期$", hh):
            cols["date"] = i
            continue
        if "coupon" not in cols and re.search(r"优惠码|折扣码|券码|优惠券|coupon", hh, re.I):
            cols["coupon"] = i
            continue
        if "expiry" not in cols and re.search(r"有效期|活动时间|截止|到期|结束时间", hh):
            cols["expiry"] = i
            continue
        if "link" not in cols and re.search(r"官网|入口|链接|网址|地址|url", hh, re.I):
            cols["link"] = i
            continue
        if "provider" not in cols and re.search(r"机场|服务商|商家|平台|品牌|^名称$|名称|机构", hh) \
                and not re.search(r"优惠|活动|说明|内容|参数|理由|特点|简介|测评|订阅", hh):
            cols["provider"] = i
            continue
        if "offer" not in cols and re.search(r"优惠内容|优惠|折扣|活动内容|试用说明|免费体验|体验|套餐|价格|说明|备注|特点|推荐理由|内容", hh):
            cols["offer"] = i
            continue
    return cols


def heading_provider(heading: str) -> str:
    h = clean_text(heading)
    h = re.sub(r"^(?:[^\w\u4e00-\u9fff]+|\d+\s*[.、:：)）]\s*)+", "", h)
    return clean_provider(h)


def looks_like_trial_header(header_join: str) -> bool:
    return bool(re.search(r"试用|体验|免费|白嫖", header_join))


def parse_markdown_source(text: str, source: dict):
    """Extract deal items from a markdown source. Returns (items, meta)."""
    region = source.get("region", "国内")
    include_any = source.get("include_headers")
    include_all = source.get("include_headers_all")
    exclude_any = source.get("exclude_headers")
    items = []
    skipped_tables = 0

    for table in parse_markdown_tables(text):
        headers = [cell_text(h)[0] for h in table["header"]]
        header_join = " ".join(headers)
        if include_any and not any(k in header_join for k in include_any):
            skipped_tables += 1
            continue
        if include_all and not all(k in header_join for k in include_all):
            skipped_tables += 1
            continue
        if exclude_any and any(k in header_join for k in exclude_any):
            skipped_tables += 1
            continue

        cols = detect_columns(headers)
        ctx_provider = None
        for h in reversed(table["headings"]):
            if re.match(r"^#{0,6}\s*\d+\s*[.、]", h) or re.match(r"^\d+\s*[.、]", h):
                ctx_provider = heading_provider(h)
                break
        if not ctx_provider and table["headings"]:
            # Fallback: last heading if it is not a generic section name
            last = heading_provider(table["headings"][-1])
            if last and not re.search(r"目录|导航|汇总|专区|列表|索引|公告|动态|排行|指南|说明|推荐$", last):
                ctx_provider = last

        # ---- key / value table (e.g. | 参数 | 说明 |) -------------------------
        if "provider" not in cols and len(headers) >= 2 and re.search(r"参数|项目|字段|属性|项目名", headers[0]):
            if not ctx_provider:
                continue
            for row in table["rows"]:
                if len(row) < 2:
                    continue
                key = cell_text(row[0])[0]
                val = cell_text(row[1])[0]
                if not val or val in {"未提供", "无", "—", "-", "暂无"}:
                    continue
                if not re.search(r"优惠|试用|体验|福利|活动|价格", key):
                    continue
                if key == "价格" and not re.search(r"免费|试用|体验|白嫖|送", val):
                    continue
                item = build_item(ctx_provider, region, f"{key}：{val}" if key != "优惠" else val,
                                  expiry_raw=val, provider_url=table.get("provider_url"))
                if item:
                    items.append(item)
            continue

        if "provider" not in cols:
            skipped_tables += 1
            continue

        p_idx = cols["provider"]
        force_trial = looks_like_trial_header(header_join)

        for row in table["rows"]:
            if len(row) < len(headers):
                row = list(row) + [""] * (len(headers) - len(row))
            p_text, p_links = cell_text(row[p_idx])
            provider = clean_provider(p_text)
            if not provider or len(provider) < 2 or provider in {"机场", "名称", "排名", "-", "—"}:
                continue
            if re.search(r"[/／、,，]\s*$", provider):
                continue

            link_urls = list(p_links)
            if "link" in cols:
                _, l2 = cell_text(row[cols["link"]])
                link_urls.extend(l2)
            for i2, c in enumerate(row):
                if i2 in (p_idx, cols.get("coupon"), cols.get("date")):
                    continue
                _, l3 = cell_text(c)
                link_urls.extend(l3)
            prov_url = next((u for u in link_urls if u.startswith("http")), None) or table.get("provider_url")

            coupon_raw = cell_text(row[cols["coupon"]])[0] if "coupon" in cols else ""
            expiry_raw = cell_text(row[cols["expiry"]])[0] if "expiry" in cols else ""

            ignore_idx = {i2 for i2, hh0 in enumerate(headers) if re.search(r"^排名$|^序号$|^编号$|^排序$|^#", re.sub(r"\s+", "", hh0 or ""))}
            other_parts = []
            for i2, h in enumerate(headers):
                if i2 in (p_idx, cols.get("coupon"), cols.get("date"), cols.get("link"), cols.get("expiry")) or i2 in ignore_idx:
                    continue
                t = cell_text(row[i2])[0]
                if t:
                    other_parts.append(t)
            offer_text = " ".join(other_parts).strip()
            if not offer_text and not coupon_raw:
                continue

            if "coupon" in cols:
                coupon = clean_coupon_value(coupon_raw)
                # status-like cells may carry "已过期（2026-12-30）"
                if not expiry_raw:
                    for part in other_parts:
                        if EXPIRED_FLAG_RE.search(part) or DATE_YMD_RE.search(part):
                            expiry_raw = part
                            break
                # skip pure navigation/footnote rows
                if coupon is None and not has_signal(offer_text) and not force_trial:
                    continue
                item = build_item(provider, region, offer_text or coupon_raw, coupon=coupon,
                                  expiry_raw=expiry_raw, provider_url=prov_url, force_trial=force_trial)
            else:
                if not has_signal(offer_text):
                    continue
                coupon = extract_coupon(offer_text)
                if not expiry_raw:
                    for part in other_parts:
                        if EXPIRED_FLAG_RE.search(part):
                            expiry_raw = part
                            break
                item = build_item(provider, region, offer_text, coupon=coupon,
                                  expiry_raw=expiry_raw, provider_url=prov_url, force_trial=force_trial)
            if item:
                items.append(item)

    # ---- prose / bullet list extraction (opt-in per source) ------------------
    if source.get("parse_prose"):
        items.extend(parse_markdown_prose(text, region))

    # ---- de-duplicate inside the same source & run ---------------------------
    dedup = {}
    for it in items:
        if it.get("coupon"):
            k = (it["provider_key"], it["category"], it["coupon"].lower())
        else:
            k = (it["provider_key"], it["category"], sha1(normalize_text(it["description"]), 12))
        dedup.setdefault(k, it)
    meta = {"tables_total": None, "tables_skipped": skipped_tables}
    return list(dedup.values()), meta


PROSE_SKIP_RE = re.compile(r"免费节点|节点订阅|订阅链接|公益|频道|客户端|telegram|t\.me|github\.com|测评|教程|已死|长期未更新", re.I)


def parse_markdown_prose(text: str, region: str):
    items = []
    for raw_line in text.split("\n"):
        line = raw_line.strip()
        m = re.match(r"^[-*+]\s+(.*)$", line)
        if not m:
            continue
        body = m.group(1)
        um = re.search(r"https?://\S+", body)
        if not um:
            continue
        url = um.group(0).rstrip(").,，。")
        before = cell_text(body[:um.start()].strip(" -—:：|"))[0]
        after = cell_text(body[um.end():].strip(" -—:：|"))[0]
        combined = f"{before} {after}".strip()
        if not combined or PROSE_SKIP_RE.search(combined) or PROSE_SKIP_RE.search(url):
            continue
        if not has_signal(combined):
            continue
        provider = cell_text(before)[0] if before else ""
        provider = re.sub(r"^\[|\]\(.*$", "", provider).strip()
        if not provider or len(provider) > 30:
            # try leading name from after-text
            pm = re.match(r"^([A-Za-z0-9\u4e00-\u9fff·\s]{2,20}?)[，,：:\s]", after)
            provider = pm.group(1).strip() if pm else ""
        if not provider:
            continue
        offer_text = after if after else combined
        item = build_item(provider, region, offer_text, provider_url=url)
        if item:
            items.append(item)
    return items


# ---------------------------------------------------------------------------
# RSS / Atom parsing
# ---------------------------------------------------------------------------
def decode_response(r: requests.Response):
    """Pick a sensible text encoding (requests defaults text/* to ISO-8859-1)."""
    ct = r.headers.get("content-type", "")
    m = re.search(r"charset=([\w\-]+)", ct, re.I)
    if m:
        r.encoding = m.group(1)
    elif not r.encoding or r.encoding.lower() in ("iso-8859-1", "latin-1"):
        r.encoding = r.apparent_encoding or "utf-8"


def fetch_text(url: str, ua: str = UA_PLAIN) -> requests.Response:
    r = requests.get(url, headers={"User-Agent": ua, "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8"},
                     timeout=TIMEOUT)
    r.raise_for_status()
    if len(r.content) > 6_000_000:
        raise ValueError("内容超过 6MB，跳过")
    decode_response(r)
    return r


def parse_rss_source(content: bytes, source: dict):
    region = source.get("region", "国内")
    root = ET.fromstring(content)
    items = []
    for node in root.findall(".//item"):
        title = clean_text(node.findtext("title", default=""))
        desc = clean_text(node.findtext("description", default=""))
        link = clean_text(node.findtext("link", default="")) or source.get("homepage") or source["url"]
        text = f"{title} {desc}".strip()
        if not has_signal(text):
            continue
        coupon = extract_coupon(text)
        provider = source.get("provider") or source["name"]
        item = build_item(provider, region, text[:400], coupon=coupon, provider_url=link)
        if item:
            items.append(item)
    ns = {"a": "http://www.w3.org/2005/Atom"}
    for node in root.findall(".//a:entry", ns):
        title = clean_text(node.findtext("a:title", default="", namespaces=ns))
        desc = clean_text(node.findtext("a:summary", default="", namespaces=ns) or node.findtext("a:content", default="", namespaces=ns))
        link_node = node.find("a:link", ns)
        link = link_node.attrib.get("href", "") if link_node is not None else ""
        text = f"{title} {desc}".strip()
        if not has_signal(text):
            continue
        coupon = extract_coupon(text)
        provider = source.get("provider") or source["name"]
        item = build_item(provider, region, text[:400], coupon=coupon, provider_url=link or None)
        if item:
            items.append(item)
    dedup = {}
    for it in items:
        key = (it["provider_key"], it["category"], (it.get("coupon") or sha1(normalize_text(it["description"]), 12)).lower())
        dedup.setdefault(key, it)
    return list(dedup.values())


# ---------------------------------------------------------------------------
# HTML page source (generic, opt-in)
# ---------------------------------------------------------------------------
def parse_html_source(content: bytes, source: dict):
    """Very conservative extractor: only lines matching explicit deal phrases."""
    region = source.get("region", "国内")
    soup = BeautifulSoup(content, "html.parser")
    for tag in soup(["script", "style", "noscript", "svg", "nav", "footer"]):
        tag.decompose()
    text = soup.get_text("\n", strip=True)
    provider = source.get("provider") or source["name"]
    items = []
    for line in text.split("\n"):
        s = clean_text(line)
        if len(s) < 8 or len(s) > 180:
            continue
        if not re.search(r"免费试用|免费体验|注册送|注册即送|新人|优惠码|折扣码|优惠券|\d+\s*折|限时", s):
            continue
        coupon = extract_coupon(s)
        item = build_item(provider, region, s, coupon=coupon, provider_url=source.get("homepage"))
        if item:
            items.append(item)
    dedup = {}
    for it in items:
        key = (it["provider_key"], it["category"], (it.get("coupon") or sha1(normalize_text(it["description"]), 12)).lower())
        dedup.setdefault(key, it)
    return list(dedup.values())


# ---------------------------------------------------------------------------
# Source processing
# ---------------------------------------------------------------------------
def process_source(conn, source: dict, run_id: int, now_dt: datetime, run_stats: dict) -> dict:
    result = {"id": source["id"], "ok": False, "http_status": None, "items_seen": 0,
              "items_new": 0, "error": None, "checked_at": iso(now_dt)}
    kind = source.get("kind", "markdown").lower()
    try:
        if source.get("trust") == "official":
            raise ValueError("official 来源请在 official_offers.json 中配置")
        url = source["url"]
        normalize_url(url)
        if kind == "markdown":
            resp = fetch_text(url, UA_PLAIN)
            result["http_status"] = resp.status_code
            items, _meta = parse_markdown_source(resp.text, source)
        elif kind == "rss":
            resp = fetch_text(url, UA_PLAIN)
            result["http_status"] = resp.status_code
            items = parse_rss_source(resp.content, source)
        elif kind == "html":
            resp = fetch_text(url, UA_BROWSER)
            result["http_status"] = resp.status_code
            items = parse_html_source(resp.content, source)
        else:
            raise ValueError(f"不支持的来源类型: {kind}")

        result["ok"] = True
        result["items_seen"] = len(items)
        seen_ids = set()
        for item in items:
            outcome = upsert_deal(conn, source, item, now_dt, run_stats)
            if outcome == "new":
                result["items_new"] += 1
        # Which deal ids exist for this source now? (recompute identically to upsert_deal)
        for item in items:
            coupon = item.get("coupon")
            if coupon:
                ident = f"{source['id']}|{item['provider_key']}|{item['category']}|{str(coupon).lower()}"
            else:
                ident = f"{source['id']}|{item['provider_key']}|{item['category']}|{sha1(normalize_text(item['description']), 12)}"
            seen_ids.add(sha1(ident, 16))

        # Mark deals that disappeared from this source.
        stale_limit = int(source.get("stale_after_misses", 2))
        now_s = iso(now_dt)
        today = now_dt.astimezone(CST).date().isoformat()
        rows = conn.execute("SELECT * FROM deals WHERE source_id=? AND status != ?", (source["id"], STATUS_EXPIRED)).fetchall()
        for r in rows:
            if r["id"] in seen_ids:
                continue
            if r["expires_at"] and r["expires_at"] < today:
                continue  # handled by the expiry sweep
            mc = int(r["missing_count"] or 0) + 1
            if mc >= stale_limit:
                conn.execute("UPDATE deals SET missing_count=?, status=?, status_note=?, risk_flag=?, last_checked=? WHERE id=?",
                             (mc, STATUS_EXPIRED, f"连续{mc}次检查未在来源中出现", r["risk_flag"] or RISK_MISSING, now_s, r["id"]))
                add_event(conn, r["id"], "状态变更", f"{r['status']} → {STATUS_EXPIRED}（连续{mc}次检查未在来源中出现）", now_s)
                run_stats["marked_expired"] += 1
            else:
                conn.execute("UPDATE deals SET missing_count=?, risk_flag=?, last_checked=? WHERE id=?",
                             (mc, RISK_MISSING, now_s, r["id"]))
    except Exception as exc:  # noqa: BLE001
        result["error"] = f"{type(exc).__name__}: {str(exc)[:240]}"
        print(f"[错误] {source.get('name', source.get('id'))}: {result['error']}")
    finally:
        conn.execute("""INSERT INTO source_checks(run_id, source_id, source_name, url, checked_at, ok, http_status, items_seen, items_new, error)
                        VALUES (?,?,?,?,?,?,?,?,?,?)""",
                     (run_id, source["id"], source["name"], source["url"], result["checked_at"],
                      1 if result["ok"] else 0, result["http_status"], result["items_seen"],
                      result["items_new"], result["error"]))
    if result["ok"]:
        print(f"[完成] {source['name']}: 解析 {result['items_seen']} 条，新增 {result['items_new']} 条")
    return result


# ---------------------------------------------------------------------------
# Official offers (curated, re-verified on every run)
# ---------------------------------------------------------------------------
def process_official_offer(conn, offer: dict, now_dt: datetime, run_stats: dict) -> dict:
    sid = offer["id"]
    url = offer["url"]
    result = {"id": sid, "ok": False, "http_status": None, "items_seen": 0, "items_new": 0,
              "error": None, "checked_at": iso(now_dt)}
    now_s = iso(now_dt)
    today = now_dt.astimezone(CST).date().isoformat()
    deal_id = sha1(f"official|{sid}", 16)
    verify_any = offer.get("verify_any") or []
    try:
        resp = fetch_text(url, UA_BROWSER)
        result["http_status"] = resp.status_code
        raw_lower = re.sub(r"\s+", " ", html.unescape(resp.text)).lower()
        soup = BeautifulSoup(resp.text, "html.parser")
        for tag in soup(["script", "style", "noscript", "svg"]):
            tag.decompose()
        visible = re.sub(r"\s+", " ", soup.get_text(" ", strip=True)).lower()
        verified = any(kw.lower() in visible or kw.lower() in raw_lower for kw in verify_any) if verify_any else False
        result["ok"] = True
        result["items_seen"] = 1
    except Exception as exc:  # noqa: BLE001
        result["error"] = f"{type(exc).__name__}: {str(exc)[:240]}"
        print(f"[错误] 官网核验失败 {offer.get('provider')}: {result['error']}")
        conn.execute("""INSERT INTO source_checks(run_id, source_id, source_name, url, checked_at, ok, http_status, items_seen, items_new, error)
                        VALUES (?,?,?,?,?,?,?,?,?,?)""",
                     (None, sid, offer["provider"] + " 官网", url, result["checked_at"], 0,
                      result["http_status"], 0, 0, result["error"]))
        # Ensure the offer still exists in DB (as 待验证) without downgrading an existing record.
        row = conn.execute("SELECT * FROM deals WHERE id=?", (deal_id,)).fetchone()
        if row is None:
            conn.execute(f"INSERT INTO deals ({','.join(DEAL_COLUMNS)}) VALUES ({','.join('?' * len(DEAL_COLUMNS))})", (
                deal_id, offer["provider"], provider_key(offer["provider"]), offer.get("region", "海外"),
                offer["title"], offer.get("category", CAT_FREE_PLAN), offer.get("coupon_code"),
                offer["description"], offer.get("evidence") or offer["description"], sid,
                offer["provider"] + " 官网", url, offer.get("provider_url") or url, "official",
                STATUS_PENDING, "尚未完成官方页面核验", RISK_UNVERIFIED_OFFICIAL,
                offer.get("expires_at"), offer.get("expiry_text"), now_s, now_s, now_s, 0,
                sha1(offer["title"] + offer["description"], 16)))
            add_event(conn, deal_id, "首次发现", "来源：" + offer["provider"] + " 官网（待核验）", now_s)
        return result

    # Verification succeeded (page fetched).
    conn.execute("""INSERT INTO source_checks(run_id, source_id, source_name, url, checked_at, ok, http_status, items_seen, items_new, error)
                    VALUES (?,?,?,?,?,?,?,?,?,?)""",
                 (None, sid, offer["provider"] + " 官网", url, result["checked_at"], 1,
                  result["http_status"], 1, 0, None))

    row = conn.execute("SELECT * FROM deals WHERE id=?", (deal_id,)).fetchone()
    expires_at = offer.get("expires_at")
    expired_by_date = bool(expires_at and expires_at < today)
    content_hash = sha1(offer["title"] + "|" + offer["description"] + "|" + (expires_at or ""), 16)

    if row is None:
        if expired_by_date:
            status, note, risk = STATUS_EXPIRED, "已过有效期", None
        elif verified:
            status, note, risk = STATUS_SOURCE, "官网页面已检测到相关表述", None
        else:
            status, note, risk = STATUS_PENDING, "官方页面暂未检测到原文", RISK_UNVERIFIED_OFFICIAL
        conn.execute(f"INSERT INTO deals ({','.join(DEAL_COLUMNS)}) VALUES ({','.join('?' * len(DEAL_COLUMNS))})", (
            deal_id, offer["provider"], provider_key(offer["provider"]), offer.get("region", "海外"),
            offer["title"], offer.get("category", CAT_FREE_PLAN), offer.get("coupon_code"),
            offer["description"], offer.get("evidence") or offer["description"], sid,
            offer["provider"] + " 官网", url, offer.get("provider_url") or url, "official",
            status, note, risk, expires_at, offer.get("expiry_text"), now_s, now_s, now_s, 0, content_hash))
        add_event(conn, deal_id, "首次发现", "来源：" + offer["provider"] + " 官网", now_s)
        run_stats["new"] += 1
        return result

    old = dict(row)
    prev_status = old["status"]
    missing = int(old["missing_count"] or 0)
    if expired_by_date:
        status, note, risk = STATUS_EXPIRED, "已过有效期", None
        missing = 0
    elif verified:
        status, note, risk = (STATUS_CHECKOUT if prev_status == STATUS_CHECKOUT else STATUS_SOURCE), "官网页面已检测到相关表述", None
        missing = 0
    else:
        missing += 1
        if missing >= 2:
            status, note, risk = STATUS_EXPIRED, f"官网页面连续{missing}次未检测到原文", RISK_UNVERIFIED_OFFICIAL
        else:
            status, note, risk = STATUS_PENDING, "官网页面暂未检测到原文（第1次）", RISK_UNVERIFIED_OFFICIAL

    last_seen = now_s if verified else old["last_seen"]
    conn.execute("""UPDATE deals SET provider=?, region=?, title=?, category=?, coupon_code=?, description=?,
                    evidence=?, source_name=?, source_url=?, provider_url=?, status=?, status_note=?, risk_flag=?,
                    expires_at=?, expiry_text=?, last_seen=?, last_checked=?, missing_count=?, content_hash=? WHERE id=?""",
                 (offer["provider"], offer.get("region", "海外"), offer["title"], offer.get("category", CAT_FREE_PLAN),
                  offer.get("coupon_code"), offer["description"], offer.get("evidence") or offer["description"],
                  offer["provider"] + " 官网", url, offer.get("provider_url") or url, status, note, risk,
                  expires_at, offer.get("expiry_text"), last_seen, now_s, missing, content_hash, deal_id))
    if old["content_hash"] != content_hash:
        add_event(conn, deal_id, "信息更新", "官方优惠描述已更新", now_s)
    if status != prev_status:
        add_event(conn, deal_id, "状态变更", f"{prev_status} → {status}（{note}）", now_s)
        if status == STATUS_EXPIRED:
            run_stats["marked_expired"] += 1
    return result


# ---------------------------------------------------------------------------
# Expiry sweep, overrides, providers
# ---------------------------------------------------------------------------
def sweep_expired(conn, now_dt: datetime, run_stats: dict):
    now_s = iso(now_dt)
    today = now_dt.astimezone(CST).date().isoformat()
    rows = conn.execute("SELECT * FROM deals WHERE status != ? AND expires_at IS NOT NULL AND expires_at != '' AND expires_at < ?",
                        (STATUS_EXPIRED, today)).fetchall()
    for r in rows:
        conn.execute("UPDATE deals SET status=?, status_note=?, last_checked=? WHERE id=?",
                     (STATUS_EXPIRED, f"已过有效期（{r['expires_at']}）", now_s, r["id"]))
        add_event(conn, r["id"], "状态变更", f"{r['status']} → {STATUS_EXPIRED}（有效期至 {r['expires_at']}）", now_s)
        run_stats["marked_expired"] += 1


def apply_overrides(conn, now_dt: datetime):
    """Optional manual confirmations, e.g. {"<deal_id>": {"status": "结算页面确认", "note": "..."}}."""
    if not OVERRIDES_PATH.exists():
        return 0
    try:
        data = json.loads(OVERRIDES_PATH.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        print(f"[警告] overrides.json 解析失败: {exc}")
        return 0
    n = 0
    now_s = iso(now_dt)
    for deal_id, ov in (data or {}).items():
        if not isinstance(ov, dict):
            continue
        status = ov.get("status")
        if status not in (STATUS_PENDING, STATUS_SOURCE, STATUS_CHECKOUT, STATUS_EXPIRED):
            continue
        row = conn.execute("SELECT * FROM deals WHERE id=?", (deal_id,)).fetchone()
        if not row or row["status"] == status:
            continue
        conn.execute("UPDATE deals SET status=?, status_note=?, risk_flag=? WHERE id=?",
                     (status, (ov.get("note") or "人工确认")[:200], None if status == STATUS_CHECKOUT else row["risk_flag"], deal_id))
        add_event(conn, deal_id, "人工确认", f"{row['status']} → {status}：{(ov.get('note') or '')[:120]}", now_s)
        n += 1
    return n


def rebuild_providers(conn, now_dt: datetime):
    conn.execute("DELETE FROM providers")
    rows = conn.execute("""
      SELECT provider_key,
             MAX(provider) AS provider,
             MAX(region) AS region,
             COUNT(DISTINCT source_id) AS source_count,
             COUNT(*) AS deal_count,
             SUM(CASE WHEN status != '已过期' THEN 1 ELSE 0 END) AS active_count,
             SUM(CASE WHEN status != '已过期' AND coupon_code IS NOT NULL AND coupon_code != '' THEN 1 ELSE 0 END) AS coupon_count,
             MIN(first_seen) AS first_seen,
             MAX(last_seen) AS last_seen
      FROM deals GROUP BY provider_key ORDER BY active_count DESC, deal_count DESC
    """).fetchall()
    for r in rows:
        conn.execute("""INSERT INTO providers(provider_key, provider, region, source_count, deal_count, active_count,
                        coupon_count, first_seen, last_seen) VALUES (?,?,?,?,?,?,?,?,?)""",
                     (r["provider_key"], r["provider"], r["region"], r["source_count"], r["deal_count"],
                      r["active_count"], r["coupon_count"], r["first_seen"], r["last_seen"]))


# ---------------------------------------------------------------------------
# Export JSON for the web page
# ---------------------------------------------------------------------------
def next_run_cst(now_dt: datetime) -> str:
    now_utc = now_dt.astimezone(timezone.utc)
    for day_shift in (0, 1, 2):
        for h in SCHEDULE_HOURS:
            cand = (now_utc + timedelta(days=day_shift)).replace(hour=h, minute=SCHEDULE_MINUTE, second=0, microsecond=0)
            if cand > now_utc:
                return cand.astimezone(CST).isoformat(timespec="seconds")
    return ""


def export_json(conn, now_dt: datetime | None = None, run_meta: dict | None = None):
    now_dt = now_dt or now_utc()
    rows = [dict(r) for r in conn.execute("SELECT * FROM deals").fetchall()]
    events = {}
    for ev in conn.execute("SELECT deal_id, event, detail, at FROM deal_events ORDER BY at ASC, id ASC").fetchall():
        events.setdefault(ev["deal_id"], []).append({"event": ev["event"], "detail": ev["detail"], "at": ev["at"]})

    deals = []
    for r in rows:
        hist = events.get(r["id"], [])[-8:]
        item = {
            "id": r["id"], "provider": r["provider"], "region": r["region"], "title": r["title"],
            "category": r["category"], "coupon_code": r["coupon_code"], "description": r["description"],
            "evidence": r["evidence"], "source_id": r["source_id"], "source_name": r["source_name"],
            "source_url": r["source_url"], "provider_url": r["provider_url"],
            "trust_level": r["trust_level"], "status": r["status"], "status_note": r["status_note"],
            "risk_flag": r["risk_flag"], "expires_at": r["expires_at"], "expiry_text": r["expiry_text"],
            "first_seen": r["first_seen"], "last_seen": r["last_seen"], "last_checked": r["last_checked"],
            "history": hist,
        }
        if r["category"] == CAT_FREE_TRIAL:
            days = trial_duration_days(" ".join(str(x or "") for x in (r["title"], r["description"], r["evidence"])))
            if days is None or days < TRIAL_MIN_DAYS:
                continue  # 少于 7 天（或未标注时长）的试用不展示到网页，数据库仍保留历史记录
            item["trial_days"] = days
        deals.append(item)
    excluded_trials = sum(1 for r in rows if r["category"] == CAT_FREE_TRIAL) - sum(1 for d in deals if d["category"] == CAT_FREE_TRIAL)

    def sort_key(d):
        active = 0 if d["status"] != STATUS_EXPIRED else 1
        cat = CATEGORY_ORDER.index(d["category"]) if d["category"] in CATEGORY_ORDER else 9
        if active == 0:
            return (active, cat, "" if not d["expires_at"] else d["expires_at"], d["last_seen"])
        return (active, 0, "", d["last_seen"])

    active = sorted([d for d in deals if d["status"] != STATUS_EXPIRED], key=lambda d: (CATEGORY_ORDER.index(d["category"]) if d["category"] in CATEGORY_ORDER else 9, d["expires_at"] or "9999", d["last_seen"]))
    expired = sorted([d for d in deals if d["status"] == STATUS_EXPIRED], key=lambda d: d["last_seen"], reverse=True)
    deals = active + expired

    latest_checks = [dict(r) for r in conn.execute("""
        SELECT c.source_id, c.source_name, c.url, c.checked_at, c.ok, c.http_status, c.items_seen, c.items_new, c.error
        FROM source_checks c JOIN (SELECT source_id, MAX(id) AS mid FROM source_checks GROUP BY source_id) m
        ON c.id = m.mid ORDER BY c.ok ASC, c.source_name
    """).fetchall()]

    prov_rows = [dict(r) for r in conn.execute(
        "SELECT provider, region, source_count, deal_count, active_count, coupon_count, first_seen, last_seen FROM providers ORDER BY active_count DESC, deal_count DESC, provider")]

    # Re-aggregate provider stats from the exported (filtered) deals so dropped short trials are not counted.
    deal_cnt = Counter(d["provider"] for d in deals)
    active_cnt = Counter(d["provider"] for d in active)
    coupon_cnt = Counter(d["provider"] for d in active if d.get("coupon_code"))
    prov_rows = [p for p in prov_rows if deal_cnt.get(p["provider"], 0) > 0]
    for p in prov_rows:
        p["deal_count"] = deal_cnt.get(p["provider"], 0)
        p["active_count"] = active_cnt.get(p["provider"], 0)
        p["coupon_count"] = coupon_cnt.get(p["provider"], 0)
    prov_rows.sort(key=lambda p: (-p["active_count"], -p["deal_count"], p["provider"]))

    stats = {
        "providers": sum(1 for p in prov_rows if p["active_count"] > 0),
        "providers_all": len(prov_rows),
        "deals_total": len(deals),
        "deals_active": len(active),
        "deals_expired": len(expired),
        "free_trial": sum(1 for d in active if d["category"] == CAT_FREE_TRIAL),
        "free_trial_min_days": TRIAL_MIN_DAYS,
        "free_trial_filtered_out": excluded_trials,
        "free_plan": sum(1 for d in active if d["category"] == CAT_FREE_PLAN),
        "newbie": sum(1 for d in active if d["category"] == CAT_NEWBIE),
        "coupon_category": sum(1 for d in active if d["category"] == CAT_COUPON),
        "limited": sum(1 for d in active if d["category"] == CAT_LIMITED),
        "coupon_codes": sum(1 for d in active if d.get("coupon_code")),
        "coupon_codes_all": sum(1 for d in deals if d.get("coupon_code")),
        "by_status": {s: sum(1 for d in deals if d["status"] == s) for s in (STATUS_PENDING, STATUS_SOURCE, STATUS_CHECKOUT, STATUS_EXPIRED)},
        "by_region": {
            "国内": sum(1 for d in active if d["region"] == "国内"),
            "海外": sum(1 for d in active if d["region"] == "海外"),
        },
    }

    last_run = conn.execute("SELECT * FROM runs ORDER BY id DESC LIMIT 1").fetchone()
    payload = {
        "generated_at": iso(now_dt),
        "generated_at_cst": now_dt.astimezone(CST).isoformat(timespec="seconds"),
        "schedule": {"cron": SCHEDULE_CRON, "cron_timezone": "UTC", "next_run_cst": next_run_cst(now_dt)},
        "stats": stats,
        "sources": [{
            "id": c["source_id"], "name": c["source_name"], "url": c["url"],
            "last_checked": c["checked_at"], "ok": bool(c["ok"]), "http_status": c["http_status"],
            "items_seen": c["items_seen"], "error": c["error"],
        } for c in latest_checks],
        "providers": prov_rows,
        "deals": deals,
        "last_run": dict(last_run) if last_run else None,
    }
    JSON_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = JSON_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(JSON_PATH)
    return payload


# ---------------------------------------------------------------------------
# Run report (for GitHub Actions job summary / console)
# ---------------------------------------------------------------------------
def write_summary(payload: dict, results: list):
    stats = payload["stats"]
    sched = payload["schedule"]
    lines = [
        "## Airport Deal Monitor 运行摘要",
        "",
        f"- 生成时间：{payload['generated_at_cst']} (UTC+8)",
        f"- 下次自动更新：{sched['next_run_cst']} (UTC+8，cron `{sched['cron']}` UTC，GitHub 定时任务可能有延迟)",
        f"- 服务商：{stats['providers']} 家　有效优惠：{stats['deals_active']} 条（历史已过期：{stats['deals_expired']} 条）",
        f"- 免费试用：{stats['free_trial']}（仅保留明确标注 ≥{stats.get('free_trial_min_days', 7)} 天的试用，已筛掉 {stats.get('free_trial_filtered_out', 0)} 条短试用/未标时长试用）　免费套餐：{stats['free_plan']}　新人福利：{stats['newbie']}　优惠码/折扣：{stats['coupon_category']}　含优惠码：{stats['coupon_codes']}",
        f"- 状态分布：待验证 {stats['by_status'].get(STATUS_PENDING, 0)}　来源页面确认 {stats['by_status'].get(STATUS_SOURCE, 0)}　结算页面确认 {stats['by_status'].get(STATUS_CHECKOUT, 0)}　已过期 {stats['by_status'].get(STATUS_EXPIRED, 0)}",
        "",
        "| 来源 | 状态 | 解析条数 | 新增 | 检查时间(UTC) | 备注 |",
        "|---|---|---|---|---|---|",
    ]
    for r in results:
        src = next((s for s in payload["sources"] if s["id"] == r["id"]), {})
        lines.append(f"| {src.get('name', r['id'])} | {'成功' if r['ok'] else '失败'} | {r.get('items_seen', 0)} | {r.get('items_new', 0)} | {r['checked_at']} | {r.get('error') or ''} |")
    summary = "\n".join(lines)
    print("\n" + summary)
    gh_summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if gh_summary:
        try:
            with open(gh_summary, "a", encoding="utf-8") as fh:
                fh.write(summary + "\n")
        except Exception:  # noqa: BLE001
            pass


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def run():
    started = now_utc()
    config = json.loads(SOURCES_PATH.read_text(encoding="utf-8"))
    official_cfg = {"offers": []}
    if OFFICIAL_PATH.exists():
        official_cfg = json.loads(OFFICIAL_PATH.read_text(encoding="utf-8"))

    conn = db()
    cur = conn.execute("INSERT INTO runs(started_at) VALUES (?)", (iso(started),))
    run_id = cur.lastrowid
    conn.commit()

    run_stats = {"new": 0, "marked_expired": 0}
    results = []

    sources = [s for s in config.get("sources", []) if s.get("enabled", True)]
    offers = [o for o in official_cfg.get("offers", []) if o.get("enabled", True)]

    for source in sources:
        res = process_source(conn, source, run_id, now_utc(), run_stats)
        results.append(res)
        conn.commit()

    for offer in offers:
        res = process_official_offer(conn, offer, now_utc(), run_stats)
        results.append(res)
        conn.commit()

    apply_overrides(conn, now_utc())
    sweep_expired(conn, now_utc(), run_stats)
    rebuild_providers(conn, now_utc())
    conn.commit()

    finished = now_utc()
    ok_count = sum(1 for r in results if r["ok"])
    err_count = len(results) - ok_count
    total = conn.execute("SELECT COUNT(*) AS c FROM deals").fetchone()["c"]
    active = conn.execute("SELECT COUNT(*) AS c FROM deals WHERE status != ?", (STATUS_EXPIRED,)).fetchone()["c"]
    conn.execute("""UPDATE runs SET finished_at=?, ok=?, sources_total=?, sources_ok=?, sources_error=?,
                    deals_total=?, deals_active=?, deals_new=?, marked_expired=? WHERE id=?""",
                 (iso(finished), 1 if err_count == 0 else 0, len(results), ok_count, err_count,
                  total, active, run_stats["new"], run_stats["marked_expired"], run_id))
    conn.commit()

    payload = export_json(conn, finished)
    write_summary(payload, results)
    conn.close()
    print(f"\n完成：来源 {len(results)} 个（成功 {ok_count}，失败 {err_count}），优惠总数 {total}（有效 {active}），本轮新增 {run_stats['new']}，标记过期 {run_stats['marked_expired']}。")
    return 0


if __name__ == "__main__":
    sys.exit(run())
