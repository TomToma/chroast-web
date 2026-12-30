"""
Chroast – aktualizace variants.json (data variant pro karty a detail produktu na webu Chroast).

Co dělá:
  1. Stáhne přes Shoptet Private API produkty e-shopu Chroast (viditelné i „jen přes adresu“) a hlavní ceník.
  2. Sestaví variants.json – stejný obsah jako scripts/build-variants.ts v repozitáři Chroast (převod 1 : 1).
  3. Porovná ho se souborem ve větvi `data` repozitáře TomToma/chroast-web na GitHubu.
     Když se data změnila, nahraje nový soubor (commit přes GitHub API) a promaže cache jsDelivr.
     Web ho bere z https://cdn.jsdelivr.net/gh/TomToma/chroast-web@data/variants.json

E-shop: Chroast – test 823520 (výchozí) nebo produkce 187438 (--eshop produkce).
Soubor je VEŘEJNÝ → jen hlavní ceník (ID 1), nic důvěrného (žádné jiné ceníky, nákupní ceny, sklad v kusech).

Spouštění (GitHub Actions, .github/workflows/variants.yml):
  - cron každých 15 minut (záloha) a z n8n po webhooku Shoptetu (okamžitá aktualizace přes workflow_dispatch),
  - python3 chroast_variants.py              ostrý běh (nahraje jen při změně)
  - python3 chroast_variants.py --dry-run    jen sestaví a porovná, nic nenahraje (uloží variants_CHROAST_<eshop>.json vedle skriptu)
  - --podrobne                               vypíše i nesrovnalosti v datech (pro klienta)

Proměnné (jen názvy): SHOPTET_TOKEN_TEST, SHOPTET_TOKEN_PROD, GITHUB_TOKEN_CHROAST
  - lokálně z .env v kořeni tohoto repozitáře (ne ze společného .env skriptů),
  - v GitHub Actions: SHOPTET_TOKEN_TEST ze Secrets, GITHUB_TOKEN_CHROAST = vestavěný token workflow.
"""
import argparse
import base64
import json
import math
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import requests
from dotenv import load_dotenv

# KONFIGURACE
ESHOPY = {  # --eshop → (číslo e-shopu, proměnná s tokenem, soubor ve větvi data)
    "test": ("823520", "SHOPTET_TOKEN_TEST", "variants.json"),
    "produkce": ("187438", "SHOPTET_TOKEN_PROD", "variants-produkce.json"),
}
ESHOP, TOKEN_PROMENNA, GITHUB_SOUBOR = ESHOPY["test"]   # přepíše se v main() podle --eshop
GITHUB_TOKEN_PROMENNA = "GITHUB_TOKEN_CHROAST"
GITHUB_REPO = "TomToma/chroast-web"
GITHUB_VETEV = "data"                                   # vlastní větev jen pro data (hlavní větev = kód motivu)

KATEGORIE_KAVA = "5f5ac7ec-3639-11ea-beb1-002590dad85e"  # VÝBĚROVÁ KÁVA (/kava/)
PRIPRAVA = {"/espresso/": "espresso", "/filtr/": "filtr", "/do-automatu/": "kancelar"}
PARAM_ZEME = "zeme-puvodu"
PARAM_ZPRACOVANI = "zpracovani"
PARAM_CHUT = "chut-2"
PARAM_PROFIL = "chutovy-profil"
PARAM_BARVA = "barva-2"
FOTKA_VELIKOST = "detail"
HLAVNI_CENIK = 1                                        # jen hlavní ceník – ostatní jsou důvěrné

API = "https://api.myshoptet.com"
PAUZA = 0.15                                            # drží se pod ~8 požadavků/s

ZDE = Path(__file__).resolve().parent
# Klíče Chroastu jsou jen v .env projektu Chroast – nemíchat se společným .env skriptů.
LOKALNI_ENV = ZDE.parents[1] / ".env"                  # kořen repozitáře Chroast
if LOKALNI_ENV.exists():
    load_dotenv(LOKALNI_ENV, override=False)

nesrovnalosti = []


def vyzaduj(nazev):
    hodnota = os.environ.get(nazev)
    if not hodnota:
        sys.exit(f"Chybí proměnná {nazev} v .env")
    return hodnota


SESSION = requests.Session()


def api(cesta):
    """GET na Shoptet API; při 429/5xx/timeoutu opakuje (jen GET)."""
    hlavicky = {"Shoptet-Private-API-Token": vyzaduj(TOKEN_PROMENNA), "Content-Type": "application/vnd.shoptet.v1.0"}
    for pokus in range(1, 6):
        try:
            r = SESSION.get(API + cesta, headers=hlavicky, timeout=60)
        except requests.RequestException:
            if pokus == 5:
                raise
            time.sleep(2 * pokus)
            continue
        if (r.status_code == 429 or r.status_code >= 500) and pokus < 5:
            ra = r.headers.get("Retry-After")
            cekej = 2 * pokus
            if ra:
                try:
                    cekej = max(1, float(ra))
                except ValueError:
                    try:
                        from email.utils import parsedate_to_datetime
                        cekej = max(1, (parsedate_to_datetime(ra) - datetime.now(timezone.utc)).total_seconds())
                    except (TypeError, ValueError):
                        pass
            time.sleep(cekej)
            continue
        data = r.json() if r.text else {}
        if not r.ok or data.get("errors"):
            chyby = "; ".join(f"{e.get('errorCode')}: {e.get('message')}" for e in data.get("errors") or [])
            raise RuntimeError(f"GET {cesta} → HTTP {r.status_code} {chyby}")
        return data
    raise RuntimeError(f"GET {cesta} – vyčerpány pokusy")


def cislo(x):
    """Jako Number() v JS + JSON: 390.00 → 390, 12.5 → 12.5."""
    f = float(x)
    return int(f) if f.is_integer() else f


def js_round(x):
    return math.floor(x + 0.5)


def gramy(text):
    """'250 g' → 250, '250g' → 250, '1 kg' → 1000, '1 000 g' → 1000, '5x1kg' → 5000"""
    t = re.sub(r"(\d)[\s\u00a0]+(?=\d{3}\b)", r"\1", text).replace(",", ".", 1)
    m = re.search(r"(?:(\d+)\s*x\s*)?(\d+(?:\.\d+)?)\s*(kg|g)\b", t, re.I)
    if not m:
        return None
    kusy = int(m.group(1)) if m.group(1) else 1
    return js_round(kusy * float(m.group(2)) * (1000 if m.group(3).lower() == "kg" else 1))


def vsechny_produkty(kategorie=None):
    out = []
    filtr = f"categoryGuid={kategorie}&" if kategorie else ""
    for viditelnost in ("visible", "detail-only"):
        strana = 1
        while True:
            r = api(f"/api/products?{filtr}visibility={viditelnost}&itemsPerPage=100&page={strana}")
            out.extend(r["data"]["products"])
            if strana >= ((r["data"].get("paginator") or {}).get("pageCount") or 1):
                break
            strana += 1
    return out


def nacti_hlavni_cenik():
    polozky = {}
    strana = 1
    while True:
        r = api(f"/api/pricelists/{HLAVNI_CENIK}?itemsPerPage=1000&page={strana}")
        for p in r["data"].get("pricelist") or []:
            polozky[p["code"]] = p
        if strana >= ((r["data"].get("paginator") or {}).get("pageCount") or 1):
            return polozky
        strana += 1
        time.sleep(PAUZA)


def akcni_cena(a):
    """Akční cena: API ji vrací jako objekt {price, fromDate, toDate} (null = bez omezení), starší
    odpovědi jako číslo/řetězec. Mimo platnost od–do (dny v Europe/Prague) se nepočítá."""
    if a is None or a == "":
        return None
    if not isinstance(a, dict):
        return cislo(a) or None
    dnes = datetime.now(ZoneInfo("Europe/Prague")).strftime("%Y-%m-%d")
    if a.get("fromDate") and str(a["fromDate"])[:10] > dnes:
        return None
    if a.get("toDate") and str(a["toDate"])[:10] < dnes:
        return None
    return cislo(a.get("price") or 0) or None


def cena_z_ceniku(p, g):
    zakladni = cislo(p["price"]["price"])
    akcni = akcni_cena(p["price"].get("actionPrice"))
    cena = akcni if akcni is not None else zakladni
    return {
        "cena": cena,
        "cenaPuvodni": zakladni if akcni else None,
        "cenaZaKg": js_round(cena / g * 1000) if g else None,
        "sDph": p.get("includingVat") is not False,
    }


def preved_variantu(v, nazev, merch, obrazky, hlavni_cenik):
    if not v.get("visible"):
        return None
    m = re.search(r"variantId=(\d+)", v.get("url") or "")
    price_id = int(m.group(1)) if m else 0
    if not price_id:
        nesrovnalosti.append(f"{nazev}: varianta {v.get('code')} nemá priceId v URL")
        return None
    label = " / ".join(str(p.get("paramValue")) for p in v.get("parameters") or []) or v.get("name") or ""
    mu = v.get("measureUnit")
    z_jednotky = None
    if mu and float(mu.get("packagingAmount") or 0) > 0 and re.fullmatch(r"g|kg", mu.get("packagingUnitName") or ""):
        z_jednotky = js_round(float(mu["packagingAmount"]) * (1000 if mu["packagingUnitName"] == "kg" else 1))
    g = None if merch else (z_jednotky if z_jednotky is not None else gramy(label))
    if not merch and g is None:
        nesrovnalosti.append(f"{nazev}: nelze přečíst gramáž z „{label}“")
    if not merch and g is not None and z_jednotky is None:
        nesrovnalosti.append(f"{nazev}: {v['code']} nemá vyplněné Množství v balení (gramáž z názvu)")
    if not merch and z_jednotky is not None and gramy(label) is not None and gramy(label) != z_jednotky:
        nesrovnalosti.append(f"{nazev}: {v['code']} název „{label}“ ≠ Množství v balení {mu['packagingAmount']} {mu['packagingUnitName']}")
    if not merch and re.search(r"\d(g|kg)\b", label, re.I):
        nesrovnalosti.append(f"{nazev}: hodnota „{label}“ bez mezery (sjednotit na „250 g“)")

    hlavni = hlavni_cenik.get(v["code"])
    if hlavni:
        zaklad = cena_z_ceniku(hlavni, g)
        if cislo(hlavni["price"]["price"]) != cislo(v["price"]):
            nesrovnalosti.append(f"{nazev}: {v['code']} cena produktu {v['price']} ≠ hlavní ceník {hlavni['price']['price']}")
    else:
        zaklad = cena_z_ceniku({"price": {"price": v["price"], "actionPrice": v.get("actionPrice")}, "includingVat": v.get("includingVat")}, g)
        nesrovnalosti.append(f"{nazev}: varianta {v['code']} chybí v hlavním ceníku")
    if zaklad["cena"] == 0:
        nesrovnalosti.append(f"{nazev}: {v['code']} má v hlavním ceníku cenu 0 – vynecháno")
        return None

    dostupnost = (v.get("availability") or {}).get("name") or ""
    out = {
        "priceId": price_id,
        "kod": v["code"],
        "label": re.sub(r"(\d)(g|kg)\b", r"\1 \2", label, count=1, flags=re.I),
        "gramy": g,
        **zaklad,
        "dostupnost": dostupnost,
        "skladem": (v.get("availability") or {}).get("id") == -1 or bool(re.search("skladem", dostupnost, re.I)),
    }
    if merch:
        fotka = None
        if v.get("image"):
            i = next((n for n, f in enumerate(obrazky) if f.get("name") == v["image"]), -1)
            fotka = None if i < 0 else i
        out["fotka"] = fotka
    return out


def prvni_radek(html):
    t = (html or "").replace("&nbsp;", " ")
    t = re.sub(r"<br\s*/?>|</p>|</div>", "\n", t, flags=re.I)
    t = re.sub(r"<[^>]+>", "", t)
    return next((x.strip() for x in t.split("\n") if x.strip()), "")


def sestav():
    hlavni_cenik = nacti_hlavni_cenik()
    kavy = {p["guid"] for p in vsechny_produkty(KATEGORIE_KAVA)}
    vysledek = {}
    for p in vsechny_produkty():
        d = api(f"/api/products/{p['guid']}?include=variantParameters,flags,filteringParameters,images,measureUnit")["data"]
        time.sleep(PAUZA)
        if not d.get("url"):
            continue
        url = urlparse(d["url"]).path
        obrazky = sorted(d.get("images") or [], key=lambda i: i.get("priority") or 0)
        fotky = [n for n in (next((c.get("name") for c in i.get("signedCdnNames") or [] if c.get("type") == FOTKA_VELIKOST), None) for i in obrazky) if n]
        priznaky = [f.get("title") for f in d.get("flags") or []]
        zaklad = {"guid": d["guid"], "nazev": d["name"], "url": url, "priznaky": priznaky, "fotky": fotky}
        prazdne = {"priprava": None, "chut": [], "tony": [], "zeme": []}
        varianty_vse = d.get("variants") or []
        fp = d.get("filteringParameters") or []

        if d["guid"] not in kavy:
            merch = any(x.get("paramIndex") == PARAM_BARVA for v in varianty_vse for x in v.get("parameters") or [])
            if merch:
                def poradi(v):
                    return next((x.get("valuePriority") or 0 for x in v.get("parameters") or [] if x.get("paramIndex") == PARAM_BARVA), 0)
                varianty = [x for x in (preved_variantu(v, d["name"], True, obrazky, hlavni_cenik) for v in sorted(varianty_vse, key=poradi)) if x]
                for v in varianty:
                    if v.get("fotka") is None:
                        nesrovnalosti.append(f"{d['name']}: varianta {v['kod']} ({v['label']}) nemá fotku")
                barvy = [v["label"] for v in varianty]
                if len(set(barvy)) < len(barvy):
                    nesrovnalosti.append(f"{d['name']}: barva je u víc variant („{', '.join(barvy)}“)")
                vysledek[url] = {"typ": "merch", **zaklad, **prazdne, "varianty": varianty}
            elif len([v for v in varianty_vse if v.get("visible")]) > 1:
                varianty = [x for x in (preved_variantu(v, d["name"], True, obrazky, hlavni_cenik) for v in varianty_vse) if x]
                for v in varianty:
                    if not v["dostupnost"]:
                        v["skladem"] = True
                vysledek[url] = {"typ": "varianty", **zaklad, **prazdne, "varianty": varianty}
            elif len(fotky) > 1:
                vysledek[url] = {"typ": "jine", **zaklad, **prazdne, "varianty": []}
            continue

        kat_url = urlparse((d.get("defaultCategory") or {}).get("url") or d["url"]).path
        kategorie = re.sub(r"^(/[^/]+/).*$", r"\1", kat_url)
        chut = [v.get("name") if v.get("name") is not None else v.get("value") for f in fp if f.get("code") == PARAM_CHUT for v in f.get("values") or []]
        radek = prvni_radek(d.get("shortDescription"))
        tony = [x.strip().lower() for x in radek.split("|") if x.strip()] if "|" in radek else []
        if not tony:
            nesrovnalosti.append(f"{d['name']}: krátký popis nezačíná chuťovými tóny („A | B | C“)")
        zeme = [{"kod": v.get("valueIndex"), "nazev": v.get("name")} for f in fp if f.get("code") == PARAM_ZEME for v in f.get("values") or []]
        hodnoty_zpr = next((f.get("values") or [] for f in fp if f.get("code") == PARAM_ZPRACOVANI), [])
        zpracovani = " a ".join(v["name"].lower() if i else v["name"] for i, v in enumerate(hodnoty_zpr)) or None

        chut_z_priznaku = [t for t in priznaky if re.search("sladk|ovocn|exoti", t or "", re.I)]
        if chut_z_priznaku and chut and not any(t in chut for t in chut_z_priznaku):
            nesrovnalosti.append(f"{d['name']}: příznak „{', '.join(chut_z_priznaku)}“ ≠ parametr Chuť „{', '.join(chut)}“")
        if not chut:
            nesrovnalosti.append(f"{d['name']}: chybí filtrovací parametr Chuť")
        if not zeme:
            nesrovnalosti.append(f"{d['name']}: chybí parametr Země původu")

        varianty = [x for x in (preved_variantu(v, d["name"], False, obrazky, hlavni_cenik) for v in varianty_vse) if x]
        varianty.sort(key=lambda v: v["gramy"] or 0)
        profil = [v.get("name") for v in next((f.get("values") or [] for f in fp if f.get("code") == PARAM_PROFIL), [])]
        vysledek[url] = {
            "typ": "kava", **zaklad,
            "priprava": PRIPRAVA.get(kategorie), "chut": chut, "tony": tony, "zeme": zeme,
            "zpracovani": zpracovani, "chutovyProfil": profil, "varianty": varianty,
        }
    return vysledek


# ── GitHub (Contents API) a jsDelivr ──
def gh(metoda, cesta, **kw):
    hlavicky = {"Authorization": f"Bearer {vyzaduj(GITHUB_TOKEN_PROMENNA)}", "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28"}
    return requests.request(metoda, f"https://api.github.com/repos/{GITHUB_REPO}{cesta}", headers=hlavicky, timeout=60, **kw)


def zajisti_vetev():
    """Vytvoří větev `data` z hlavní větve, když ještě neexistuje."""
    r = gh("GET", f"/git/ref/heads/{GITHUB_VETEV}")
    if r.status_code == 200:
        return False
    if r.status_code != 404:
        raise RuntimeError(f"GitHub: větev {GITHUB_VETEV} → HTTP {r.status_code}")
    hlavni = gh("GET", "").json()["default_branch"]
    sha = gh("GET", f"/git/ref/heads/{hlavni}").json()["object"]["sha"]
    r = gh("POST", "/git/refs", json={"ref": f"refs/heads/{GITHUB_VETEV}", "sha": sha})
    if r.status_code != 201:
        raise RuntimeError(f"GitHub: založení větve {GITHUB_VETEV} → HTTP {r.status_code}")
    return True


def soubor_na_githubu():
    """(obsah jako dict nebo None, sha souboru nebo None)"""
    r = gh("GET", f"/contents/{GITHUB_SOUBOR}", params={"ref": GITHUB_VETEV})
    if r.status_code == 404:
        return None, None
    if r.status_code != 200:
        raise RuntimeError(f"GitHub: čtení {GITHUB_SOUBOR} → HTTP {r.status_code}")
    j = r.json()
    if j.get("content"):
        obsah = base64.b64decode(j["content"]).decode("utf-8")
    else:  # soubor nad 1 MB – Contents API obsah nevrací, stáhne se přes download_url
        obsah = requests.get(j["download_url"], timeout=60).text
    return json.loads(obsah), j["sha"]


def nahraj(text, sha, popis):
    telo = {"message": popis, "content": base64.b64encode(text.encode("utf-8")).decode("ascii"), "branch": GITHUB_VETEV}
    if sha:
        telo["sha"] = sha
    r = gh("PUT", f"/contents/{GITHUB_SOUBOR}", json=telo)
    if r.status_code not in (200, 201):
        raise RuntimeError(f"GitHub: zápis {GITHUB_SOUBOR} → HTTP {r.status_code} {r.text[:200]}")


def purge():
    r = requests.get(f"https://purge.jsdelivr.net/gh/{GITHUB_REPO}@{GITHUB_VETEV}/{GITHUB_SOUBOR}", timeout=60)
    return r.ok


def main():
    global ESHOP, TOKEN_PROMENNA, GITHUB_SOUBOR
    ap = argparse.ArgumentParser(description="Aktualizace variants.json pro web Chroast")
    ap.add_argument("--dry-run", action="store_true", help="nic nenahrát, jen sestavit, porovnat a uložit vedle skriptu")
    ap.add_argument("--podrobne", action="store_true", help="vypsat nesrovnalosti v datech")
    ap.add_argument("--eshop", choices=ESHOPY, default="test", help="test (výchozí) nebo produkce")
    args = ap.parse_args()
    ESHOP, TOKEN_PROMENNA, GITHUB_SOUBOR = ESHOPY[args.eshop]

    produkty = sestav()
    data = {"vygenerovano": datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "zdroj": ESHOP, "produkty": produkty}
    text = json.dumps(data, ensure_ascii=False, separators=(",", ":"))

    pocet = lambda t: sum(1 for k in produkty.values() if k["typ"] == t)
    variant = sum(len(k["varianty"]) for k in produkty.values())
    souhrn = (f"{pocet('kava')} káv, {pocet('merch')} merch, {pocet('varianty')} s variantami, {pocet('jine')} jen fotky, "
              f"{variant} variant, {len(text.encode('utf-8')) / 1024:.1f} kB")

    if args.dry_run:
        vystup = ZDE / f"variants_CHROAST_{ESHOP}.json"
        vystup.write_text(text, encoding="utf-8")
        if os.environ.get(GITHUB_TOKEN_PROMENNA):
            puvodni, _ = soubor_na_githubu()
            zmena = "beze změny proti GitHubu" if puvodni and puvodni.get("produkty") == produkty else "ZMĚNA proti GitHubu"
        else:
            zmena = "bez GitHub tokenu – neporovnáno"
        print(f"DRY-RUN: {souhrn} → {vystup.name} ({zmena})")
    else:
        nova_vetev = zajisti_vetev()
        puvodni, sha = soubor_na_githubu()
        if puvodni and puvodni.get("produkty") == produkty and puvodni.get("zdroj") == ESHOP:
            print(f"Beze změny: {souhrn}")
        else:
            nahraj(text, sha, f"{GITHUB_SOUBOR}: aktualizace ze Shoptetu ({ESHOP})")
            ok = purge()
            print(f"Nahráno{' (nová větev ' + GITHUB_VETEV + ')' if nova_vetev else ''}: {souhrn}; "
                  f"jsDelivr cache {'promazána' if ok else 'NEPROMAZÁNA (projeví se do 12 h)'}")

    print(f"Nesrovnalosti v datech: {len(nesrovnalosti)}" + ("" if args.podrobne or not nesrovnalosti else " (vypíše --podrobne)"))
    if args.podrobne:
        for n in nesrovnalosti:
            print(f"  - {n}")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # Jenkins: nenulový exit code → job zčervená
        print(f"CHYBA: {e}", file=sys.stderr)
        sys.exit(1)
