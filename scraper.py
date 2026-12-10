"""
Kia e-Niro 64 kWh scraper pro AutoScout24.de.

Prohledá vybrané evropské země, u nových / zlevněných vozů načte detail,
rozpozná výbavu (ANO / NE / NEZJIŠTĚNO), spočítá prioritní skóre a pošle
HTML report přes Resend - pouze pokud existují nová nebo zlevněná auta.

Skóre je jen priorita pro ruční prověření, ne rozhodnutí koupit / nebrat.

Použití:
    python scraper.py                    # normální běh (uloží stav, pošle e-mail)
    python scraper.py --dry-run          # jen výpis, nic neukládá ani neposílá
    python scraper.py --dry-run --max-price 21000   # test s vyšším cenovým limitem
    python scraper.py --dry-run --llm    # živé LLM vyhodnocení, bez e-mailu a uložení
    python scraper.py --no-llm           # pouze lokální scoring
"""

from __future__ import annotations

import argparse
import html
import json
import os
import random
import re
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlencode

from bs4 import BeautifulSoup
from dotenv import load_dotenv
from playwright.sync_api import Page, TimeoutError as PlaywrightTimeout, sync_playwright

from scoring import ANO, NE, NEZJISTENO, MAX_SCORE, score_listing

# Windows konzole (cp1250) jinak padá na znacích jako "₂" v datech inzerátů.
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")

# ---------------------------------------------------------------------------
# Konfigurace
# ---------------------------------------------------------------------------

BASE_DIR = Path(__file__).resolve().parent
SEEN_FILE = BASE_DIR / "seen_cars.json"

SITE = "https://www.autoscout24.de"
SEARCH_BASE = f"{SITE}/lst/kia/e-niro"

# Země: klíč = ISO kód (jak ho vrací AutoScout24 v location.countryCode),
# "cy" = hodnota URL parametru AutoScout24. Kódy ověřeny 2026-10-02: vrací
# inzeráty pouze z dané země. Dánsko AutoScout24 nenabízí (cy=DK vrací 0
# výsledků stejně jako neexistující kód a ve filtru zemí chybí).
COUNTRIES = {
    "DE": {"cy": "D", "enabled": True},
    "FR": {"cy": "F", "enabled": True},
    "IT": {"cy": "I", "enabled": True},
    "BE": {"cy": "B", "enabled": True},
    "NL": {"cy": "NL", "enabled": True},
    "DK": {"cy": None, "enabled": True},  # nepodporováno -> jen upozornění v logu
}

# Hledáme širší trh (kvůli historii cen), e-mailem hlásíme jen relevantní kusy.
SEARCH_MAX_PRICE = 22_000
ALERT_MAX_PRICE = 19_000
ALERT_MIN_SCORE = 7

# AutoScout24 mapuje "e-niro" na skupinu Niro (e-Niro i nový Niro EV);
# výkon 150 kW+ je praktický identifikátor 64kWh verze.
SEARCH_FILTERS = {
    "atype": "C",                   # osobní auta
    "fuel": "E",                    # elektro
    "powerfrom": "150",             # výkon od 150 kW
    "powertype": "kw",
    "fregfrom": "2020",             # první registrace od 2020
    "kmto": "120000",               # nájezd do 120 000 km
    "priceto": str(SEARCH_MAX_PRICE),
    "damaged_listing": "exclude",   # bez deklarovaně poškozených / bouraných
    "ustate": "N,U",                # nové i ojeté
    "sort": "age",                  # nejnovější první
    "desc": "1",
}
MODEL_PATTERN = re.compile(r"niro", re.IGNORECASE)
MAX_PAGES = 20  # AutoScout24 víc stránek stejně nezobrazí

# Klíčová slova DE / EN / FR / IT / NL (regex, case-insensitive).
# "yes" = potvrzení, "no" = výslovné popření. Nic nenalezeno -> NEZJIŠTĚNO.
_NEG = r"(?:ohne|keine?|without|no|sans|senza|zonder|geen)\s+"
KEYWORDS = {
    "heat_pump": {
        "label": "Tepelné čerpadlo",
        "yes": [r"w(?:ä|ae)rmepumpe", r"heat\s*pump", r"pompe\s+[àa]\s+chaleur",
                r"pompa\s+di\s+calore", r"warmtepomp", r"(?-i:\bWP\b)"],
        "no": [_NEG + r"(?:w(?:ä|ae)rmepumpe|heat\s*pump|pompe\s+[àa]\s+chaleur|pompa\s+di\s+calore|warmtepomp)"],
    },
    "ac_11kw": {
        "label": "11kW AC",
        "yes": [r"(?<![\d,.])11[\s,.]*kw", r"3[\s-]*phasen", r"3[\s-]*phasig", r"dreiphasig",
                r"three[\s-]*phase", r"triphas[ée]", r"trifase", r"3[\s-]*fasen?\b"],
        "no": [r"(?<![\d,.])7[,.]2\s*kw", r"einphasig", r"1[\s-]*phasig", r"single[\s-]*phase",
               r"monophas[ée]", r"monofase", r"\b1[\s-]*fase\b"],
    },
    "service_history": {
        "label": "Servisní historie",
        "yes": [r"s?checkheftgepflegt", r"scheckheft", r"lückenlos", r"wartungshistorie",
                r"full\s+service\s+history", r"service\s+history", r"carnet\s+d.entretien",
                r"historique\s+d.entretien", r"tagliandi", r"storico\s+manutenzion[ei]",
                r"onderhoudsboekje", r"onderhoudshistorie"],
        "no": [],
    },
    "soh": {
        "label": "SoH / certifikát baterie",
        "yes": [r"\bsoh\b", r"state\s+of\s+health", r"batterie[\s-]*zertifikat", r"batteriezertifikat",
                r"battery\s+certificate", r"battery\s+health", r"certificato\s+(?:della\s+)?batteria",
                r"certificat\s+(?:de\s+la\s+)?batterie", r"batterijcertificaat", r"accuconditie"],
        "no": [],
    },
}
_COMPILED = {
    key: {kind: [re.compile(p, re.IGNORECASE) for p in spec[kind]] for kind in ("yes", "no")}
    for key, spec in KEYWORDS.items()
}
SOH_VALUE = re.compile(
    r"(?:\bsoh\b|state\s+of\s+health|battery\s+health|batteriegesundheit|accuconditie)[^0-9%]{0,25}(\d{2,3}(?:[.,]\d+)?)\s*%"
    r"|(\d{2,3}(?:[.,]\d+)?)\s*%\s*(?:\bsoh\b|state\s+of\s+health)",
    re.IGNORECASE,
)

# Kapacita baterie v textu: "39,2 kWh", "64kWh"... ne spotřeba "15,9 kWh/100 km".
BATTERY_KWH = re.compile(r"(?<![\d,.])(\d{2}(?:[.,]\d)?)\s*kwh(?!\s*/\s*100|\s*(?:per|pro|op|aux|par)\s*100)", re.IGNORECASE)
BATTERY_WRONG, BATTERY_CONFIRMED, BATTERY_LIKELY = "WRONG_BATTERY", "64 kWh CONFIRMED", "64 kWh LIKELY"

DETAIL_TIMEOUT_MS = 60_000
DETAIL_RETRY_WAIT_MS = 5_000

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/123.0.0.0 Safari/537.36"
)

LAUNCH_ARGS = [
    "--disable-blink-features=AutomationControlled",
    "--no-sandbox",
    "--disable-setuid-sandbox",
]

CONTEXT_OPTIONS = {
    "user_agent": USER_AGENT,
    "viewport": {"width": 1920, "height": 1080},
    "locale": "de-DE",
    "timezone_id": "Europe/Berlin",
    "extra_http_headers": {"Accept-Language": "de-DE,de;q=0.9,en-US;q=0.8,en;q=0.7"},
}

WEBDRIVER_JS = "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"


# ---------------------------------------------------------------------------
# Pomocné funkce
# ---------------------------------------------------------------------------

def log(msg: str) -> None:
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


def parse_int(value) -> int | None:
    """'18.990 €' -> 18990, '45.000 km' -> 45000, 19726 -> 19726."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return int(value)
    digits = re.sub(r"[^\d]", "", str(value))
    return int(digits) if digits else None


def parse_year(value) -> int | None:
    if not value:
        return None
    m = re.search(r"\b(20\d{2})\b", str(value))
    return int(m.group(1)) if m else None


def plural_results(n: int) -> str:
    return "výsledek" if n == 1 else "výsledky" if 2 <= n <= 4 else "výsledků"


def load_seen() -> dict:
    if SEEN_FILE.exists():
        try:
            return json.loads(SEEN_FILE.read_text(encoding="utf-8") or "{}")
        except json.JSONDecodeError:
            log("VAROVÁNÍ: seen_cars.json je poškozený, začínám s prázdným stavem.")
    return {}


def save_seen(seen: dict) -> None:
    SEEN_FILE.write_text(
        json.dumps(seen, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


# ---------------------------------------------------------------------------
# Scraping
# ---------------------------------------------------------------------------

class BlockedError(RuntimeError):
    """Web vrátil anti-bot stránku nebo stránku bez očekávaných dat."""


def settle_page(page: Page) -> None:
    """Po načtení stránky počká 3-5 s a drobně scrollne dolů jako člověk."""
    page.wait_for_timeout(random.randint(3000, 5000))
    for _ in range(random.randint(2, 4)):
        page.mouse.wheel(0, random.randint(200, 500))
        page.wait_for_timeout(random.randint(300, 800))


def get_next_data(page: Page) -> dict:
    """AutoScout24 (Next.js) vkládá data stránky do <script id="__NEXT_DATA__">."""
    m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', page.content(), re.DOTALL)
    if not m:
        title = page.title()
        if "access denied" in title.lower() or "zugriff verweigert" in title.lower():
            raise BlockedError(f"AutoScout24 zablokoval přístup (title: {title!r})")
        raise BlockedError(f"Stránka neobsahuje __NEXT_DATA__ (title: {title!r})")
    return json.loads(m.group(1)).get("props", {}).get("pageProps", {})


def seller_type(raw) -> str:
    """AutoScout24 posílá např. "Dealer" nebo "PrivateSeller"."""
    raw = str(raw or "").lower()
    return "PRIVATE" if "private" in raw else "DEALER" if "dealer" in raw else "UNKNOWN"


def listing_from_search(item: dict, country: str) -> dict | None:
    lid = item.get("id")
    if not lid or not item.get("url"):
        return None
    vehicle = item.get("vehicle") or {}
    tracking = item.get("tracking") or {}
    price = item.get("price") or {}
    seller = item.get("seller") or {}
    images = item.get("images") or []
    details = {d.get("iconName"): d.get("data") for d in item.get("vehicleDetails") or []}
    title = " ".join(
        p for p in (vehicle.get("make"), vehicle.get("model"), vehicle.get("modelVersionInput")) if p
    )
    return {
        "id": lid,
        "title": title or "Kia Niro",
        "price": parse_int(price.get("priceRaw") or tracking.get("price") or price.get("priceFormatted")),
        "mileage": parse_int(tracking.get("mileage") or vehicle.get("mileageInKm")),
        "year": parse_year(tracking.get("firstRegistration")),
        "power": details.get("speedometer"),
        # .jpg místo .webp - Outlook webp nezobrazí
        "images": [i.replace(".webp", ".jpg") for i in images[:3]],
        "url": SITE + item["url"],
        "country": (item.get("location") or {}).get("countryCode") or country,
        "dealer_id": seller.get("id"),
        "dealer": seller.get("companyName"),
        "seller_type": seller_type(seller.get("type")),
        "battery_status": battery_status(title),
        "detail_status": "NENAČÍTÁNO",
        "features": {key: NEZJISTENO for key in KEYWORDS},
        "soh_value": None,
    }


def fetch_country(page: Page, code: str, cy: str, filters: dict) -> list[dict]:
    """Projde všechny stránky výsledků pro jednu zemi."""
    results: list[dict] = []
    page_no, total_pages = 1, 1
    while page_no <= min(total_pages, MAX_PAGES):
        url = f"{SEARCH_BASE}?{urlencode(dict(filters, cy=cy, page=str(page_no)))}"
        props = load_page_data(page, url, f"{code} stránka {page_no}")
        if page_no == 1:
            total_pages = int(props.get("numberOfPages") or 1)
        found = [l for l in (listing_from_search(i, code) for i in props.get("listings") or []) if l]
        results.extend(found)
        if not found:
            break
        page_no += 1
    return results


def fetch_search_results(page: Page, filters: dict, stats: dict) -> list[dict]:
    all_listings: list[dict] = []
    for code, cfg in COUNTRIES.items():
        if not cfg.get("enabled"):
            continue
        if not cfg.get("cy"):
            log(f"{code}: Dánsko není přes aktuální AutoScout24 filtr podporováno – nutný samostatný zdroj."
                if code == "DK" else f"{code}: země není přes AutoScout24 podporována – přeskočeno.")
            continue
        try:
            found = fetch_country(page, code, cfg["cy"], filters)
        except BlockedError:
            raise
        except Exception as exc:  # jedna země nesmí shodit celý běh
            log(f"{code}: CHYBA při načítání výsledků: {str(exc).splitlines()[0]}")
            stats["country_errors"].append(code)
            continue
        found = [l for l in found if passes_filters(l, filters)]
        stats["per_country"][code] = len(found)
        log(f"{code}: nalezeno {len(found)} {plural_results(len(found))}")
        all_listings.extend(found)
    return all_listings


def deduplicate(listings: list[dict]) -> tuple[list[dict], dict[str, str]]:
    """Odstraní stejné ID i stejné auto vložené pod více ID.

    Za duplicitu se považuje jen shoda dealera, ceny, nájezdu, roku i názvu -
    při chybějícím údaji auto raději ponecháme. Vrací (unikátní, {dup_id: primary_id}).
    """
    by_id: dict[str, dict] = {}
    for l in listings:
        by_id.setdefault(l["id"], l)

    unique: dict[tuple, dict] = {}
    duplicates: dict[str, str] = {}
    for l in by_id.values():
        parts = (l.get("dealer_id"), l.get("price"), l.get("mileage"), l.get("year"), l.get("title"))
        key = parts if all(p is not None for p in parts) else ("id", l["id"])
        if key in unique:
            duplicates[l["id"]] = unique[key]["id"]
        else:
            unique[key] = l
    return list(unique.values()), duplicates


def load_page_data(page: Page, url: str, what: str) -> dict:
    """Načte stránku a vrátí její pageProps, s přesně jedním opakováním při timeoutu."""
    for attempt in (1, 2):
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=DETAIL_TIMEOUT_MS)
            settle_page(page)
            return get_next_data(page)
        except PlaywrightTimeout:
            if attempt == 2:
                raise
            log(f"    timeout ({what}), zkusím znovu za {DETAIL_RETRY_WAIT_MS // 1000} s")
            page.wait_for_timeout(DETAIL_RETRY_WAIT_MS)
    return {}


def load_detail(page: Page, url: str) -> dict:
    return load_page_data(page, url, "detail").get("listingDetails") or {}


def fetch_detail(page: Page, listing: dict, stats: dict) -> None:
    """Doplní do inzerátu výbavu z detailu. Při selhání ponechá data z výsledků."""
    try:
        details = load_detail(page, listing["url"])
    except Exception as exc:
        kind = "timeout" if isinstance(exc, PlaywrightTimeout) else "chyba"
        log(f"    VAROVÁNÍ: detail nenačten ({kind}): {str(exc).splitlines()[0]}")
        listing["detail_status"] = "DETAIL NENAČTEN"
        stats["details_timeout" if kind == "timeout" else "details_error"] += 1
        return

    stats["details_ok"] += 1
    listing["detail_status"] = "OK"
    vehicle = details.get("vehicle") or {}
    listing["had_accident"] = vehicle.get("hadAccident")
    if vehicle.get("powerInKw"):
        listing["power"] = f"{vehicle['powerInKw']}" + (f" ({vehicle['powerInHp']})" if vehicle.get("powerInHp") else "")

    description = BeautifulSoup(details.get("description") or "", "html.parser").get_text(" ", strip=True)
    equipment = " ".join(
        str(e.get("id", "")) for group in (vehicle.get("equipment") or {}).values()
        if isinstance(group, list) for e in group if isinstance(e, dict)
    )
    text = f"{listing['title']} {description} {equipment}"

    listing["battery_status"] = battery_status(text)
    listing["detail_text"] = text
    listing["features"] = detect_features(text)
    # Strukturovaný údaj "Scheckheftgepflegt: Ja". False bývá jen nevyplněné pole -> neznamená NE.
    if vehicle.get("hasFullServiceHistory") is True:
        listing["features"]["service_history"] = ANO
    m = SOH_VALUE.search(text)
    if m:
        listing["soh_value"] = (m.group(1) or m.group(2)).replace(",", ".") + " %"
        listing["features"]["soh"] = ANO


# ---------------------------------------------------------------------------
# Výbava a scoring
# ---------------------------------------------------------------------------

def detect_features(text: str) -> dict[str, str]:
    """Pro každý údaj vrátí ANO / NE / NEZJIŠTĚNO.

    Absence slova = NEZJIŠTĚNO. Potvrzení i popření zároveň (např.
    "11 kW statt 7,2 kW") = rozpor -> taky NEZJIŠTĚNO, ověří se ručně.
    """
    result = {}
    for key, patterns in _COMPILED.items():
        no = any(p.search(text) for p in patterns["no"])
        # "ohne Wärmepumpe" nesmí zároveň počítat jako potvrzení "Wärmepumpe".
        remaining = text
        for p in patterns["no"]:
            remaining = p.sub(" ", remaining)
        yes = any(p.search(remaining) for p in patterns["yes"])
        result[key] = ANO if yes and not no else NE if no and not yes else NEZJISTENO
    return result


def battery_kwh_values(text: str) -> list[float]:
    values = [float(v.replace(",", ".")) for v in BATTERY_KWH.findall(text)]
    return [v for v in values if 20 <= v <= 100]  # mimo rozsah = jiný údaj, ne baterie


def battery_status(text: str) -> str:
    """Explicitní kapacita pod 60 kWh = špatná (39kWh) verze. Bez údaje stačí
    výkon 150 kW (zaručen filtrem) -> 64 kWh LIKELY."""
    values = battery_kwh_values(text)
    if any(v < 60 for v in values):
        return BATTERY_WRONG
    if any(64 <= v < 65 for v in values):
        return BATTERY_CONFIRMED
    return BATTERY_LIKELY


def wrong_battery_label(listing: dict, text: str = "") -> str:
    low = min((v for v in battery_kwh_values(f"{listing.get('title', '')} {text}") if v < 60), default=None)
    return f"{low:g} kWh verze" if low else "baterie pod 60 kWh"


def score_candidates(candidates: list[dict], use_llm: bool = False) -> list[dict]:
    """Ohodnotí nové/zlevněné vozy; při chybě API zachová funkční report."""
    result = []
    if use_llm and candidates:
        from llm_scoring import BATCH_SIZE, analyze_listings

        for start in range(0, len(candidates), BATCH_SIZE):
            batch = candidates[start:start + BATCH_SIZE]
            try:
                result.extend(analyze_listings(batch, trace=log))
            except Exception as exc:
                log(f"VAROVÁNÍ: LLM scoring selhal ({type(exc).__name__}), "
                    f"pro tuto dávku {len(batch)} vozů používám lokální pravidla.")
                for car in batch:
                    score_listing(car)
                    car["score_source"] = "local_fallback"
                    result.append(car)
    else:
        for car in candidates:
            score_listing(car)
            car["score_source"] = "local"
            result.append(car)
    result.sort(key=lambda c: (-c["score"], c.get("price") or 10**9, c.get("mileage") or 10**9))
    return result


def is_alert(listing: dict) -> bool:
    """Do e-mailu jde auto do ALERT_MAX_PRICE nebo se skóre >= ALERT_MIN_SCORE.
    U SLEVY se posuzuje cena po slevě."""
    price = listing.get("price")
    if price is not None and price <= ALERT_MAX_PRICE:
        return True
    return listing.get("score", 0) >= ALERT_MIN_SCORE


def passes_filters(listing: dict, filters: dict) -> bool:
    """Pojistka - portál občas vrací i vozy mimo filtr (sponzorované apod.)."""
    if not MODEL_PATTERN.search(listing.get("title", "")):
        return False
    if listing.get("price") is not None and listing["price"] > int(filters["priceto"]):
        return False
    if listing.get("mileage") is not None and listing["mileage"] > int(filters["kmto"]):
        return False
    if listing.get("year") is not None and listing["year"] < int(filters["fregfrom"]):
        return False
    return True


# ---------------------------------------------------------------------------
# E-mail
# ---------------------------------------------------------------------------

def fmt_num(value: int | None, suffix: str = "") -> str:
    if value is None:
        return "?"
    return f"{value:,}".replace(",", " ") + suffix


def badge(text: str, bg: str) -> str:
    return (f'<span style="background:{bg};color:#fff;padding:2px 8px;border-radius:4px;'
            f'font-size:12px;font-weight:bold;margin-right:4px;white-space:nowrap;">{text}</span>')


def tri_state(value: str) -> str:
    color = {ANO: "#16a34a", NE: "#dc2626"}.get(value, "#9ca3af")
    return f'<b style="color:{color};">{html.escape(value)}</b>'


def build_email_html(cars: list[dict]) -> str:
    e = html.escape
    category_style = {
        "TOP NABÍDKA": ("#dcfce7", "#16a34a"),
        "ZAJÍMAVÉ": ("#fef9c3", "#ca8a04"),
        "běžná nabídka": ("#ffffff", None),
    }
    cell = 'style="padding:8px;border-bottom:1px solid #e5e7eb;vertical-align:top;"'
    rows = []
    for car in cars:
        row_bg, badge_bg = category_style[car["category"]]
        images = "".join(
            f'<img src="{e(src)}" width="150" style="border-radius:6px;display:block;margin-bottom:4px;" alt="">'
            for src in car.get("images", [])[:2]
        ) or '<span style="color:#999;">bez fotky</span>'

        badges = badge(car["category"], badge_bg) if badge_bg else ""
        badges += badge("SLEVA", "#dc2626") if car["status"] == "SLEVA" else badge("NOVÉ", "#2563eb")
        battery_color = "#16a34a" if car["battery_status"] == BATTERY_CONFIRMED else "#6b7280"
        battery_html = f'<b style="color:{battery_color};">{e(car["battery_status"])}</b>'

        price_html = f"<b>{fmt_num(car.get('price'), ' €')}</b>"
        if car.get("old_price"):
            diff = car["old_price"] - car["price"]
            price_html += (f'<br><s style="color:#999;">{fmt_num(car["old_price"], " €")}</s>'
                           f'<br><span style="color:#dc2626;">−{fmt_num(diff, " €")}</span>')

        f = car["features"]
        soh = e(car["soh_value"]) if car.get("soh_value") else tri_state(f["soh"])
        detail_color = "#16a34a" if car["detail_status"] == "OK" else "#dc2626"
        dealer = f'<br><span style="color:#666;">{e(car["dealer"])}</span>' if car.get("dealer") else ""
        llm_html = (
            f'<br><span style="font-size:12px;">LLM: {e(car["llm_comment"])}</span>'
            if car.get("llm_comment") else ""
        )
        score_source = "LLM nástroj" if car.get("score_source") == "llm_tool" else "lokální pravidla"
        rows.append(f"""
        <tr style="background:{row_bg};">
          <td {cell}>{images}</td>
          <td {cell}>{badges}<br><b>{e(car.get('title', ''))}</b>{dealer}<br>
            Země: <b>{e(car.get('country') or '?')}</b><br>
            Seller: <b>{e(car['seller_type'])}</b><br>
            Nájezd: {fmt_num(car.get('mileage'), ' km')}<br>
            1. registrace: {car.get('year') or '?'}<br>
            Výkon: {e(car.get('power') or '?')}</td>
          <td {cell} nowrap>{price_html}</td>
          <td {cell} nowrap>
            Tepelné čerpadlo: {tri_state(f['heat_pump'])}<br>
            11kW AC: {tri_state(f['ac_11kw'])}<br>
            Servisní historie: {tri_state(f['service_history'])}<br>
            SoH / certifikát: {soh}</td>
          <td {cell}>{battery_html}</td>
          <td {cell} align="center"><b style="font-size:18px;">{car['score']}/{MAX_SCORE}</b><br>
            <span style="color:{detail_color};font-size:12px;">detail: {e(car['detail_status'])}</span><br>
            <span style="font-size:12px;">scoring: {score_source}</span>{llm_html}</td>
          <td {cell}><a href="{e(car['url'])}" style="color:#2563eb;">Otevřít inzerát</a></td>
        </tr>""")

    head = 'style="padding:8px;text-align:left;background:#111827;color:#fff;font-size:13px;"'
    return f"""<!doctype html>
<html><body style="font-family:Arial,Helvetica,sans-serif;color:#111827;">
  <h2>Kia e-Niro 64 kWh – {len(cars)} nových / zlevněných nabídek</h2>
  <p style="color:#555;">Zdroj: AutoScout24 ({', '.join(c for c, v in COUNTRIES.items() if v['enabled'] and v['cy'])}).
     Filtry: od 150 kW, EZ 2020+, max. 120 000 km, bez deklarovaného poškození, prodejci i soukromníci.
     Hlášena jsou auta do {fmt_num(ALERT_MAX_PRICE, ' €')} nebo se skóre ≥ {ALERT_MIN_SCORE}
     (sledováno do {fmt_num(SEARCH_MAX_PRICE, ' €')}).<br>
     Skóre 0–{MAX_SCORE} je jen <b>priorita pro ruční prověření</b>, ne doporučení koupit.
     Body se dávají jen za potvrzené údaje; NEZJIŠTĚNO = v inzerátu neuvedeno, ověřit u prodejce.</p>
  <table cellspacing="0" cellpadding="0" style="border-collapse:collapse;width:100%;font-size:14px;">
    <tr>
      <th {head}>Fotky</th><th {head}>Vůz</th><th {head}>Cena</th><th {head}>Výbava / historie</th>
      <th {head}>Battery status</th><th {head}>Skóre</th><th {head}>Odkaz</th>
    </tr>
    {''.join(rows)}
  </table>
  <p style="color:#999;font-size:12px;">Vygenerováno {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}</p>
</body></html>"""


def resend_send(subject: str, html_body: str, require_from: bool = False) -> dict:
    """Odešle HTML e-mail přes Resend podle RESEND_API_KEY / TO_EMAIL / FROM_EMAIL."""
    import resend

    api_key = os.environ.get("RESEND_API_KEY")
    to_email = os.environ.get("TO_EMAIL")
    from_email = os.environ.get("FROM_EMAIL")
    missing = [name for name, value in (("RESEND_API_KEY", api_key), ("TO_EMAIL", to_email),
                                        ("FROM_EMAIL", from_email if require_from else "x")) if not value]
    if missing:
        raise RuntimeError(f"Chybí proměnné prostředí: {', '.join(missing)}")

    resend.api_key = api_key
    return resend.Emails.send({
        "from": from_email or "onboarding@resend.dev",
        "to": [to_email],
        "subject": subject,
        "html": html_body,
    })


def send_email(cars: list[dict]) -> None:
    tops = sum(1 for c in cars if c["category"] == "TOP NABÍDKA")
    subject = f"Kia e-Niro: {len(cars)} nabídek" + (f" ({tops}× TOP)" if tops else "")
    response = resend_send(subject, build_email_html(cars))
    log(f"E-mail odeslán: {response}")


def send_test_email() -> int:
    """--test-email: jen ověří Resend konfiguraci, bez scrapingu a bez seen_cars.json."""
    started = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")
    body = f"""<!doctype html>
<html><body style="font-family:Arial,Helvetica,sans-serif;color:#111827;">
  <h2>Kia e-Niro market watcher funguje.</h2>
  <p>Toto je testovací zpráva odeslaná přes Resend.</p>
  <p>Pokud tento e-mail vidíš, je správně nastaven:</p>
  <ul><li>RESEND_API_KEY</li><li>FROM_EMAIL</li><li>TO_EMAIL</li><li>odesílání z GitHub Actions.</li></ul>
  <p style="color:#999;font-size:12px;">Spuštěno: {html.escape(started)}</p>
</body></html>"""
    try:
        response = resend_send("Kia e-Niro scraper – test e-mailu", body, require_from=True)
    except RuntimeError as exc:  # chybějící proměnné
        log(f"CHYBA: {exc}. Nastav je v .env (lokálně) nebo v GitHub Secrets.")
        return 1
    except Exception as exc:  # odmítnutí Resendem (špatný klíč, neověřená doména, ...)
        log(f"CHYBA: Resend e-mail neodeslal: {type(exc).__name__}: {exc}")
        return 1
    log(f"Resend odpověď: {response}")
    log("Testovací e-mail úspěšně odeslán.")
    return 0


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def new_stats() -> dict:
    return {"per_country": {}, "country_errors": [], "before_dedup": 0, "unique": 0,
            "details_ok": 0, "details_timeout": 0, "details_error": 0}


def scrape(seen: dict, filters: dict, headful: bool, stats: dict, seed: bool = False) -> list[dict]:
    """Projde výsledky, aktualizuje `seen` a vrátí nová / zlevněná auta
    (všechna - o zařazení do e-mailu rozhoduje až `is_alert`).
    V režimu `seed` jen zapisuje do `seen`, detaily nenačítá."""
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    report: list[dict] = []

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=not headful, args=LAUNCH_ARGS)
        try:
            context = browser.new_context(**CONTEXT_OPTIONS)
            context.add_init_script(WEBDRIVER_JS)
            page = context.new_page()

            listings = fetch_search_results(page, filters, stats)
            stats["before_dedup"] = len(listings)
            listings, duplicates = deduplicate(listings)
            stats["unique"] = len(listings)
            log(f"Celkem {stats['before_dedup']} inzerátů před deduplikací")
            log(f"{stats['unique']} unikátních vozů")

            excluded: set[str] = set()
            for listing in listings:
                # 39kWh verze není relevantní: žádný scoring, e-mail ani záznam v seen.
                if listing["battery_status"] == BATTERY_WRONG:
                    log(f"VYŘAZENO: {wrong_battery_label(listing)} - {listing['title']}")
                    excluded.add(listing["id"])
                    seen.pop(listing["id"], None)
                    continue

                prev = seen.get(listing["id"])
                prev_price = prev.get("price") if isinstance(prev, dict) else prev
                price = listing.get("price")

                if prev is None:
                    listing["status"] = "NOVÉ"
                elif price is not None and prev_price is not None and price < prev_price:
                    listing["status"] = "SLEVA"
                    listing["old_price"] = prev_price
                else:
                    listing["status"] = None

                if listing["status"] and not seed:
                    log(f"  {listing['status']}: {listing['title']} ({fmt_num(price, ' €')}, "
                        f"{listing['country']}) - stahuji detail")
                    fetch_detail(page, listing, stats)
                    if listing["battery_status"] == BATTERY_WRONG:
                        log(f"VYŘAZENO: {wrong_battery_label(listing, listing.get('detail_text', ''))}")
                        excluded.add(listing["id"])
                        seen.pop(listing["id"], None)
                        continue
                    if listing.get("had_accident"):
                        log("    přeskočeno - podle detailu havarované")
                    else:
                        report.append(listing)

                seen[listing["id"]] = {
                    "price": price if price is not None else prev_price,
                    "title": listing.get("title"),
                    "url": listing.get("url"),
                    "country": listing.get("country"),
                    "dealer": listing.get("dealer"),
                    "seller_type": listing.get("seller_type"),
                    "first_seen": prev.get("first_seen", now) if isinstance(prev, dict) else now,
                    "last_seen": now,
                }

            # Duplicitní ID si pamatujeme taky, aby se neobjevily jako "nové".
            for dup_id, primary_id in duplicates.items():
                if primary_id in excluded:
                    seen.pop(dup_id, None)
                    continue
                prev = seen.get(dup_id)
                seen[dup_id] = dict(seen[primary_id], duplicate_of=primary_id,
                                    first_seen=prev.get("first_seen", now) if isinstance(prev, dict) else now)
            stats["wrong_battery"] = len(excluded)
        finally:
            browser.close()

    return report


def print_summary(report: list[dict], watched: list[dict], stats: dict) -> None:
    log("=" * 60)
    log("SOUHRN")
    for code, n in stats["per_country"].items():
        log(f"  {code}: {n} {plural_results(n)}")
    if stats["country_errors"]:
        log(f"  Země s chybou: {', '.join(stats['country_errors'])}")
    log(f"  Před deduplikací: {stats['before_dedup']}")
    log(f"  Unikátních vozů: {stats['unique']}")
    log(f"  Detailů načteno: {stats['details_ok']}")
    log(f"  Detailů s timeoutem: {stats['details_timeout']}"
        + (f" (jiná chyba: {stats['details_error']})" if stats["details_error"] else ""))
    log(f"  Splňuje ALERT (do e-mailu): {len(report)}")
    log(f"  Jen sledováno, bez alertu: {len(watched)}")
    log(f"  TOP NABÍDEK: {sum(1 for c in report if c['category'] == 'TOP NABÍDKA')}")
    log(f"  ZAJÍMAVÝCH: {sum(1 for c in report if c['category'] == 'ZAJÍMAVÉ')}")
    log(f"  Vyřazeno (baterie pod 60 kWh): {stats.get('wrong_battery', 0)}")
    log("=" * 60)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dry-run", action="store_true", help="neukládat stav a neposílat e-mail")
    parser.add_argument("--headful", action="store_true", help="zobrazit okno prohlížeče (debug)")
    parser.add_argument("--max-price", type=int, help="dočasně přepsat SEARCH_MAX_PRICE (test)")
    parser.add_argument("--seed", action="store_true",
                        help="uložit všechna nalezená auta do seen_cars.json bez e-mailu (před 1. ostrým během)")
    parser.add_argument("--seen-file", type=Path, help="jiný soubor stavu místo seen_cars.json (testy)")
    parser.add_argument("--test-email", action="store_true",
                        help="jen odešle testovací e-mail (má přednost, seen_cars.json nečte ani nemění)")
    llm_flags = parser.add_mutually_exclusive_group()
    llm_flags.add_argument("--llm", action="store_true",
                          help="vynutit LLM scoring, i s --dry-run (vyžaduje OPENAI_API_KEY)")
    llm_flags.add_argument("--no-llm", action="store_true", help="použít pouze lokální scoring")
    args = parser.parse_args()

    if args.test_email:
        load_dotenv(BASE_DIR / ".env")
        return send_test_email()

    global SEEN_FILE
    if args.seen_file:
        SEEN_FILE = args.seen_file.resolve()
        log(f"Soubor stavu: {SEEN_FILE}")

    load_dotenv(BASE_DIR / ".env")
    if args.llm and not args.seed and not os.environ.get("OPENAI_API_KEY"):
        log("CHYBA: --llm vyžaduje OPENAI_API_KEY v .env nebo GitHub Actions Secrets.")
        return 1
    use_llm = not args.no_llm and not args.seed and (
        args.llm or (not args.dry_run and bool(os.environ.get("OPENAI_API_KEY")))
    )
    if not args.seed:
        log("Scoring: LLM API + Python nástroj." if use_llm else "Scoring: lokální pravidla (bez LLM API).")
    seen = load_seen()
    filters = dict(SEARCH_FILTERS)
    if args.max_price:
        filters["priceto"] = str(args.max_price)
        log(f"Cenový limit přepsán na {fmt_num(args.max_price, ' €')}")
    stats = new_stats()

    # Při jakékoli chybě skončíme bez tracebacku a BEZ uložení stavu,
    # aby se nic neztratilo a příští běh to zkusil znovu.
    try:
        candidates = scrape(seen, filters, args.headful, stats, seed=args.seed)
    except Exception as exc:
        log(f"CHYBA při scrapingu: {exc}")
        return 1

    if args.seed:
        if args.dry_run:
            log(f"Seed + dry-run: {len(seen)} aut by se uložilo, nic neukládám.")
            return 0
        save_seen(seen)
        log(f"Seed hotov: uloženo {len(seen)} aut do {SEEN_FILE.name}, e-mail neodeslán.")
        return 0

    candidates = score_candidates(candidates, use_llm=use_llm)
    report = [c for c in candidates if is_alert(c)]
    watched = [c for c in candidates if not is_alert(c)]
    for car in report + watched:
        f = car["features"]
        log(f"{'ALERT' if car in report else 'sleduji'} [{car['score']}/{MAX_SCORE}] {car['title']} | "
            f"{fmt_num(car.get('price'), ' €')} | {fmt_num(car.get('mileage'), ' km')} | {car.get('country')} | "
            f"{car['seller_type']} | {car['status']} | WP {f['heat_pump']} | 11kW {f['ac_11kw']} | "
            f"servis {f['service_history']} | SoH {car.get('soh_value') or f['soh']} | "
            f"baterie {car['battery_status']} | detail {car['detail_status']}")
        if car.get("llm_comment"):
            log(f"  LLM: {car['llm_comment']}")
    print_summary(report, watched, stats)

    if args.dry_run:
        log("Dry-run: stav neuložen, e-mail neodeslán.")
        return 0

    if report:
        try:
            send_email(report)
        except Exception as exc:
            log(f"CHYBA při odesílání e-mailu: {exc} - stav neukládám, zkusí se to příště.")
            return 1
    else:
        log("Žádná nová ani zlevněná auta splňující ALERT - e-mail se neposílá.")

    save_seen(seen)
    log(f"Stav uložen ({len(seen)} aut v {SEEN_FILE.name}).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
