#!/usr/bin/env python3
"""Morgenbriefing: RSS -> gratis sprogmodel -> dansk tekst -> edge-tts MP3 -> statisk side.

Kører på GitHub Actions. Ingen betalte tjenester.
Respekterer robots.txt, inkl. sider der har fravalgt KI-adgang.
"""
import asyncio
import datetime as dt
import html
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.robotparser
from zoneinfo import ZoneInfo

import feedparser
import requests
import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
SITE = os.path.join(os.path.dirname(HERE), "site")
WORK = os.path.join(os.path.dirname(HERE), "work")
UA = "Morgenbriefing/1.0 (privat nyhedsoversigt med KI-opsummering; ikke-kommerciel)"
# Hvis en side blokerer en af disse KI-agenter, respekterer vi det og springer siden over.
AI_AGENTS = ["GPTBot", "ChatGPT-User", "ClaudeBot", "Claude-User", "anthropic-ai",
             "CCBot", "PerplexityBot", "Google-Extended", "Meta-ExternalAgent"]
TZ = ZoneInfo("Europe/Copenhagen")
NOW = dt.datetime.now(TZ)
UGEDAGE = ["mandag", "tirsdag", "onsdag", "torsdag", "fredag", "lørdag", "søndag"]
MAANEDER = ["januar", "februar", "marts", "april", "maj", "juni", "juli", "august",
            "september", "oktober", "november", "december"]
DATO = f"{UGEDAGE[NOW.weekday()]} den {NOW.day}. {MAANEDER[NOW.month - 1]} {NOW.year}"

CFG = yaml.safe_load(open(os.path.join(HERE, "config.yaml"), encoding="utf-8"))
SESSION = requests.Session()
SESSION.headers["User-Agent"] = UA


def log(*a):
    print(*a, flush=True)


def clean(s):
    s = re.sub(r"<[^>]+>", " ", s or "")
    return re.sub(r"\s+", " ", html.unescape(s)).strip()


# ───────────────────────── robots.txt ─────────────────────────
_robots = {}


def adgang(url):
    """(tilladt, grund). Afviser hvis robots.txt blokerer os ELLER KI-agenter."""
    p = urllib.parse.urlsplit(url)
    base = f"{p.scheme}://{p.netloc}"
    if base not in _robots:
        rp = urllib.robotparser.RobotFileParser()
        try:
            r = SESSION.get(base + "/robots.txt", timeout=15)
            if r.status_code in (401, 403):
                rp.disallow_all = True
            elif r.status_code >= 400:
                rp.parse([])
            else:
                rp.parse(r.text.splitlines())
        except Exception:
            rp.parse([])
        _robots[base] = rp
    rp = _robots[base]
    if not rp.can_fetch(UA, url):
        return False, "robots.txt tillader ikke adgang"
    for agent in AI_AGENTS:
        if not rp.can_fetch(agent, url):
            return False, "har fravalgt KI (robots.txt)"
    return True, ""


# ───────────────────────── RSS ─────────────────────────
def hent_feed(navn, url, max_timer):
    ok, grund = adgang(url)
    if not ok:
        return [], grund
    try:
        r = SESSION.get(url, timeout=20)
        if r.status_code != 200:
            return [], f"HTTP {r.status_code}"
        f = feedparser.parse(r.content)
    except Exception as e:
        return [], f"fejl: {str(e)[:60]}"
    if not f.entries:
        return [], "ingen artikler i feedet"
    items = []
    for e in f.entries[:30]:
        t = e.get("published_parsed") or e.get("updated_parsed")
        if t:
            when = dt.datetime(*t[:6], tzinfo=dt.timezone.utc)
            if NOW - when > dt.timedelta(hours=max_timer):
                continue
        titel = clean(e.get("title", ""))
        if not titel:
            continue
        items.append({"kilde": navn, "titel": titel,
                      "teaser": clean(e.get("summary", ""))[:350],
                      "link": e.get("link", "")})
        if len(items) >= 15:
            break
    return items, f"{len(items)} nye artikler" if items else "ingen nye artikler"


def hent_artikeltekst(url):
    """Hele artiklen – kun hvis siden tillader det. Betalingsmure respekteres (vi får kun det gratis)."""
    if not url:
        return ""
    ok, _ = adgang(url)
    if not ok:
        return ""
    try:
        import trafilatura
        r = SESSION.get(url, timeout=20)
        if r.status_code != 200:
            return ""
        txt = trafilatura.extract(r.text, include_comments=False, include_tables=False) or ""
        return txt[:3500]
    except Exception:
        return ""


# ───────────────────────── Sprogmodeller ─────────────────────────
BRUGT_MODEL = set()


def chat(messages, max_tokens=8000, temperature=0.4):
    fejl = []
    for p in CFG["udbydere"]:
        key = os.environ.get(p["noegle"], "").strip()
        if not key:
            continue
        for m in p["modeller"]:
            for forsoeg in range(3):
                try:
                    r = requests.post(
                        p["base_url"].rstrip("/") + "/chat/completions",
                        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                        json={"model": m, "messages": messages, "max_tokens": max_tokens,
                              "temperature": temperature},
                        timeout=240)
                    if r.status_code == 429 or r.status_code >= 500:
                        fejl.append(f"{p['navn']}/{m}: {r.status_code}")
                        time.sleep(15 * (forsoeg + 1))
                        continue
                    if r.status_code >= 400:
                        fejl.append(f"{p['navn']}/{m}: {r.status_code} {r.text[:100]}")
                        break
                    txt = r.json()["choices"][0]["message"].get("content") or ""
                    if len(txt.strip()) < 40:
                        fejl.append(f"{p['navn']}/{m}: tomt svar")
                        break
                    BRUGT_MODEL.add(f"{p['navn']} {m}")
                    return txt
                except Exception as e:
                    fejl.append(f"{p['navn']}/{m}: {str(e)[:80]}")
                    break
    raise RuntimeError("Ingen sprogmodel svarede:\n  " + "\n  ".join(fejl[-12:]))


def chat_json(messages, **kw):
    msgs = list(messages)
    for _ in range(3):
        txt = chat(msgs, **kw)
        m = re.search(r"\{.*\}", txt, re.S)
        if m:
            try:
                return json.loads(m.group(0))
            except json.JSONDecodeError:
                pass
        msgs = msgs + [{"role": "assistant", "content": txt},
                       {"role": "user", "content": "Det var ikke gyldig JSON. Svar KUN med gyldig JSON i det aftalte format."}]
    raise RuntimeError("Modellen leverede ikke gyldig JSON.")


SYSTEM = (
    "Du er redaktør og oplæser på et roligt, professionelt dansk morgenprogram i radioen. "
    "Du skriver på klart, enkelt og korrekt dansk til at blive læst højt. Korte sætninger. "
    "Neutral og saglig tone, ingen holdninger. Du opfinder ALDRIG fakta: navne, tal, citater og "
    "begivenheder må kun komme fra det materiale, du får. Baggrund må kun være almindeligt kendt "
    "og generel. Hvis materialet er tyndt, skriver du kortere frem for at gætte."
)


# ───────────────────────── Redaktion ─────────────────────────
def lav_afsnit(noegle, opsaet, items, allerede):
    if not items:
        return []
    liste = "\n".join(f"[{i}] ({it['kilde']}) {it['titel']} — {it['teaser']}" for i, it in enumerate(items))
    brugt = "\n".join(f"- {t}" for t in allerede) or "(ingen endnu)"
    valg = chat_json([
        {"role": "system", "content": SYSTEM},
        {"role": "user", "content":
            f"Afsnit: {opsaet['titel']}. Dato: {DATO}.\n"
            f"Her er nye overskrifter fra de seneste døgn:\n{liste}\n\n"
            f"Disse historier er allerede brugt i andre afsnit og må ikke gentages:\n{brugt}\n\n"
            f"Vælg de {opsaet['historier']} vigtigste historier om politik, samfund og økonomi "
            f"(ikke sport, kendte, kriminalitet uden samfundsbetydning eller underholdning). "
            f"Flere numre om SAMME begivenhed samles i én historie.\n"
            'Svar kun med JSON: {"valg": [[nr, nr], [nr], ...]}'}
    ], max_tokens=1500, temperature=0.2)
    grupper = []
    for g in valg.get("valg", [])[: opsaet["historier"]]:
        g = [int(x) for x in (g if isinstance(g, list) else [g]) if str(x).isdigit() and int(x) < len(items)]
        if g:
            grupper.append(g)

    materiale = []
    for n, g in enumerate(grupper):
        blok = [f"HISTORIE {n + 1}:"]
        for i in g[:3]:
            it = items[i]
            fuld = hent_artikeltekst(it["link"])
            blok.append(f"Kilde: {it['kilde']}\nOverskrift: {it['titel']}\nTeaser: {it['teaser']}"
                        + (f"\nArtikeltekst: {fuld}" if fuld else ""))
        materiale.append("\n".join(blok))
    if not materiale:
        return []

    svar = chat_json([
        {"role": "system", "content": SYSTEM},
        {"role": "user", "content":
            f"Skriv afsnittet »{opsaet['titel']}« til dagens briefing ({DATO}).\n\n"
            + "\n\n".join(materiale) +
            f"\n\nSkriv hver historie på ca. {opsaet['ord']} ord (kortere hvis materialet er tyndt). "
            "Struktur: hvad skete der, kort baggrund, og afslut med en sætning der starter med "
            "»Hvorfor er det vigtigt?« og forklarer betydningen. Oversæt alt til dansk. "
            "Første historie i afsnittet indledes naturligt, fx »Vi starter i …«.\n"
            'Svar kun med JSON: {"historier": [{"overskrift": "...", "tekst": "..."}]} '
            "i samme rækkefølge som ovenfor. Tekst uden markdown, afsnit adskilt med \\n."}
    ])
    ud = []
    for g, h in zip(grupper, svar.get("historier", [])):
        tekst = (h.get("tekst") or "").strip()
        if len(tekst) < 80:
            continue
        ud.append({"overskrift": (h.get("overskrift") or items[g[0]]["titel"]).strip(),
                   "tekst": tekst,
                   "kilder": [{"navn": items[i]["kilde"], "titel": items[i]["titel"], "link": items[i]["link"]}
                              for i in g]})
    return ud


def lav_forskning(items):
    if not items:
        return None
    liste = "\n".join(f"[{i}] ({it['kilde']}) {it['titel']} — {it['teaser']}" for i, it in enumerate(items))
    v = chat_json([{"role": "system", "content": SYSTEM},
                   {"role": "user", "content": f"Vælg ÉN interessant, ny forskningsnyhed, gerne med "
                    f"konkrete resultater og tal:\n{liste}\nSvar kun med JSON: {{\"nr\": 0}}"}],
                  max_tokens=300, temperature=0.3)
    try:
        it = items[int(v.get("nr", 0))]
    except Exception:
        it = items[0]
    fuld = hent_artikeltekst(it["link"])
    h = chat_json([{"role": "system", "content": SYSTEM},
                   {"role": "user", "content":
                    f"Skriv indslaget »Dagens forskning« på ca. 280 ord til at blive læst højt.\n"
                    f"Kilde: {it['kilde']}\nOverskrift: {it['titel']}\nTeaser: {it['teaser']}\n"
                    f"Artikeltekst: {fuld or '(ikke tilgængelig)'}\n\n"
                    "Forklar enkelt: hvem forskede, hvad undersøgte de, hvordan, de konkrete resultater og "
                    "tal, og hvad det betyder. Kun fakta fra materialet. Start med »Og nu til dagens forskning.«\n"
                    'Svar kun med JSON: {"overskrift": "...", "tekst": "..."}'}])
    if len(h.get("tekst", "")) < 80:
        return None
    return {"overskrift": h.get("overskrift", it["titel"]), "tekst": h["tekst"].strip(),
            "kilder": [{"navn": it["kilde"], "titel": it["titel"], "link": it["link"]}]}


def lav_rammer(afsnit):
    overskrifter = "\n".join(f"- [{s['titel']}] {h['overskrift']}" for s in afsnit for h in s["historier"])
    return chat_json([{"role": "system", "content": SYSTEM},
                      {"role": "user", "content":
                       f"Dagens briefing ({DATO}) indeholder disse historier:\n{overskrifter}\n\n"
                       "Skriv:\n1) »velkomst«: 70-100 ord. Start: »Godmorgen, og velkommen til dit morgenbriefing. "
                       f"Det er {DATO}.« Nævn kort de vigtigste emner.\n"
                       "2) »opsummering«: Start med »Og nu en kort opsummering.« Derefter én kort sætning pr. historie.\n"
                       "3) »afslutning«: én til to sætninger, venlig afrunding.\n"
                       'Svar kun med JSON: {"velkomst": "...", "opsummering": "...", "afslutning": "..."}'}])


# ───────────────────────── Lyd ─────────────────────────
async def _tts(tekst, sti):
    import edge_tts
    await edge_tts.Communicate(tekst, CFG["stemme"], rate=CFG.get("tempo", "+0%")).save(sti)


def tts(tekst, sti):
    for forsoeg in range(4):
        try:
            asyncio.run(_tts(tekst, sti))
            if os.path.getsize(sti) > 1000:
                return True
        except Exception as e:
            log(f"   TTS-fejl ({forsoeg + 1}): {e}")
            time.sleep(5 * (forsoeg + 1))
    return False


def stilhed(sek, sti):
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", "anullsrc=r=24000:cl=mono",
                    "-t", str(sek), "-c:a", "libmp3lame", "-b:a", "48k", sti], check=True)


def lav_lyd(dele):
    """dele: liste af (tekst, pause_foer_sek)."""
    os.makedirs(WORK, exist_ok=True)
    liste = []
    pauser = {}
    for n, (tekst, pause) in enumerate(dele):
        if pause:
            if pause not in pauser:
                pauser[pause] = os.path.join(WORK, f"pause_{pause}.mp3")
                stilhed(pause, pauser[pause])
            liste.append(pauser[pause])
        sti = os.path.join(WORK, f"del_{n:02d}.mp3")
        if not tts(tekst.replace("\\n", "\n"), sti):
            return None
        liste.append(sti)
    lst = os.path.join(WORK, "liste.txt")
    with open(lst, "w") as f:
        f.writelines(f"file '{p}'\n" for p in liste)
    ud = os.path.join(SITE, "briefing.mp3")
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", lst,
                    "-ac", "1", "-ar", "24000", "-b:a", "48k", ud], check=True)
    sek = float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", ud],
                               capture_output=True, text=True).stdout.strip() or 0)
    return round(sek / 60)


# ───────────────────────── Side ─────────────────────────
def esc(s):
    return html.escape(s or "", quote=True)


def afsnit_html(sid, titel, historier):
    arts = []
    for h in historier:
        ps = "".join(f"<p>{esc(p)}</p>" for p in re.split(r"\n+|\\n", h["tekst"]) if p.strip())
        kilder = " · ".join(f'<a href="{esc(k["link"])}" target="_blank" rel="noopener">{esc(k["navn"])}</a>'
                            for k in h.get("kilder", []) if k.get("link"))
        arts.append(f'<article><h3>{esc(h["overskrift"])}</h3>{ps}'
                    + (f'<p class="src">Kilder: {kilder}</p>' if kilder else "") + "</article>")
    h2 = f"<h2>{esc(titel)}</h2>" if titel else ""
    return f'<section id="{sid}" class="sec">{h2}{"".join(arts)}</section>'


def byg_side(rammer, afsnit, forskning, minutter, status):
    tpl = open(os.path.join(HERE, "template.html"), encoding="utf-8").read()
    nav, body = [], []
    body.append(f'<section class="sec intro"><article>'
                + "".join(f"<p>{esc(p)}</p>" for p in re.split(r"\n+|\\n", rammer.get("velkomst", "")) if p.strip())
                + "</article></section>")
    for s in afsnit:
        nav.append(f'<a href="#{s["id"]}">{esc(s["titel"])}</a>')
        body.append(afsnit_html(s["id"], s["titel"], s["historier"]))
    if forskning:
        nav.append('<a href="#forskning">Dagens forskning</a>')
        body.append(afsnit_html("forskning", "Dagens forskning", [forskning]))
    nav.append('<a href="#opsummering">Kort opsummering</a>')
    body.append(afsnit_html("opsummering", "Kort opsummering",
                            [{"overskrift": "", "tekst": rammer.get("opsummering", "") + "\n" + rammer.get("afslutning", "")}]))
    rows = "".join(f"<tr><td>{esc(n)}</td><td class='{ 'ok' if ok else 'no'}'>{esc(g)}</td></tr>"
                   for n, ok, g in sorted(status, key=lambda x: (not x[1], x[0])))
    player = (f'<audio controls preload="metadata" src="briefing.mp3?v={NOW:%Y%m%d}"></audio>'
              if minutter is not None else "<p>Lyden kunne ikke laves i dag – teksten står nedenfor.</p>")
    repl = {"{{DATO}}": esc(DATO[0].upper() + DATO[1:]), "{{MIN}}": str(minutter or "–"), "{{PLAYER}}": player,
            "{{NAV}}": "".join(nav), "{{BODY}}": "".join(body), "{{STATUS}}": rows,
            "{{MODEL}}": esc(", ".join(sorted(BRUGT_MODEL)) or "–"), "{{STEMME}}": esc(CFG["stemme"]),
            "{{TID}}": f"{NOW:%H:%M}"}
    for k, v in repl.items():
        tpl = tpl.replace(k, v)
    with open(os.path.join(SITE, "index.html"), "w", encoding="utf-8") as f:
        f.write(tpl)


# ───────────────────────── Kørsel ─────────────────────────
def main():
    os.makedirs(SITE, exist_ok=True)
    if not any(os.environ.get(p["noegle"]) for p in CFG["udbydere"]):
        sys.exit("Ingen API-nøgle fundet. Læg mindst GEMINI_API_KEY ind under Settings → Secrets → Actions.")

    max_timer = 78 if NOW.weekday() == 0 else 30  # mandag: hele weekenden med
    log(f"Morgenbriefing {DATO} – henter feeds (seneste {max_timer} timer)")
    status, pr_kat = [], {}
    for kat, feeds in CFG["feeds"].items():
        pr_kat[kat] = []
        for fd in feeds:
            items, grund = hent_feed(fd["navn"], fd["url"], max_timer)
            status.append((fd["navn"], bool(items), grund))
            log(f"  {'✓' if items else '·'} {fd['navn']}: {grund}")
            pr_kat[kat].extend(items)

    afsnit, brugt = [], []
    for noegle, opsaet in CFG["afsnit"].items():
        log(f"Skriver afsnit: {opsaet['titel']} ({len(pr_kat.get(noegle, []))} kandidater)")
        try:
            hist = lav_afsnit(noegle, opsaet, pr_kat.get(noegle, [])[:80], brugt)
        except Exception as e:
            log(f"  ! {e}")
            hist = []
        if hist:
            afsnit.append({"id": noegle, "titel": opsaet["titel"], "historier": hist})
            brugt += [h["overskrift"] for h in hist]
        time.sleep(4)

    if not afsnit:
        sys.exit("Ingen historier kunne skrives – se loggen ovenfor.")

    log("Skriver dagens forskning")
    try:
        forskning = lav_forskning(pr_kat.get("forskning", [])[:40])
    except Exception as e:
        log(f"  ! {e}")
        forskning = None

    log("Skriver velkomst og opsummering")
    rammer = lav_rammer(afsnit + ([{"titel": "Forskning", "historier": [forskning]}] if forskning else []))

    log("Laver lyd")
    dele = [(rammer["velkomst"], 0)]
    for s in afsnit:
        for i, h in enumerate(s["historier"]):
            dele.append((h["tekst"], CFG["pause_nyt_afsnit"] if i == 0 else CFG["pause_mellem_historier"]))
    if forskning:
        dele.append((forskning["tekst"], CFG["pause_nyt_afsnit"]))
    dele.append((rammer["opsummering"], CFG["pause_nyt_afsnit"]))
    dele.append((rammer.get("afslutning", ""), CFG["pause_mellem_historier"]))
    dele = [(t, p) for t, p in dele if t and t.strip()]
    try:
        minutter = lav_lyd(dele)
    except Exception as e:
        log(f"  ! Lyd fejlede: {e}")
        minutter = None

    byg_side(rammer, afsnit, forskning, minutter, status)
    log(f"Færdig. Model(ler): {', '.join(sorted(BRUGT_MODEL))}. Lyd: {minutter} min.")


if __name__ == "__main__":
    main()
