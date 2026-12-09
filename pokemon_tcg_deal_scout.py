"""
Pokemon TCG Deal Scout (eBay.de)
Findet neue eBay-Angebote, vergleicht sie mit einem von dir gepflegten
Referenz-Verkaufspreis und meldet rechnerisch interessante Treffer.
Version fuer GitHub Actions: Ein Aufruf = ein Suchdurchlauf, dann Ende.

WICHTIG:
- Kein Auto-Kauf und kein Umgehen von Plattform-Schutzmaßnahmen.
- Referenzpreise sind Schätzwerte, die du anhand echter VERKAUFTER Angebote
  aktuell halten musst. Angebotspreise sind keine Verkaufspreise.
- Kartenvariante, Sprache, Zustand und Echtheit immer manuell prüfen.
"""

import os
import json
import base64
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
CURRENCY = "EUR"

DEFAULT_CONFIG = {
    "minimum_profit_eur": 12.0,
    "minimum_roi_percent": 25.0,
    "estimated_selling_fee_percent": 12.0,
    "extra_costs_eur": 2.0,
    "max_results_per_search": 50,
    "searches": [
        {
            "name": "Charizard",
            "query": "Pokemon Charizard Karte",
            "reference_resale_eur": 80.0,
            "max_buy_total_eur": 45.0
        },
        {
            "name": "Pikachu",
            "query": "Pokemon Pikachu Karte",
            "reference_resale_eur": 25.0,
            "max_buy_total_eur": 12.0
        }
    ]
}


def ensure_files():
    if not CONFIG_FILE.exists():
        CONFIG_FILE.write_text(
            json.dumps(DEFAULT_CONFIG, indent=2, ensure_ascii=False),
            encoding="utf-8"
        )
        print(f"Beispiel-Konfiguration erstellt: {CONFIG_FILE}")
    if not SEEN_FILE.exists():
        SEEN_FILE.write_text("[]", encoding="utf-8")


def load_json(path, fallback):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return fallback


def save_json(path, data):
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")


def ebay_access_token():
    if not EBAY_CLIENT_ID or not EBAY_CLIENT_SECRET:
        raise RuntimeError(
            "EBAY_CLIENT_ID und EBAY_CLIENT_SECRET fehlen. "
            "Lege die eBay-Developer-Zugangsdaten als Umgebungsvariablen an."
        )

    credentials = f"{EBAY_CLIENT_ID}:{EBAY_CLIENT_SECRET}".encode()
    basic = base64.b64encode(credentials).decode()
    response = requests.post(
        "https://api.ebay.com/identity/v1/oauth2/token",
        headers={
            "Authorization": f"Basic {basic}",
            "Content-Type": "application/x-www-form-urlencoded"
        },
        data={
            "grant_type": "client_credentials",
            "scope": "https://api.ebay.com/oauth/api_scope"
        },
        timeout=20
    )
    response.raise_for_status()
    return response.json()["access_token"]


def search_ebay(token, query, limit):
    params = {
        "q": query,
        "limit": min(int(limit), 200),
        "sort": "newlyListed"
    }
    url = "https://api.ebay.com/buy/browse/v1/item_summary/search?" + urlencode(params)
    response = requests.get(
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "X-EBAY-C-MARKETPLACE-ID": MARKETPLACE_ID,
            "Accept": "application/json"
        },
        timeout=25
    )
    response.raise_for_status()
    return response.json().get("itemSummaries", [])


def total_cost(item):
    price = float(item.get("price", {}).get("value", 0) or 0)
    shipping = 0.0
    options = item.get("shippingOptions") or []
    if options:
        shipping = float(
            (options[0].get("shippingCost") or {}).get("value", 0) or 0
        )
    return price + shipping


def send_alert(message):
    print("\n" + message + "\n")
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    try:
        requests.post(
            url,
            data={"chat_id": TELEGRAM_CHAT_ID, "text": message},
            timeout=15
        ).raise_for_status()
    except requests.RequestException as exc:
        print(f"Telegram-Fehler: {exc}")


def evaluate(item, rule, config):
    cost = total_cost(item)
    resale = float(rule["reference_resale_eur"])
    fee_rate = float(config["estimated_selling_fee_percent"]) / 100
    extra = float(config["extra_costs_eur"])

    estimated_net = resale * (1 - fee_rate) - extra
    profit = estimated_net - cost
    roi = (profit / cost * 100) if cost > 0 else -999

    if cost > float(rule["max_buy_total_eur"]):
        return None
    if profit < float(config["minimum_profit_eur"]):
        return None
    if roi < float(config["minimum_roi_percent"]):
        return None

    return {
        "cost": cost,
        "resale": resale,
        "estimated_net": estimated_net,
        "profit": profit,
        "roi": roi
    }


def main():
    ensure_files()
    config = load_json(CONFIG_FILE, DEFAULT_CONFIG)
    # Als Liste speichern, damit die Reihenfolge erhalten bleibt und beim
    # Kuerzen wirklich die aeltesten Eintraege wegfallen.
    seen_list = load_json(SEEN_FILE, [])
    seen = set(seen_list)

    token = ebay_access_token()

    for rule in config["searches"]:
        print(f"Suche: {rule['name']} ...")
        items = search_ebay(token, rule["query"], config["max_results_per_search"])

        for item in items:
            item_id = item.get("itemId")
            if not item_id or item_id in seen:
                continue
            seen.add(item_id)
            seen_list.append(item_id)

            deal = evaluate(item, rule, config)
            if deal is None:
                continue

            title = item.get("title", "Unbekannter Artikel")
            link = item.get("itemWebUrl", "")
            message = (
                f"POKEMON-DEAL: {rule['name']}\n"
                f"{title}\n"
                f"Kaufpreis inkl. Versand: {deal['cost']:.2f} EUR\n"
                f"Referenz-Verkaufspreis: {deal['resale']:.2f} EUR\n"
                f"Geschätzter Erlös nach Gebühren/Kosten: "
                f"{deal['estimated_net']:.2f} EUR\n"
                f"Geschätzter Gewinn: {deal['profit']:.2f} EUR "
                f"({deal['roi']:.1f}% ROI)\n"
                f"{link}\n\n"
                "Bitte Sprache, Set, Kartennummer, Variante, Zustand, "
                "Fotos und Echtheit prüfen. Gewinn ist nicht garantiert."
            )
            send_alert(message)

    save_json(SEEN_FILE, seen_list[-10000:])
    print("Durchlauf beendet.")


if __name__ == "__main__":
    main()
