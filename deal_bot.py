#!/usr/bin/env python3
"""
eBay -> Discord deal alert bot for used football gear.

Polls eBay's official Browse API for each search in config.toml,
filters out junk, and posts new matches to a Discord channel via webhook.

Secrets come from environment variables (never put them in config.toml):
  EBAY_CLIENT_ID, EBAY_CLIENT_SECRET, DISCORD_WEBHOOK_URL

Usage:
  python deal_bot.py            # run forever, checking every N minutes
  python deal_bot.py --once     # one pass, then exit (for cron / GitHub Actions)
  python deal_bot.py --test     # send a test message to Discord and exit
"""

import argparse
import base64
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import requests

try:
    import tomllib  # Python 3.11+
except ModuleNotFoundError:  # pragma: no cover
    import tomli as tomllib  # pip install tomli on Python 3.10 and older

HERE = Path(__file__).resolve().parent
TOKEN_URL = "https://api.ebay.com/identity/v1/oauth2/token"
SEARCH_URL = "https://api.ebay.com/buy/browse/v1/item_summary/search"
SCOPE = "https://api.ebay.com/oauth/api_scope"
MAX_SEEN = 20000  # cap on remembered listing IDs so the file never grows forever


# ---------------------------------------------------------------- helpers

def log(msg):
    print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


def load_config(path):
    with open(path, "rb") as f:
        return tomllib.load(f)


def load_seen(path):
    """Returns (ids, seeded_search_names). Each search gets one silent first run
    the first time it appears, so adding a search never floods Discord."""
    if not path.exists():
        return [], set()
    try:
        data = json.loads(path.read_text())
    except (json.JSONDecodeError, OSError):
        return [], set()
    if isinstance(data, list):  # old format: re-seed every search once, quietly
        return data, set()
    return data.get("ids", []), set(data.get("seeded", []))


def save_seen(path, seen, seeded):
    path.write_text(json.dumps({"ids": seen[-MAX_SEEN:], "seeded": sorted(seeded)}))


def webhook_for(search, default):
    """A search with channel = "cleats" posts to the DISCORD_WEBHOOK_CLEATS secret.
    If that secret isn't set, it falls back to the main DISCORD_WEBHOOK_URL."""
    ch = str(search if isinstance(search, str) else search.get("channel", "")).strip()
    if ch:
        key = f"DISCORD_WEBHOOK_{ch.upper()}"
        url = os.environ.get(key, "").strip() or _all_secrets().get(key, "").strip()
        if url:
            return url
    return default


def _all_secrets():
    """GitHub can pass every repo secret as one JSON blob (ALL_SECRETS), so a new
    channel only needs a new secret, not a workflow edit."""
    try:
        return json.loads(os.environ.get("ALL_SECRETS", "") or "{}")
    except json.JSONDecodeError:
        return {}


def env(name):
    val = os.environ.get(name, "").strip()
    if not val:
        sys.exit(f"Missing environment variable {name}. See README.md.")
    return val


# ---------------------------------------------------------------- eBay

class Ebay:
    def __init__(self, client_id, client_secret):
        self.client_id = client_id
        self.client_secret = client_secret
        self.token = None
        self.token_expires = 0

    def _get_token(self):
        if self.token and time.time() < self.token_expires - 60:
            return self.token
        creds = base64.b64encode(f"{self.client_id}:{self.client_secret}".encode()).decode()
        r = requests.post(
            TOKEN_URL,
            headers={
                "Authorization": f"Basic {creds}",
                "Content-Type": "application/x-www-form-urlencoded",
            },
            data={"grant_type": "client_credentials", "scope": SCOPE},
            timeout=30,
        )
        r.raise_for_status()
        data = r.json()
        self.token = data["access_token"]
        self.token_expires = time.time() + int(data.get("expires_in", 7200))
        return self.token

    def search(self, search, defaults):
        filters = []
        max_price = search.get("max_price", defaults.get("max_price"))
        if search.get("resale_by_keyword") or search.get("resale"):
            mc = math_cfg(search, defaults)
            top = max([*(search.get("resale_by_keyword") or {}).values(), search.get("resale", 0)])
            _, max_buy, _ = profit_numbers(0, float(top), mc)
            max_price = max(int(max_buy * mc.get("offer_stretch", 1.25)) + 1, 1)
        if max_price:
            filters.append(f"price:[..{max_price}],priceCurrency:USD")
        conditions = search.get("conditions", defaults.get("conditions", ["USED"]))
        if conditions:
            filters.append("conditions:{" + "|".join(conditions) + "}")
        buying = search.get("buying_options", defaults.get("buying_options"))
        if buying:
            filters.append("buyingOptions:{" + "|".join(buying) + "}")

        params = {
            "q": search["query"],
            "sort": "newlyListed",
            "limit": str(defaults.get("results_per_search", 50)),
        }
        if filters:
            params["filter"] = ",".join(filters)
        if search.get("category_ids"):
            params["category_ids"] = ",".join(str(c) for c in search["category_ids"])

        r = requests.get(
            SEARCH_URL,
            headers={
                "Authorization": f"Bearer {self._get_token()}",
                "X-EBAY-C-MARKETPLACE-ID": "EBAY_US",
            },
            params=params,
            timeout=30,
        )
        if r.status_code == 401:  # token expired early: refresh once
            self.token = None
            return self.search(search, defaults)
        r.raise_for_status()
        return r.json().get("itemSummaries", [])


# ---------------------------------------------------------------- filtering

def shipping_cost(item):
    opts = item.get("shippingOptions") or []
    costs = []
    for o in opts:
        try:
            costs.append(float(o["shippingCost"]["value"]))
        except (KeyError, TypeError, ValueError):
            pass
    return min(costs) if costs else None


def item_price(item):
    try:
        return float(item["price"]["value"])
    except (KeyError, TypeError, ValueError):
        # auctions sometimes only carry currentBidPrice
        try:
            return float(item["currentBidPrice"]["value"])
        except (KeyError, TypeError, ValueError):
            return None


def resale_for(title_low, search):
    """Colorway-based resale estimate: the first keyword found in the title wins."""
    table = search.get("resale_by_keyword") or {}
    for kw, value in table.items():
        if has_word(title_low, kw):
            return float(value), kw
    if search.get("resale"):
        return float(search["resale"]), None
    return None, None


def says_no_box(title_low, defaults):
    words = defaults.get("no_box_words", [])
    return any(has_word(title_low, w) for w in words)


def scored_resale(title_low, search, defaults):
    """Resale estimate, lowered when the title says there's no box."""
    resale, kw = resale_for(title_low, search)
    no_box = says_no_box(title_low, defaults)
    if resale is not None and no_box:
        resale -= float(defaults.get("no_box_discount", 30))
    return resale, kw, no_box


MATH_KEYS = ("fee_rate", "tax_rate", "supplies", "min_profit", "offer_stretch")


def math_cfg(search, defaults):
    """Defaults, with any profit-math setting a search overrides (e.g. min_profit)."""
    cfg = dict(defaults)
    cfg.update({k: search[k] for k in MATH_KEYS if k in search})
    return cfg


def seller_ok(item, search, defaults):
    """Skip sellers below the feedback bar (fewer fakes on wide sneaker searches)."""
    min_pct = search.get("min_seller_pct", defaults.get("min_seller_pct"))
    min_cnt = search.get("min_seller_count", defaults.get("min_seller_count"))
    if not min_pct and not min_cnt:
        return True
    seller = item.get("seller") or {}
    try:
        pct = float(seller.get("feedbackPercentage", 0))
        cnt = int(seller.get("feedbackScore", 0))
    except (TypeError, ValueError):
        return False
    return (not min_pct or pct >= float(min_pct)) and (not min_cnt or cnt >= int(min_cnt))


def profit_numbers(total, resale, defaults):
    fee = defaults.get("fee_rate", 0.136)
    tax = defaults.get("tax_rate", 0.07)
    supplies = defaults.get("supplies", 10)
    min_profit = defaults.get("min_profit", 35)
    est_profit = resale * (1 - fee) - supplies - total * (1 + tax)
    max_buy = (resale * (1 - fee) - supplies - min_profit) / (1 + tax)  # price + shipping
    return est_profit, max_buy, min_profit


def is_best_offer(item):
    return "BEST_OFFER" in (item.get("buyingOptions") or [])


def has_word(text, phrase):
    """Whole-word match, so 'gs' doesn't match 'wings' and 'kids' doesn't match 'kidskin'."""
    return re.search(rf"(?<![a-z0-9]){re.escape(phrase.lower())}(?![a-z0-9])", text) is not None


def size_in_title(title, sizes):
    """True if any wanted size (e.g. 10.5) appears as a standalone number in the title."""
    for s in sizes:
        s = str(s)
        if re.search(rf"(?<![\d.]){re.escape(s)}(?![\d])", title):
            return True
    return False


def passes(item, search, defaults):
    title = item.get("title", "")
    low = title.lower()

    exclude = defaults.get("exclude_words", []) + search.get("exclude_words", [])
    if any(has_word(low, w) for w in exclude):
        return False, "excluded word"

    # Parts-only listings (e.g. "Face Mask" alone) are skipped, but a full item
    # listed "with face mask" / "w/ facemask" is kept.
    parts = defaults.get("parts_words", []) + search.get("parts_words", [])
    if parts and any(has_word(low, w) for w in parts):
        keep = search.get("keep_if_words", defaults.get("keep_if_words", []))
        if not any(k.lower() in low for k in keep):
            return False, "parts only"

    must = search.get("must_include_any", [])
    if must and not any(has_word(low, w) for w in must):
        return False, "missing required word"

    price = item_price(item)
    if price is None:
        return False, "no price"
    ship = shipping_cost(item)
    total = price + (ship or 0)

    if search.get("resale_by_keyword") or search.get("resale"):
        mc = math_cfg(search, defaults)
        if not seller_ok(item, search, defaults):
            return False, "seller feedback too low"
        resale, _kw, _nb = scored_resale(low, search, defaults)
        if resale is None:
            return False, "colorway not on list"
        est_profit, max_buy, min_profit = profit_numbers(total, resale, mc)
        if est_profit < min_profit:
            # A Best Offer listing a bit over target is still worth an offer.
            stretch = mc.get("offer_stretch", 1.25)
            if not (is_best_offer(item) and total <= max_buy * stretch):
                return False, "profit too low"
        sizes = search.get("sizes", defaults.get("sizes", []))
        if sizes and search.get("check_sizes", True) and not size_in_title(title, sizes):
            return False, "size not in title"
        return True, ""

    max_total = search.get("max_total", defaults.get("max_total"))
    # Listings that take offers get a higher ceiling, since you can talk them down.
    if is_best_offer(item):
        max_total = search.get("max_total_offer", defaults.get("max_total_offer", max_total))
    if max_total and total > max_total:
        return False, "over max total"

    sizes = search.get("sizes", defaults.get("sizes", []))
    if sizes and search.get("check_sizes", True) and not size_in_title(title, sizes):
        return False, "size not in title"

    return True, ""


# ---------------------------------------------------------------- Discord

def post_discord(webhook, item, search_name, target=None, search=None, defaults=None):
    price = item_price(item)
    ship = shipping_cost(item)
    ship_txt = "Free" if ship == 0 else (f"${ship:.2f}" if ship is not None else "See listing")
    total_txt = f"${price + (ship or 0):.2f}" if price is not None else "?"
    bid = "AUCTION" in (item.get("buyingOptions") or [])

    fields = [
        {"name": "Price", "value": f"${price:.2f}" + (" (current bid)" if bid else ""), "inline": True},
        {"name": "Shipping", "value": ship_txt, "inline": True},
        {"name": "Total", "value": total_txt, "inline": True},
        {"name": "Condition", "value": item.get("condition", "?"), "inline": True},
        {"name": "Search", "value": search_name, "inline": True},
    ]
    if search and (search.get("resale_by_keyword") or search.get("resale")):
        resale, kw, no_box = scored_resale(item.get("title", "").lower(), search, defaults or {})
        total = (price or 0) + (ship or 0)
        est_profit, max_buy, _ = profit_numbers(total, resale, math_cfg(search, defaults or {}))
        target = max_buy
        fields.append({"name": "Est. resale", "value": f"${resale:.0f}" + (f" ({kw})" if kw else ""), "inline": True})
        cut = float((defaults or {}).get("no_box_discount", 30))
        fields.append({"name": "Box", "value": (f"⚠️ NO BOX per title (resale lowered ${cut:.0f})" if no_box
                                                else "Not mentioned: check the photos"), "inline": False})
        fields.append({"name": "Est. profit at this price", "value": f"${est_profit:.0f}", "inline": True})
    if is_best_offer(item):
        fields.append({"name": "Best Offer", "value": "Yes" + (f" · aim for ≤ ${target:.0f} total" if target else ""), "inline": True})
    seller = item.get("seller") or {}
    if seller.get("feedbackPercentage"):
        fields.append({
            "name": "Seller",
            "value": f"{seller.get('feedbackPercentage')}% ({seller.get('feedbackScore', '?')})",
            "inline": True,
        })

    embed = {
        "title": item.get("title", "eBay listing")[:256],
        "url": item.get("itemWebUrl"),
        "color": 0xE53238,
        "fields": fields,
        "footer": {"text": "eBay deal bot"},
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    img = (item.get("image") or {}).get("imageUrl")
    if img:
        embed["thumbnail"] = {"url": img}

    _send(webhook, {"embeds": [embed]})


def _send(webhook, payload):
    for _ in range(3):
        r = requests.post(webhook, json=payload, timeout=30)
        if r.status_code == 429:  # Discord rate limit
            wait = float(r.json().get("retry_after", 2))
            time.sleep(wait + 0.5)
            continue
        r.raise_for_status()
        time.sleep(1.2)  # stay well under Discord's limits
        return
    log("Discord kept rate-limiting; skipped one alert.")


# ---------------------------------------------------------------- main loop

def run_pass(cfg, ebay, webhook, seen_path):
    defaults = cfg.get("defaults", {})
    searches = [s for s in cfg.get("search", []) if s.get("enabled", True)]
    seen, seeded = load_seen(seen_path)
    seen_set = set(seen)
    sent = 0
    quiet = defaults.get("quiet_first_run", True)
    newly_seeded = []

    for s in searches:
        name = s.get("name", s["query"])
        hook = webhook_for(s, webhook)
        try:
            items = ebay.search(s, defaults)
        except requests.RequestException as e:
            log(f"Search '{name}' failed: {e}")
            continue

        first_time = quiet and name not in seeded
        if first_time:
            newly_seeded.append(name)
        for item in items:
            iid = item.get("itemId")
            if not iid or iid in seen_set:
                continue
            seen.append(iid)
            seen_set.add(iid)
            if first_time:
                continue  # new search: remember what's already listed, don't alert
            ok, _why = passes(item, s, defaults)
            if ok:
                dest = hook
                rp = s.get("repaint_words", [])
                if rp and any(has_word(item.get("title", "").lower(), w) for w in rp):
                    dest = webhook_for(s.get("repaint_channel", "repaints"), hook)
                try:
                    post_discord(dest, item, name, s.get("max_total", defaults.get("max_total")), s, defaults)
                    sent += 1
                except requests.RequestException as e:
                    log(f"Discord post failed: {e}")
        time.sleep(1)  # be polite between searches

    seeded.update(newly_seeded)
    save_seen(seen_path, seen, seeded)
    if newly_seeded:
        log(f"New searches seeded quietly (no alerts): {', '.join(newly_seeded)}")
    log(f"Checked {len(searches)} searches, sent {sent} alerts.")


def main():
    ap = argparse.ArgumentParser(description="eBay -> Discord deal alerts")
    ap.add_argument("--config", default=str(HERE / "config.toml"))
    ap.add_argument("--seen", default=str(HERE / "seen.json"))
    ap.add_argument("--once", action="store_true", help="run one pass and exit")
    ap.add_argument("--test", action="store_true", help="send a test Discord message and exit")
    args = ap.parse_args()

    webhook = env("DISCORD_WEBHOOK_URL")
    if args.test:
        _send(webhook, {"content": "✅ Deal bot is connected. Alerts will show up here."})
        log("Test message sent.")
        return

    cfg = load_config(args.config)
    ebay = Ebay(env("EBAY_CLIENT_ID"), env("EBAY_CLIENT_SECRET"))
    seen_path = Path(args.seen)
    interval = int(cfg.get("defaults", {}).get("check_every_minutes", 5))

    while True:
        try:
            run_pass(cfg, ebay, webhook, seen_path)
        except Exception as e:  # keep the bot alive no matter what
            log(f"Unexpected error: {e}")
        if args.once:
            break
        time.sleep(interval * 60)
        cfg = load_config(args.config)  # pick up config edits without restarting


if __name__ == "__main__":
    main()
