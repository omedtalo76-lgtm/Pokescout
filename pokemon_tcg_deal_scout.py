"""Pokemon Deal Scout v3.

Searches eBay.de via the official Browse API. Conservative product validation is
intentional: uncertain listings are skipped rather than advertised as deals.
No automatic purchasing and no bypassing of platform protections.
"""

import base64
import json
import os
import re
import statistics
import time
from pathlib import Path
from urllib.parse import quote, urlencode

import requests

BASE_DIR = Path(__file__).resolve().parent
CONFIG_FILE = BASE_DIR / "watchlist.json"
SEEN_FILE = BASE_DIR / "seen_items.json"
EBAY_CLIENT_ID = os.getenv("EBAY_CLIENT_ID", "")
EBAY_CLIENT_SECRET = os.getenv("EBAY_CLIENT_SECRET", "")
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")
MARKETPLACE_ID = "EBAY_DE"
API_ROOT = "https://api.ebay.com/buy/browse/v1"

# Any of these strongly suggests that the listing is not the sealed product itself.
ACCESSORY_TERMS = [
    "acryl", "acrylic", "acryl-case", "acryl case", "case only", "display case",
    "schutz case", "schutzcase", "schutzhuelle", "schutzhülle", "hülle", "huelle",
    "sleeve", "binder", "ordner", "portfolio", "toploader", "top loader",
    "kartenhalter", "kartenständer", "kartenstaender", "aufbewahrung", "aufsteller",
    "displayständer", "displaystaender", "booster pack art set", "art set leer",
    "empty", "leere box", "leerer karton", "nur karton", "nur verpackung",
    "ohne inhalt", "ohne karten", "ohne booster", "ohne promos", "ohne promo",
    "ersatzverpackung", "inlay", "einlage", "custom box", "proxy", "fake",
    "replika", "nachbau", "reproduktion", "fan made", "fanmade",
    "mauspad", "mousepad", "deckbox", "deck box", "schlüsselanhänger", "schluesselanhaenger",
    "plüsch", "plueschtier", "t-shirt", "tasse", "poster", "puzzle", "lanyard",
    "zubehör", "zubehoer",
]
DAMAGE_TERMS = [
    "folienriss", "riss", "risse", "beschädigt", "beschaedigt", "delle", "dellen",
    "defekt", "geöffnet", "geoeffnet", "opened", "ohne folie", "nicht sealed",
    "nicht versiegelt", "unvollständig", "unvollstaendig", "teile fehlen",
]
LANGUAGE_EXCLUDES = ["englisch", "english", "japanisch", "japanese", "koreanisch", "korean", "chinesisch", "chinese"]

DEFAULT_CONFIG = {
    "max_results_per_search": 100,
    "max_alerts_per_run": 15,
    "min_seller_feedback_percent": 97.0,
    "min_seller_feedback_score": 10,
    "min_listings_for_auto_market": 7,
    "max_detail_checks_per_search": 15,
    "suspicious_saving_percent": 40.0,
    "extreme_saving_percent": 60.0,
    "price_drop_realert_percent": 10.0,
    "min_plausible_percent_of_market": 25.0,
    "extra_accessory_terms": [],
    "default_exclude": LANGUAGE_EXCLUDES,
    "categories": {
        "ttb": {"label": "Top-Trainer-Box", "min_saving_percent": 25.0, "priority": 1},
        "upc": {"label": "Ultra-Premium-Kollektion", "min_saving_percent": 25.0, "priority": 1},
        "booster_bundle": {"label": "Booster-Bundle", "min_saving_percent": 30.0, "priority": 2},
        "display": {"label": "Booster-Display", "min_saving_percent": 25.0, "priority": 2},
        "other": {"label": "Pokémon-Produkt", "min_saving_percent": 30.0, "priority": 3},
    },
    "searches": [
        {"name": "TTB Prismatische Entwicklungen", "query": "Pokemon Top Trainer Box Prismatische Entwicklungen deutsch", "category": "ttb", "market_price_eur": 90.0, "must_include_all": [["prismatische", "prismatic"]], "must_include_any": ["top trainer box", "top-trainer-box", "ttb", "etb"]},
        {"name": "UPC Erhabene Helden", "min_listings": 4, "query": "Pokemon Ultra Premium Kollektion Erhabene Helden", "category": "upc", "must_include_all": [["erhabene", "ascended"]], "must_include_any": ["ultra premium", "ultra-premium", "upc"]},
        {"name": "TTB 30 Jahre", "min_listings": 4, "query": "Pokemon Top Trainer Box 30 Jahre", "category": "ttb", "must_include_all": [["30 jahre", "30-jahre", "30 years", "30th"]], "must_include_any": ["top trainer box", "top-trainer-box", "ttb", "etb"]},
        {"name": "TTB 30 Years", "min_listings": 4, "query": "Pokemon 30 Years Top Trainer Box deutsch", "category": "ttb", "must_include_all": [["30 jahre", "30-jahre", "30 years", "30th"]], "must_include_any": ["top trainer box", "top-trainer-box", "ttb", "etb"]},
        {"name": "UPC 30 Jahre", "min_listings": 4, "query": "Pokemon 30 Jahre Ultra Premium Kollektion", "category": "upc", "must_include_all": [["30 jahre", "30-jahre", "30 years", "30th"]], "must_include_any": ["ultra premium", "ultra-premium", "upc"]},
        {"name": "Booster Bundle Prismatische Entwicklungen", "query": "Pokemon Booster Bundle Prismatische Entwicklungen deutsch", "category": "booster_bundle", "exclude": ["display"], "must_include_all": [["prismatische", "prismatic"]], "must_include_any": ["booster bundle", "booster-bundle"]},
    ],
}


def norm(value):
    value = str(value or "").lower().replace("ä", "ae").replace("ö", "oe").replace("ü", "ue").replace("ß", "ss")
    return re.sub(r"\s+", " ", value).strip()


def has_term(text, term):
    # Phrase-aware matching; avoids accidental substring matches like 'case' in another word.
    pattern = r"(?<![a-z0-9])" + re.escape(norm(term)).replace(r"\ ", r"\s+") + r"(?![a-z0-9])"
    return re.search(pattern, norm(text)) is not None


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
    config = json.loads(json.dumps(DEFAULT_CONFIG))
    user = load_json(CONFIG_FILE, {})
    for key, value in user.items():
        if key == "categories" and isinstance(value, dict):
            config["categories"].update(value)
        else:
            config[key] = value
    return config


def load_seen():
    raw = load_json(SEEN_FILE, {})
    if isinstance(raw, list):
        return {str(item_id): None for item_id in raw}
    return raw if isinstance(raw, dict) else {}


def ebay_access_token():
    if not EBAY_CLIENT_ID or not EBAY_CLIENT_SECRET:
        raise RuntimeError("EBAY_CLIENT_ID und EBAY_CLIENT_SECRET fehlen in den GitHub Secrets.")
    basic = base64.b64encode(f"{EBAY_CLIENT_ID}:{EBAY_CLIENT_SECRET}".encode()).decode()
    response = requests.post(
        "https://api.ebay.com/identity/v1/oauth2/token",
        headers={"Authorization": f"Basic {basic}", "Content-Type": "application/x-www-form-urlencoded"},
        data={"grant_type": "client_credentials", "scope": "https://api.ebay.com/oauth/api_scope"}, timeout=20,
    )
    response.raise_for_status()
    return response.json()["access_token"]


def api_request(method, url, headers, **kwargs):
    for attempt in range(4):
        response = requests.request(method, url, headers=headers, timeout=25, **kwargs)
        if response.status_code in (429, 500, 502, 503, 504) and attempt < 3:
            time.sleep(2 * (attempt + 1))
            continue
        return response
    return response


def ebay_headers(token):
    return {"Authorization": f"Bearer {token}", "X-EBAY-C-MARKETPLACE-ID": MARKETPLACE_ID, "Accept": "application/json"}


def search_ebay(token, rule, limit):
    headers = ebay_headers(token)
    params = {"q": rule["query"], "limit": min(int(limit), 200), "sort": "newlyListed", "filter": "buyingOptions:{FIXED_PRICE|BEST_OFFER},conditions:{NEW}"}
    url = f"{API_ROOT}/item_summary/search?{urlencode(params)}"
    response = api_request("GET", url, headers)
    if response.status_code == 400:
        params.pop("filter", None)
        response = api_request("GET", f"{API_ROOT}/item_summary/search?{urlencode(params)}", headers)
    response.raise_for_status()
    return response.json().get("itemSummaries", [])


def fetch_item_details(token, item_id):
    if not item_id:
        return {}
    url = f"{API_ROOT}/item/{quote(str(item_id), safe='')}"
    response = api_request("GET", url, ebay_headers(token))
    if response.status_code == 404:
        return {}
    response.raise_for_status()
    return response.json()


def listing_text(item, details=None):
    details = details or {}
    parts = [item.get("title", ""), details.get("shortDescription", ""), details.get("description", "")]
    for aspect in details.get("localizedAspects", []) or details.get("itemSpecifics", []) or []:
        if isinstance(aspect, dict):
            parts.extend([aspect.get("name", ""), aspect.get("value", "")])
    return norm(" ".join(str(p) for p in parts if p))


def classify_product(text, rule, title=None):
    """Strictly validate that the listing is the actual product, not an accessory.

    Zubehoer-Begriffe werden in Titel + Beschreibung gesucht. Sprache, Set und
    Produkttyp muessen im TITEL stehen, damit Beschreibungen anderer Produkte
    (z. B. Hinweise auf andere Boxen) keine falschen Treffer erzeugen.
    """
    t = norm(text)
    title_t = norm(title if title is not None else text)
    if any(has_term(t, term) for term in ACCESSORY_TERMS):
        return False, "Zubehör/Leerbox/Ausschlussbegriff erkannt"
    if any(has_term(title_t, term) for term in rule.get("exclude", [])):
        return False, "Ausschlussbegriff der Suchregel erkannt"
    if rule.get("use_default_exclude", True) and any(has_term(title_t, term) for term in LANGUAGE_EXCLUDES):
        return False, "Falsche Sprache"
    for term in rule.get("must_include_all", []):
        options = term if isinstance(term, list) else [term]
        if not any(norm(option) in title_t for option in options):
            return False, "Set-/Produktmerkmal fehlt"
    any_terms = rule.get("must_include_any", [])
    if any_terms and not any(has_term(title_t, term) for term in any_terms):
        return False, "Produkttyp nicht eindeutig erkannt"

    category = rule.get("category")
    if category == "ttb" and not any(has_term(title_t, x) for x in ["top trainer box", "top-trainer-box", "top trainer-box", "ttb", "etb"]):
        return False, "Keine eindeutige Top-Trainer-Box"
    if category == "upc" and not any(has_term(title_t, x) for x in ["ultra premium", "ultra-premium", "upc"]):
        return False, "Keine eindeutige Ultra-Premium-Kollektion"
    if category == "booster_bundle" and not any(has_term(title_t, x) for x in ["booster bundle", "booster-bundle"]):
        return False, "Kein eindeutiges Booster-Bundle"
    if category == "display" and not any(has_term(title_t, x) for x in ["booster display", "display booster", "booster box"]):
        return False, "Kein eindeutiges Booster-Display"
    return True, "Produktmerkmale passen"


def clean_item(item, details, rule, config):
    title = item.get("title") or ""
    full_text = listing_text(item, details)
    valid, reason = classify_product(full_text, rule, title=title)
    if not valid:
        return None, reason

    price_info = item.get("price") or {}
    if price_info.get("currency", "EUR") != "EUR":
        return None, "Preis nicht in EUR"
    try:
        price = float(price_info.get("value", 0) or 0)
    except (TypeError, ValueError):
        return None, "Ungültiger Preis"
    if price <= 0:
        return None, "Preis fehlt"

    condition = item.get("condition") or details.get("condition") or "Unbekannt"
    condition_norm = norm(condition)
    if rule.get("condition", "NEW") == "NEW" and any(x in condition_norm for x in ["used", "gebraucht", "refurbished"]):
        return None, "Nicht neu"

    # A title or description indicating damage/opening is not silently treated as sealed.
    warnings = []
    if any(has_term(full_text, term) for term in DAMAGE_TERMS):
        warnings.append("Zustand/Versiegelung prüfen: Schadens- oder Öffnungshinweis")

    shipping_values = []
    for option in item.get("shippingOptions") or details.get("shippingOptions") or []:
        value = (option.get("shippingCost") or {}).get("value")
        if value is not None:
            try:
                shipping_values.append(float(value))
            except (TypeError, ValueError):
                pass
    shipping_known = bool(shipping_values)
    shipping = min(shipping_values) if shipping_values else 0.0
    if not shipping_known:
        warnings.append("Versandkosten nicht bestätigt; Gesamtpreis kann höher sein")

    seller = item.get("seller") or details.get("seller") or {}
    try:
        fb_percent = float(seller.get("feedbackPercentage")) if seller.get("feedbackPercentage") is not None else None
    except (TypeError, ValueError):
        fb_percent = None
    try:
        fb_score = int(seller.get("feedbackScore")) if seller.get("feedbackScore") is not None else None
    except (TypeError, ValueError):
        fb_score = None
    if fb_percent is not None and fb_percent < float(config["min_seller_feedback_percent"]):
        return None, "Verkäuferbewertung unter Mindestgrenze"
    if fb_score is not None and fb_score < int(config["min_seller_feedback_score"]):
        warnings.append("Verkäufer hat nur wenige Bewertungen")

    return {
        "id": item.get("itemId"), "title": title, "link": item.get("itemWebUrl", ""),
        "image": (item.get("image") or details.get("image") or {}).get("imageUrl"),
        "price": price, "shipping": shipping, "shipping_known": shipping_known,
        "total": round(price + shipping, 2), "seller": seller.get("username", "unbekannt"),
        "fb_percent": fb_percent, "fb_score": fb_score, "condition": condition,
        "warnings": warnings, "product_validation": "Titel + verfügbare Angebotsdetails geprüft",
    }, None


def quick_total(item):
    """Preis + Versand direkt aus dem Suchergebnis, ohne zusaetzliche Abfrage."""
    try:
        price = float((item.get("price") or {}).get("value", 0) or 0)
    except (TypeError, ValueError):
        return None
    costs = []
    for option in item.get("shippingOptions") or []:
        value = (option.get("shippingCost") or {}).get("value")
        try:
            if value is not None:
                costs.append(float(value))
        except (TypeError, ValueError):
            pass
    return round(price + (min(costs) if costs else 0.0), 2)


def market_price(rule, candidates, config):
    # Prefer the median of validated comparable live listings. A fixed reference is
    # used only as fallback and is explicitly labelled as a manual reference.
    totals = [c["total"] for c in candidates if c.get("shipping_known")]
    if len(totals) >= int(rule.get("min_listings", config["min_listings_for_auto_market"])):
        return statistics.median(totals), f"Median aus {len(totals)} geprüften aktuellen Vergleichsangeboten"
    fixed = rule.get("market_price_eur")
    if fixed:
        return float(fixed), "manuell hinterlegte Referenz (kein Live-Verkaufspreis)"
    return None, None


def evaluate(cand, rule, config, market, market_source, dropped):
    if not market or market <= 0:
        return None
    category = config["categories"].get(rule.get("category", "other"), config["categories"]["other"])
    saving = market - cand["total"]
    percent = saving / market * 100
    # Weniger als ein Viertel des Vergleichspreises ist praktisch nie das echte Produkt
    # (meist Zubehoer, Leerverpackung oder Fake) und wird gar nicht erst gemeldet.
    if cand["total"] < market * float(config.get("min_plausible_percent_of_market", 25.0)) / 100:
        return None
    if percent < float(category["min_saving_percent"]):
        return None
    max_total = rule.get("max_total_eur")
    if max_total is not None and cand["total"] > float(max_total):
        return None

    warnings = list(cand["warnings"])
    suspicious_limit = float(config["suspicious_saving_percent"])
    extreme_limit = float(config["extreme_saving_percent"])
    suspicious = percent >= suspicious_limit
    if percent >= extreme_limit:
        warnings.append("EXTREM-DEAL: ungewöhnlich großer Preisabstand. Preisfehler, Fake, falscher Inhalt oder Betrugsversuch möglich – vor Kauf vollständig prüfen.")
        verdict = "🚨 EXTREM-DEAL – VERDÄCHTIG GÜNSTIG"
    elif suspicious:
        warnings.append("Auffällig günstig: möglichen Preisfehler, falschen Inhalt oder Fake prüfen.")
        verdict = "⚠️ MÖGLICHER EXTREM-DEAL"
    elif percent >= 30:
        verdict = "🔥🔥 Top-Deal"
    elif percent >= 25:
        verdict = "🔥 Sehr gutes Angebot"
    else:
        verdict = "👍 Gutes Angebot"

    return {**cand, "rule_name": rule["name"], "category_label": category["label"],
            "priority": int(category.get("priority", 3)), "market": market, "market_source": market_source,
            "saving": saving, "percent": percent, "verdict": verdict, "warnings": warnings,
            "price_drop": dropped}


def build_message(deal):
    lines = [f"{deal['verdict']} | {deal['category_label']}", deal["title"], "",
             f"Preis: {deal['price']:.2f} EUR",
             f"Versand: {deal['shipping']:.2f} EUR" if deal["shipping_known"] else "Versand: nicht bestätigt",
             f"Gesamtpreis (bekannter Versand): {deal['total']:.2f} EUR",
             f"Vergleichspreis: {deal['market']:.2f} EUR ({deal['market_source']})",
             f"Abstand: {deal['saving']:.2f} EUR ({deal['percent']:.0f} %)", "",
             f"Anbieter: {deal['seller']}" + (f" ({deal['fb_percent']:.1f} % positiv)" if deal["fb_percent"] is not None else ""),
             f"Zustand: {deal['condition']}", f"Prüfung: {deal['product_validation']}"]
    lines.extend(f"⚠️ {warning}" for warning in deal["warnings"])
    lines += ["", deal["link"]]
    return "\n".join(lines)


def send_alert(message, image_url=None):
    print("\n" + message + "\n")
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return
    base = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}"
    try:
        if image_url:
            response = requests.post(f"{base}/sendPhoto", data={"chat_id": TELEGRAM_CHAT_ID, "photo": image_url, "caption": message[:1000]}, timeout=20)
            if response.ok:
                return
        requests.post(f"{base}/sendMessage", data={"chat_id": TELEGRAM_CHAT_ID, "text": message[:4000]}, timeout=15).raise_for_status()
    except requests.RequestException as exc:
        print(f"Telegram-Fehler: {exc}")


def main():
    ensure_files()
    config = load_config()
    for extra in config.get("extra_accessory_terms", []):
        if extra not in ACCESSORY_TERMS:
            ACCESSORY_TERMS.append(extra)
    seen = load_seen()
    token = ebay_access_token()
    deals, errors = [], 0

    for rule in config["searches"]:
        print(f"Suche: {rule['name']} ...")
        try:
            items = search_ebay(token, rule, config["max_results_per_search"])
        except requests.RequestException as exc:
            errors += 1
            print(f"  Suchfehler: {exc}")
            continue

        candidates, rejected = [], 0
        detail_budget = int(config.get("max_detail_checks_per_search", 30))
        for item in items:
            # Cheap first pass on title prevents spending API calls on obvious junk.
            title_ok, _ = classify_product(item.get("title", ""), rule)
            details = {}
            previous = seen.get(item.get("itemId"), "neu")
            now_total = quick_total(item)
            drop_limit = float(config["price_drop_realert_percent"])
            needs_details = (
                previous == "neu"
                or (previous is not None and now_total is not None
                    and now_total <= float(previous) * (1 - drop_limit / 100))
            )
            if title_ok and needs_details and detail_budget > 0:
                try:
                    details = fetch_item_details(token, item.get("itemId"))
                    detail_budget -= 1
                except requests.RequestException as exc:
                    print(f"  Detailprüfung übersprungen: {exc}")
            cand, reason = clean_item(item, details, rule, config)
            if cand and cand.get("id"):
                candidates.append(cand)
            else:
                rejected += 1
        print(f"  Geprüfte passende Produkte: {len(candidates)} | ausgeschlossen: {rejected}")
        market, source = market_price(rule, candidates, config)
        if market:
            print(f"  Vergleichspreis: {market:.2f} EUR ({source})")
        for cheap in sorted(candidates, key=lambda c: c["total"])[:3]:
            print(f"    guenstig: {cheap['total']:.2f} EUR | {cheap['title'][:70]}")
        if not market:
            print("  Kein belastbarer Vergleichspreis – keine Deal-Meldung für diese Suche.")
            continue

        for cand in candidates:
            previous = seen.get(cand["id"], "neu")
            dropped = False
            if previous != "neu":
                drop_limit = float(config["price_drop_realert_percent"])
                if previous is None or cand["total"] > float(previous) * (1 - drop_limit / 100):
                    if previous is None:
                        seen[cand["id"]] = cand["total"]
                    continue
                dropped = True
            deal = evaluate(cand, rule, config, market, source, dropped)
            if deal is None:
                seen[cand["id"]] = cand["total"]
            else:
                deals.append(deal)

    # De-duplicate listings that matched multiple searches; keep strongest classification.
    unique = {}
    for deal in deals:
        old = unique.get(deal["id"])
        if old is None or (deal["priority"], -deal["percent"]) < (old["priority"], -old["percent"]):
            unique[deal["id"]] = deal
    deals = sorted(unique.values(), key=lambda d: (d["priority"], -d["percent"]))
    sent = deals[:int(config["max_alerts_per_run"])]
    for deal in sent:
        send_alert(build_message(deal), deal["image"])
        seen[deal["id"]] = deal["total"]

    while len(seen) > 10000:
        seen.pop(next(iter(seen)))
    save_json(SEEN_FILE, seen)
    print(f"Durchlauf beendet: {len(sent)} Meldungen, {errors} Suchfehler.")
    if errors and errors == len(config["searches"]):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
