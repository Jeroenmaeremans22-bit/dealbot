"""
DealBot - scant Pepper (NL/BE), mydealz (DE) en dealabs (FR) op prijsfouten, mega-kortingen en hete deals
en stuurt ze als pushmelding naar je gsm via Telegram.

Draait in de cloud (GitHub Actions, elke ~5 min) of lokaal op je pc.
Bedienen doe je vanop je gsm met Telegram-commando's (/help).

  python dealbot.py           -> 1 scan (zo draait het in de cloud)
  python dealbot.py --loop    -> blijft draaien op je pc
  python dealbot.py --test    -> testbericht naar Telegram
"""
import html
import json
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
from datetime import datetime
from zoneinfo import ZoneInfo
from pathlib import Path

import requests

BASE = Path(__file__).resolve().parent
CONFIG_FILE = BASE / "config.json"
STATE_FILE = BASE / "state.json"

NS = {"pepper": "http://www.pepper.com/rss"}
HEADERS = {"User-Agent": "Mozilla/5.0 (DealBot; personal RSS reader)"}
TZ = ZoneInfo("Europe/Brussels")   # ook correct op cloudservers (UTC)
EURO = r"€\s?(\d[\d.\s]*(?:,\d{1,2})?)"


# ------------------------------------------------------------------ helpers
def log(msg):
    print(f"[{datetime.now(TZ):%H:%M:%S}] {msg}", flush=True)


def load_json(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def save_json(path, data):
    path.write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")


def fix_mojibake(s):
    if s and ("Ã" in s or "â€" in s):
        try:
            return s.encode("latin-1").decode("utf-8")
        except Exception:
            pass
    return s


def strip_html(s):
    s = re.sub(r"<[^>]+>", " ", s or "")
    return re.sub(r"\s+", " ", html.unescape(s)).strip()


def parse_euro(s):
    """'€1.299,99' -> 1299.99 ; '€8,49' -> 8.49 ; 'GRATIS' -> 0"""
    if not s:
        return None
    if "gratis" in s.lower():
        return 0.0
    m = re.search(r"(\d{1,3}(?:[.\s]\d{3})*(?:,\d{1,2})?|\d+(?:[.,]\d{1,2})?)", s)
    if not m:
        return None
    num = m.group(1).replace(" ", "")
    if "," in num:
        num = num.replace(".", "").replace(",", ".")
    elif re.fullmatch(r"\d{1,3}(\.\d{3})+", num):
        num = num.replace(".", "")
    try:
        return float(num)
    except ValueError:
        return None


def find_discount(text, price):
    """'-70%', '70% korting', 'normaal €X', 'van €X voor €Y' -> kortingspercentage."""
    best = 0
    for m in re.finditer(r"[-−–]\s?(\d{2})\s?%|(\d{2})\s?%\s?(?:korting|off|goedkoper|rabatt|reduziert|de réduction|de remise)", text, re.I):
        pct = int(m.group(1) or m.group(2))
        if pct <= 95:
            best = max(best, pct)
    m = re.search(r"(?:normaal|adviesprijs|elders|was|van|statt|uvp|au lieu de)\s*(?:prijs)?\s*:?\s*" + EURO, text, re.I)
    if m:
        old = parse_euro(m.group(1))
        if old and price is not None and 0 <= price < old:
            best = max(best, round((1 - price / old) * 100))
    return best


# ------------------------------------------------------------------ bronnen
def fetch_feed(url):
    r = requests.get(url, headers=HEADERS, timeout=20)
    r.raise_for_status()
    return parse_feed(r.content)


def parse_feed(xml_bytes):
    root = ET.fromstring(xml_bytes)
    items = []
    for it in root.iter("item"):
        title = fix_mojibake((it.findtext("title") or "").strip())
        desc = fix_mojibake(strip_html(it.findtext("description") or ""))
        link = (it.findtext("link") or "").strip()
        guid = (it.findtext("guid") or link).strip()
        mer = it.find("pepper:merchant", NS)
        merchant = (mer.get("name") if mer is not None else "") or ""
        price_txt = (mer.get("price") if mer is not None else "") or ""
        temp = None
        m = re.match(r"\s*(-?\d+)\s*°\s*-\s*(.*)", title)
        if m:
            temp, title = int(m.group(1)), m.group(2)
        items.append({"id": guid, "title": title, "desc": desc, "link": link,
                      "merchant": merchant, "price_txt": price_txt,
                      "price": parse_euro(price_txt), "temp": temp})
    return items


# ------------------------------------------------------------------ filters
LOCAL_RE = re.compile(r"\blokaa?l\b|\blokale\b|\bin de winkel\b|\bfiliaal\b|\boffline\b|\bin der filiale\b"
                      r"|\ben magasin\b|\[local\]|\bmagasin physique\b", re.I)


def is_relevant_location(item, cfg, feed):
    """Online deals altijd; lokale winkeldeals enkel in je buurt of België.
    Duitse/Franse feeds: enkel winkels die naar België leveren of digitaal zijn."""
    text = f"{item['title']} {item['desc'][:300]}".lower()
    merchant = item["merchant"].lower()
    if feed.get("country", "nl") != "nl":
        if LOCAL_RE.search(text):
            return False
        hay = f"{merchant} {item['title'].lower()}"
        return any(ok.lower() in hay for ok in cfg["foreign_ok_merchants"])
    in_be = any(w in text for w in ("belgi", "(be)", " be ", ".be"))
    if merchant in {m.lower() for m in cfg["nl_only_merchants"]} and not in_be:
        return False
    if LOCAL_RE.search(text):
        return in_be or any(p.lower() in text for p in cfg["nearby_places"])
    return True


def classify(item, feed, s, cfg):
    text = f"{item['title']} {item['desc']}"
    low = text.lower()
    disc = find_discount(text, item["price"])
    if feed["type"] == "error" or any(k in low for k in cfg["error_keywords"]):
        return "🚨 PRIJSFOUT", f"~{disc}% korting" if disc else "gemeld als prijsfout"
    hit = next((w for w in s.get("watch", []) if w.lower() in low), None)
    if hit:
        return "👀 VOLGLIJST", f"'{hit}'" + (f" · ~{disc}% korting" if disc else "")
    if disc >= s["min_discount_pct"]:
        return "💸 MEGA-KORTING", f"~{disc}% korting"
    if item["temp"] is not None and item["temp"] >= s["min_temperature"] * feed.get("temp_factor", 1):
        return "🔥 HETE DEAL", f"{item['temp']}° (community-score)"
    if s["include_free"] and item["price"] == 0 and "gratis" in low \
            and not any(k in low for k in cfg["free_ignore"]):
        return "🎁 GRATIS", "gratis"
    return None


# ------------------------------------------------------------------ telegram
class Telegram:
    def __init__(self, token, chat_id):
        self.token, self.chat_id = token, chat_id

    def call(self, method, **params):
        try:
            r = requests.post(f"https://api.telegram.org/bot{self.token}/{method}",
                              data=params, timeout=20)
            return r.json()
        except Exception as e:
            log(f"Telegram onbereikbaar: {e}")
            return {}

    def send(self, text, preview=True):
        res = self.call("sendMessage", chat_id=self.chat_id, text=text, parse_mode="HTML",
                        disable_web_page_preview="false" if preview else "true")
        if not res.get("ok"):
            log(f"Telegram-fout: {res}")


HELP = ("<b>DealBot commando's</b>\n"
        "/status - instellingen bekijken\n"
        "/pauze - meldingen uit\n"
        "/hervat - meldingen aan\n"
        "/korting 60 - min. kortings-% voor een melding\n"
        "/temp 400 - min. Pepper-temperatuur (°) voor hete deals\n"
        "/gratis aan|uit - gratis dingen melden\n"
        "/stil 23 7 - geen meldingen tussen 23u en 7u (/stil uit)\n"
        "/volg monster energy - elke deal op dit product melden\n"
        "/vergeet monster energy - van je volglijst halen\n"
        "/lijst - je volglijst bekijken")


def handle_commands(tg, state):
    """Leest commando's die je vanop je gsm stuurde en past instellingen aan."""
    s = state["settings"]
    res = tg.call("getUpdates", offset=state.get("update_offset", 0), timeout=0)
    for upd in res.get("result", []):
        state["update_offset"] = upd["update_id"] + 1
        msg = upd.get("message") or {}
        chat = str(msg.get("chat", {}).get("id", ""))
        if not tg.chat_id and chat:           # eerste bericht = jouw chat
            tg.chat_id = state["chat_id"] = chat
            tg.send("👋 Gekoppeld! Je krijgt hier vanaf nu deals.\n\n" + HELP)
            continue
        if chat != str(tg.chat_id):
            continue                           # vreemden negeren
        parts = (msg.get("text") or "").strip().split()
        if not parts:
            continue
        cmd, args = parts[0].lower().split("@")[0], parts[1:]
        num = int(args[0]) if args and args[0].isdigit() else None
        if cmd == "/pauze":
            s["paused"] = True; tg.send("⏸ Gepauzeerd.")
        elif cmd == "/hervat":
            s["paused"] = False; tg.send("▶️ Meldingen staan aan.")
        elif cmd == "/korting" and num:
            s["min_discount_pct"] = num; tg.send(f"OK, melding vanaf {num}% korting.")
        elif cmd == "/temp" and num:
            s["min_temperature"] = num; tg.send(f"OK, hete deals vanaf {num}°.")
        elif cmd == "/gratis" and args:
            s["include_free"] = args[0].lower() == "aan"
            tg.send(f"Gratis deals: {'aan' if s['include_free'] else 'uit'}.")
        elif cmd == "/stil" and args:
            if args[0].lower() == "uit":
                s["quiet"] = None; tg.send("Stille uren uit.")
            elif len(args) == 2 and all(a.isdigit() for a in args):
                s["quiet"] = [int(args[0]), int(args[1])]
                tg.send(f"Stil van {args[0]}u tot {args[1]}u.")
        elif cmd == "/volg" and args:
            w = " ".join(args).lower()
            if w not in s["watch"]:
                s["watch"].append(w)
            tg.send(f"👀 Ik volg nu: <b>{html.escape(w)}</b>")
        elif cmd == "/vergeet" and args:
            w = " ".join(args).lower()
            s["watch"] = [x for x in s["watch"] if x != w]
            tg.send(f"Niet meer gevolgd: {html.escape(w)}")
        elif cmd == "/lijst":
            tg.send("👀 <b>Volglijst</b>\n" + ("\n".join(f"• {html.escape(x)}" for x in s["watch"]) or "(leeg)"))
        elif cmd == "/status":
            q = s.get("quiet")
            tg.send(f"<b>Status</b>: {'⏸ gepauzeerd' if s['paused'] else '▶️ actief'}\n"
                    f"Korting ≥ {s['min_discount_pct']}%\nHete deals ≥ {s['min_temperature']}°\n"
                    f"Gratis: {'aan' if s['include_free'] else 'uit'}\n"
                    f"Stil: {f'{q[0]}u-{q[1]}u' if q else 'uit'}\n"
                    f"Laatste scan: {state.get('last_scan', '-')}\n"
                    f"Meldingen gestuurd: {state.get('sent_total', 0)}")
        else:
            tg.send(HELP)


def is_quiet(s):
    q = s.get("quiet")
    if not q:
        return False
    h = datetime.now(TZ).hour
    return (q[0] <= h < q[1]) if q[0] < q[1] else (h >= q[0] or h < q[1])


# ------------------------------------------------------------------ scan
def scan(cfg, state, tg):
    s = state["settings"]
    seen = state["seen"]
    first_run = not seen
    queue = state.setdefault("queue", [])
    ok = 0
    known = state.setdefault("known_feeds", [])
    for feed in cfg["feeds"]:
        new_feed = feed["name"] not in known      # nieuwe bron: eerst stil inlezen
        try:
            items = fetch_feed(feed["url"])
            ok += 1
            if new_feed:
                known.append(feed["name"])
        except Exception as e:
            log(f"Feed '{feed['name']}' mislukt: {e}")
            continue
        for item in items:
            if item["id"] in seen:
                continue
            seen[item["id"]] = int(time.time())
            if first_run or new_feed or not is_relevant_location(item, cfg, feed):
                continue
            hit = classify(item, feed, s, cfg)
            if hit:
                flag = feed.get("flag", "")
                log(f"{hit[0]} {flag}: {item['title'][:70]}")
                queue.append([item, f"{hit[0]} {flag}".strip(), hit[1]])

    # waarschuw 1x als alle feeds een half uur onbereikbaar zijn
    state["fails"] = 0 if ok else state.get("fails", 0) + 1
    if state["fails"] == 6 and tg.chat_id:   # 6 x 5 min
        tg.send("⚠️ DealBot kan de dealsites al een half uur niet bereiken. Ik probeer verder.")

    # versturen (tenzij pauze of stille uren; dan blijft het in de wachtrij)
    if not s["paused"] and not is_quiet(s) and tg.chat_id:
        for item, label, reason in queue[:20]:
            shop = f" @ {item['merchant']}" if item["merchant"] else ""
            tg.send(f"<b>{label}</b>\n{html.escape(item['title'])}\n"
                    f"💶 {html.escape(item['price_txt'] or '?')}{html.escape(shop)} · "
                    f"{html.escape(reason)}\n{item['link']}")
            state["sent_total"] = state.get("sent_total", 0) + 1
            time.sleep(1)
        state["queue"] = []
    elif s["paused"]:
        state["queue"] = []        # bij pauze niets opsparen
    state["queue"] = state["queue"][-30:]

    cutoff = time.time() - 14 * 86400
    state["seen"] = {k: v for k, v in seen.items() if v >= cutoff}
    state["last_scan"] = f"{datetime.now(TZ):%d/%m %H:%M}"
    if first_run:
        log("Eerste run: bestaande deals overgeslagen, vanaf nu enkel nieuwe.")


def main():
    cfg = load_json(CONFIG_FILE, {})
    token = os.environ.get("TELEGRAM_TOKEN") or cfg.get("telegram_token", "")
    if not token or token.startswith("PLAK"):
        sys.exit("Geen Telegram-token. Zet TELEGRAM_TOKEN (cloud) of vul config.json in (pc).")

    state = load_json(STATE_FILE, {})
    state.setdefault("seen", {})
    state.setdefault("settings", dict(cfg["defaults"]))
    for k, v in cfg["defaults"].items():
        state["settings"].setdefault(k, v)
    chat_id = os.environ.get("TELEGRAM_CHAT_ID") or state.get("chat_id") or cfg.get("telegram_chat_id")
    tg = Telegram(token, chat_id)

    if "--test" in sys.argv:
        handle_commands(tg, state)
        if tg.chat_id:
            tg.send("✅ DealBot werkt!")
        else:
            print("Stuur eerst /start naar je bot in Telegram en probeer opnieuw.")
        save_json(STATE_FILE, state)
        return

    while True:
        handle_commands(tg, state)
        scan(cfg, state, tg)
        save_json(STATE_FILE, state)
        log(f"Scan klaar. Status: {'pauze' if state['settings']['paused'] else 'actief'}")
        if "--loop" not in sys.argv:
            break
        for _ in range(cfg.get("loop_minutes", 10) * 6):   # commando's snel oppikken
            time.sleep(10)
            handle_commands(tg, state)
            save_json(STATE_FILE, state)


if __name__ == "__main__":
    main()
