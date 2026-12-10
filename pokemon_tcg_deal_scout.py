"""
Pokemon Deal Scout v2 (eBay.de, laeuft einmal pro Aufruf, z. B. via GitHub Actions)

Sucht neue Angebote ueber die offizielle eBay-Browse-API, berechnet den
Gesamtpreis (Preis + Versand), vergleicht ihn mit einem Marktpreis und meldet
nur echte Schnaeppchen per Telegram (mit Bild, falls vorhanden).

Marktpreis = deine feste Referenz (market_price_eur) oder, wenn keine
angegeben ist, der Median der aktuellen Angebote derselben Suche. Das sind
Angebotspreise, keine Verkaufspreise: immer kurz selbst gegenpruefen.
Kein Auto-Kauf, keine Umgehung von Schutzmassnahmen.
"""

import os
import re
import json
import time
import base64
import statistics
from pathlib import Path
from urllib.parse import urlencode

import requests

BASE_DIR = Path(__file__).resolve().parent
CONFIG_FILE = BASE_DIR / "watchlist.json"
SEEN_FILE = BASE_DIR / "seen_items.json"

EBAY_CLIENT_ID = os.getenv("EBAY_CLIENT_ID", "")
EBAY_CLIENT_SECRET = os.getenv("EBAY_CLIENT_SECRET", "")
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")

MARKETPLACE_ID = "EBAY_DE"

# Diese Woerter im Titel -> Angebot wird ignoriert (Fakes, leere Verpackungen ...)
HARD_EXCLUDE = [
    "leer", "leere", "empty", "proxy", "proxies", "fake", "custom",
    "nachbau", "replica", "replika", "nur karton", "nur box",
    "ohne booster", "ohne inhalt", "ohne karten", "bastelset",
]
# Diese Woerter -> Angebot wird gemeldet, aber mit Warnung
WARN_WORDS = [
    "folienriss", "riss", "risse", "beschaedigt", "beschädigt", "delle",
    "dellen", "defekt", "geoeffnet", "geöffnet", "opened",
]

DEFAULT_CONFIG = {
    "max_results_per_search": 100,
    "max_alerts_per_run": 15,
    "min_seller_feedback_percent": 95.0,
    "min_seller_feedback_score": 5,
    "min_listings_for_auto_market": 5,
    "suspicious_saving_percent": 55.0,
    "price_drop_realert_percent": 10.0,
    "default_exclude": [
        "englisch", "english", "japanisch", "japanese",
        "koreanisch", "korean", "chinesisch", "chinese",
    ],
    "categories": {
        "ttb": {"label": "Top-Trainer-Box", "min_saving_percent": 12.0, "priority": 1},
        "upc": {"label": "Ultra-Premium-Kollektion", "min_saving_percent": 10.0, "priority": 1},
        "other": {"label": "Pokémon-Produkt", "min_saving_percent": 20.0, "priority": 2},
    },
    "searches": [
        {
            "name": "TTB Prismatische Entwicklungen",
            "query": "Pokemon Top Trainer Box Prismatische Entwicklungen",
            "category": "ttb",
            "market_price_eur": 90.0,
            "must_include_all": ["prismatisch"],
            "must_include_any": ["top trainer", "top-trainer", "ttb"],
        },
        {
            "name": "UPC Ergebene Helden",
            "query": "Pokemon Ultra Premium Kollektion Ergebene Helden",
            "category": "upc",
            "must_include_all": ["helden"],
            "must_include_any": ["ultra premium", "ultra-premium", "upc"],
        },
        {
            "name": "TTB 30 Jahre",
            "query": "Pokemon Top Trainer Box 30 Jahre",
            "category": "ttb",
            "must_include_all": ["30"],
            "must_include_any": ["top trainer", "top-trainer", "ttb"],
        },
        {
            "name": "Booster Bundle Prismatische Entwicklungen",
            "query": "Pokemon Booster Bundle Prismatische Entwicklungen",
            "category": "other",
            "must_include_all": ["prismatisch"],
            "must_include_any": ["booster bundle", "booster-bundle", "bundle"],
        },
    ],
}


# ---------------------------------------------------------------- Helfer

def norm(text):
    return " ".join(str(text).lower().split())


def has_word(text, word):
    return re.search(r"(?<!\w)" + re.escape(norm(word)) + r"(?!\w)", text) is not None


def load_json(path, fallback):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return fallback


def save_json(path, data):
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")


def ensure_files():
    if not CONFIG_FILE.exists():
        save_json(CONFIG_FILE, DEFAULT_CONFIG)
        print(f"Standard-Konfiguration angelegt: {CONFIG_FILE}")
    if not SEEN_FILE.exists():
        save_json(SEEN_FILE, {})


def load_config():
    """Eigene watchlist.json ueberschreibt nur, was sie selbst enthaelt."""
    config = json.loads(json.dumps(DEFAULT_CONFIG))
    user = load_json(CONFIG_FILE, {})
    for key, value in user.items():
        if key == "categories" and isinstance(value, dict):
            config["categories"].update(value)
        else:
            config[key] = value
    return config


def load_seen():
    """Gesehene Artikel als {id: letzter Gesamtpreis}. Alte Listen werden uebernommen."""
    raw = load_json(SEEN_FILE, {})
    if isinstance(raw, list):
        return {str(item_id): None for item_id in raw}
    return raw if isinstance(raw, dict) else {}


# ---------------------------------------------------------------- eBay

def ebay_access_token():
    if not EBAY_CLIENT_ID or not EBAY_CLIENT_SECRET:
        raise RuntimeError("EBAY_CLIENT_ID und EBAY_CLIENT_SECRET fehlen.")
    basic = base64.b64encode(
        f"{EBAY_CLIENT_ID}:{EBAY_CLIENT_SECRET}".encode()
    ).decode()
    response = requests.post(
        "https://api.ebay.com/identity/v1/oauth2/token",
        headers={
            "Authorization": f"Basic {basic}",
            "Content-Type": "application/x-www-form-urlencoded",
        },
        data={
            "grant_type": "client_credentials",
            "scope": "https://api.ebay.com/oauth/api_scope",
        },
        timeout=20,
    )
    response.raise_for_status()
    return response.json()["access_token"]


def api_get(url, headers, tries=3):
    response = None
    for attempt in range(tries):
        response = requests.get(url, headers=headers, timeout=25)
        if response.status_code in (429, 500, 502, 503, 504) and attempt < tries - 1:
            time.sleep(2 * (attempt + 1))
            continue
        break
    return response


def search_ebay(token, rule, limit):
    headers = {
        "Authorization": f"Bearer {token}",
        "X-EBAY-C-MARKETPLACE-ID": MARKETPLACE_ID,
        "Accept": "application/json",
    }
    filters = ["buyingOptions:{FIXED_PRICE|BEST_OFFER}"]
    if rule.get("condition", "NEW") == "NEW":
        filters.append("conditions:{NEW}")

    def build(use_filter):
        params = {"q": rule["query"], "limit": min(int(limit), 200), "sort": "newlyListed"}
        if use_filter:
            params["filter"] = ",".join(filters)
        return "https://api.ebay.com/buy/browse/v1/item_summary/search?" + urlencode(params)

    response = api_get(build(True), headers)
    if response.status_code == 400:
        print("  Hinweis: Filter abgelehnt, suche ohne Filter weiter.")
        response = api_get(build(False), headers)
    response.raise_for_status()
    return response.json().get("itemSummaries", [])


# ---------------------------------------------------------------- Bewertung

def clean_item(item, rule, config):
    title = item.get("title") or ""
    text = norm(title)

    price_info = item.get("price") or {}
    if price_info.get("currency", "EUR") != "EUR":
        return None
    try:
        price = float(price_info.get("value", 0) or 0)
    except (TypeError, ValueError):
        return None
    if price <= 0:
        return None

    excludes = list(HARD_EXCLUDE) + [norm(x) for x in rule.get("exclude", [])]
    if rule.get("use_default_exclude", True):
        excludes += config.get("default_exclude", [])
    if any(has_word(text, w) for w in excludes):
        return None
    if any(norm(w) not in text for w in rule.get("must_include_all", [])):
        return None
    any_list = rule.get("must_include_any", [])
    if any_list and not any(norm(w) in text for w in any_list):
        return None

    condition = item.get("condition") or ""
    if rule.get("condition", "NEW") == "NEW" and "gebraucht" in norm(condition):
        return None

    costs = []
    for option in item.get("shippingOptions") or []:
        value = (option.get("shippingCost") or {}).get("value")
        if value is not None:
            try:
                costs.append(float(value))
            except (TypeError, ValueError):
                pass
    shipping_known = bool(costs)
    shipping = min(costs) if costs else 0.0

    seller = item.get("seller") or {}
    try:
        fb_percent = float(seller["feedbackPercentage"])
    except (KeyError, TypeError, ValueError):
        fb_percent = None
    try:
        fb_score = int(seller["feedbackScore"])
    except (KeyError, TypeError, ValueError):
        fb_score = None
    if fb_percent is not None and fb_percent < config["min_seller_feedback_percent"]:
        return None

    warnings = []
    if fb_score is not None and fb_score < config["min_seller_feedback_score"]:
        warnings.append("Verkäufer mit sehr wenigen Bewertungen")
    if not shipping_known:
        warnings.append("Versandkosten unklar, Gesamtpreis kann höher sein")
    if any(has_word(text, w) for w in WARN_WORDS):
        warnings.append("Zustand prüfen (Hinweis auf Schaden im Titel)")

    return {
        "id": item.get("itemId"),
        "title": title,
        "link": item.get("itemWebUrl", ""),
        "image": (item.get("image") or {}).get("imageUrl"),
        "price": price,
        "shipping": shipping,
        "total": round(price + shipping, 2),
        "seller": seller.get("username", "unbekannt"),
        "fb_percent": fb_percent,
        "fb_score": fb_score,
        "condition": condition or "k. A.",
        "warnings": warnings,
    }


def market_price(rule, candidates, config):
    fixed = rule.get("market_price_eur")
    if fixed:
        return float(fixed), "deine Referenz"
    totals = [c["total"] for c in candidates]
    if len(totals) >= config["min_listings_for_auto_market"]:
        return statistics.median(totals), f"Median von {len(totals)} aktuellen Angeboten"
    return None, None


def evaluate(cand, rule, config, market, market_source, dropped):
    if not market or market <= 0:
        return None
    category = config["categories"].get(rule.get("category", "other"), config["categories"]["other"])
    saving = market - cand["total"]
    percent = saving / market * 100
    if percent < float(category["min_saving_percent"]):
        return None
    max_total = rule.get("max_total_eur")
    if max_total and cand["total"] > float(max_total):
        return None

    warnings = list(cand["warnings"])
    suspicious = percent >= float(config["suspicious_saving_percent"])
    if suspicious:
        warnings.append("Auffällig günstig: Preisfehler oder Fake möglich, Verkäufer genau prüfen")

    if percent >= 30:
        verdict = "🔥🔥 Top-Deal"
    elif percent >= 20:
        verdict = "🔥 Sehr gutes Angebot"
    else:
        verdict = "👍 Gutes Angebot"

    return {
        **cand,
        "rule_name": rule["name"],
        "category_label": category["label"],
        "priority": int(category.get("priority", 2)),
        "market": market,
        "market_source": market_source,
        "saving": saving,
        "percent": percent,
        "verdict": verdict,
        "warnings": warnings,
        "price_drop": dropped,
    }


def build_message(deal):
    lines = [f"{deal['verdict']} | {deal['category_label']}"]
    if deal["price_drop"]:
        lines.append("📉 Preis wurde gesenkt")
    lines += [
        deal["title"],
        "",
        f"Preis: {deal['price']:.2f} EUR",
        f"Versand: {deal['shipping']:.2f} EUR",
        f"Gesamtpreis: {deal['total']:.2f} EUR",
        f"Marktpreis: {deal['market']:.2f} EUR ({deal['market_source']})",
        f"Ersparnis: {deal['saving']:.2f} EUR ({deal['percent']:.0f} %)",
        "",
        f"Anbieter: {deal['seller']}"
        + (f" ({deal['fb_percent']:.1f} % positiv)" if deal["fb_percent"] is not None else ""),
        f"Zustand: {deal['condition']}",
    ]
    for warning in deal["warnings"]:
        lines.append(f"⚠️ {warning}")
    lines += ["", deal["link"]]
    return "\n".join(lines)


def send_alert(message, image_url=None):
    print("\n" + message + "\n")
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return
    base = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}"
    try:
        if image_url:
            response = requests.post(
                f"{base}/sendPhoto",
                data={"chat_id": TELEGRAM_CHAT_ID, "photo": image_url, "caption": message[:1000]},
                timeout=20,
            )
            if response.ok:
                return
        requests.post(
            f"{base}/sendMessage",
            data={"chat_id": TELEGRAM_CHAT_ID, "text": message[:4000]},
            timeout=15,
        ).raise_for_status()
    except requests.RequestException as exc:
        print(f"Telegram-Fehler: {exc}")


# ---------------------------------------------------------------- Hauptprogramm

def main():
    ensure_files()
    config = load_config()
    seen = load_seen()
    token = ebay_access_token()

    deals = []
    errors = 0

    for rule in config["searches"]:
        print(f"Suche: {rule['name']} ...")
        try:
            items = search_ebay(token, rule, config["max_results_per_search"])
        except requests.RequestException as exc:
            errors += 1
            print(f"  Fehler bei dieser Suche: {exc}")
            continue

        candidates = [c for c in (clean_item(i, rule, config) for i in items) if c and c["id"]]
        market, source = market_price(rule, candidates, config)

        for cand in candidates:
            previous = seen.get(cand["id"], "neu")
            dropped = False
            if previous != "neu":
                drop_limit = float(config["price_drop_realert_percent"])
                if previous is None or cand["total"] > previous * (1 - drop_limit / 100):
                    if previous is None:
                        seen[cand["id"]] = cand["total"]
                    continue
                dropped = True

            deal = evaluate(cand, rule, config, market, source, dropped)
            if deal is None:
                seen[cand["id"]] = cand["total"]
            else:
                deals.append(deal)

    deals.sort(key=lambda d: (d["priority"], -d["percent"]))
    sent = deals[: int(config["max_alerts_per_run"])]
    for deal in sent:
        send_alert(build_message(deal), deal["image"])
        seen[deal["id"]] = deal["total"]

    # Nicht gesendete Deals bleiben ungesehen und kommen im naechsten Lauf dran.
    while len(seen) > 10000:
        seen.pop(next(iter(seen)))
    save_json(SEEN_FILE, seen)

    print(f"Durchlauf beendet: {len(sent)} Meldungen, {errors} Fehler.")
    if errors and errors == len(config["searches"]):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
