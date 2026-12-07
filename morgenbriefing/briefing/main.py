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
# Personlige KI-assistenter, der henter en side på en brugers vegne – samme slags brug som dette skript.
# Blokerer en side dem, springer vi siden helt over.
PERSONAL_AI = ["ChatGPT-User", "Claude-User", "Perplexity-User", "MistralAI-User"]
# Crawlere der indsamler tekst til træning af KI-modeller. Blokerer en side dem, bruger vi kun
# overskrift og teaser fra det offentlige RSS-feed – aldrig hele artiklen.
TRAINING_AI = ["GPTBot", "ClaudeBot", "anthropic-ai", "CCBot", "Google-Extended",
               "Meta-ExternalAgent", "PerplexityBot", "Applebot-Extended", "Bytespider"]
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


def adgang(url, fuldtekst=False):
    """(tilladt, grund). Overskrifter: kræver at robots.txt tillader os og personlige KI-assistenter.
    Hele artikler (fuldtekst=True): kræver desuden at siden ikke har fravalgt KI-træning."""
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
    for agent in PERSONAL_AI:
        if not rp.can_fetch(agent, url):
            return False, "har fravalgt KI-assistenter (robots.txt)"
    if fuldtekst or CFG.get("streng_ki_respekt"):
        for agent in TRAINING_AI:
            if not rp.can_fetch(agent, url):
                return False, "har fravalgt KI (robots.txt)"
    return True, ""


# ───────────────────────── RSS ─────────────────────────
def hent_feed(navn, url, max_timer, typ="rss"):
    ok, grund = adgang(url)
    if not ok:
        return [], grund
    try:
        r = SESSION.get(url, timeout=20)
        if r.status_code != 200:
            return [], f"HTTP {r.status_code}"
    except Exception as e:
        return [], f"fejl: {str(e)[:60]}"
    if typ == "html":
        return hent_forside(navn, url, r.text)
    f = feedparser.parse(r.content)
    if not f.entries:
        return [], "ingen artikler i feedet"
    friske, aeldre = [], []
    for e in f.entries[:40]:
        titel = clean(e.get("title", ""))
        if not titel:
            continue
        it = {"kilde": navn, "titel": titel, "teaser": clean(e.get("summary", ""))[:350],
              "link": e.get("link", "")}
        t = e.get("published_parsed") or e.get("updated_parsed")
        alder = (NOW - dt.datetime(*t[:6], tzinfo=dt.timezone.utc)) if t else dt.timedelta(0)
        if alder <= dt.timedelta(hours=max_timer):
            friske.append(it)
        elif alder <= dt.timedelta(hours=96):
            aeldre.append(it)
    items = friske[:15]
    if len(items) < 3:  # små feeds: tag de nyeste med, selv om de er lidt ældre
        items += aeldre[: 5 - len(items)]
    return items, f"{len(items)} nye artikler" if items else "ingen nye artikler"


def hent_forside(navn, url, side):
    """Til sider uden RSS: læs overskrifterne fra forsiden (kun hvis robots.txt tillader det)."""
    vaert = urllib.parse.urlsplit(url).netloc
    set_, items = set(), []
    for href, tekst in re.findall(r'<a\b[^>]*href="([^"#]+)"[^>]*>(.*?)</a>', side, re.S | re.I):
        titel = clean(tekst)
        link = urllib.parse.urljoin(url, html.unescape(href))
        p = urllib.parse.urlsplit(link)
        if p.netloc != vaert or len(titel) < 28 or len(titel) > 220 or link in set_:
            continue
        if p.path.count("/") < 2 and not re.search(r"\d{4,}", p.path):
            continue
        set_.add(link)
        items.append({"kilde": navn, "titel": titel, "teaser": "", "link": link})
        if len(items) >= 15:
            break
    return items, f"{len(items)} overskrifter fra forsiden" if items else "fandt ingen overskrifter"


def hent_artikeltekst(url):
    """Hele artiklen – kun hvis siden tillader det. Betalingsmure respekteres (vi får kun det gratis)."""
    if not url:
        return ""
    ok, _ = adgang(url, fuldtekst=True)
    if not ok:
        return ""
    try:
        import trafilatura
        r = SESSION.get(url, timeout=12)
        if r.status_code != 200:
            return ""
        txt = trafilatura.extract(r.text, include_comments=False, include_tables=False) or ""
        return txt[:1500]
    except Exception:
        return ""


# ───────────────────────── Sprogmodeller ─────────────────────────
BRUGT_MODEL = set()


_modelcache = {}
UDELUK = ["image", "tts", "audio", "live", "embed", "vision", "native", "computer", "robotics",
          "nano", "gemma", "guard", "whisper", "ocr", "moderation", "transcribe", "veo", "imagen", "aqa"]


def modeller_for(p, key):
    """Faste modeller fra config + aktuelle modeller, som udbyderen selv oplyser (så navneskift ikke knækker noget)."""
    if p["navn"] in _modelcache:
        return _modelcache[p["navn"]]
    liste = list(p.get("modeller") or [])
    soeg = p.get("soeg") or []
    if soeg:
        try:
            r = requests.get(p["base_url"].rstrip("/") + "/models",
                             headers={"Authorization": f"Bearer {key}"}, timeout=30)
            ids = [m.get("id", "").replace("models/", "") for m in r.json().get("data", [])]
            fundne = [i for i in ids if any(x in i.lower() for x in soeg)
                      and not any(x in i.lower() for x in UDELUK)]

            def rang(i):
                v = re.findall(r"(\d+(?:\.\d+)?)", i)
                ver = float(v[0]) if v else 0.0
                return (-ver, "lite" in i, "preview" in i or "exp" in i, len(i))
            fundne.sort(key=rang)
            liste += [i for i in fundne if i not in liste]
            log(f"  {p['navn']}: tilgængelige modeller → {', '.join(fundne[:6]) or 'ingen fundet'}")
        except Exception as e:
            log(f"  {p['navn']}: kunne ikke hente modelliste ({str(e)[:60]})")
    _modelcache[p["navn"]] = liste[:8]
    return _modelcache[p["navn"]]


START = time.time()
UDEN_EKSTRA = set()
DOED_UDBYDER = set()
_sidste_kald = [0.0]
_kvote_hits = {}
_svigt = {}


def svigt(m):
    _svigt[m] = _svigt.get(m, 0) + 1
    if _svigt[m] >= 3:
        DOEDE.add(m)
        log(f"    · {m} svarer ikke stabilt i dag – springes over resten af kørslen")


def chat(messages, max_tokens=8000, temperature=0.4):
    fejl = []
    for p in CFG["udbydere"]:
        key = os.environ.get(p["noegle"], "").strip()
        if not key or p["navn"] in DOED_UDBYDER:
            continue
        for m in modeller_for(p, key)[:4]:
            if m in DOEDE or p["navn"] in DOED_UDBYDER:
                continue
            ekstra = {} if m in UDEN_EKSTRA else dict(p.get("ekstra") or {})
            for forsoeg in range(2):
                # højst ét kald hvert 6. sekund – skåner gratis-grænserne
                vent = 6 - (time.time() - _sidste_kald[0])
                if vent > 0:
                    time.sleep(vent)
                _sidste_kald[0] = time.time()
                t0 = time.time()
                try:
                    r = requests.post(
                        p["base_url"].rstrip("/") + "/chat/completions",
                        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                        json={"model": m, "messages": messages, "max_tokens": max_tokens,
                              "temperature": temperature, **ekstra},
                        timeout=90)
                except Exception as e:
                    fejl.append(f"{p['navn']}/{m}: {str(e)[:80]}")
                    log(f"    · {p['navn']}/{m}: ingen forbindelse/timeout")
                    svigt(m)
                    break
                sek = int(time.time() - t0)
                kode, body = r.status_code, r.text[:300]
                if kode == 402 or "billing" in body.lower() and kode in (401, 403):
                    log(f"    · {p['navn']}: kræver aktiveret (gratis) plan – springer {p['navn']} over")
                    fejl.append(f"{p['navn']}: {kode} {body[:120]}")
                    DOED_UDBYDER.add(p["navn"])
                    break
                if kode == 429:
                    fejl.append(f"{p['navn']}/{m}: 429")
                    if "quota" in body.lower() or "exhaust" in body.lower():
                        DOEDE.add(m)
                        _kvote_hits[p["navn"]] = _kvote_hits.get(p["navn"], 0) + 1
                        log(f"    · {p['navn']}/{m}: kvote brugt op")
                        if _kvote_hits[p["navn"]] >= 2:
                            log(f"    · {p['navn']}: dagens gratis-kvote er brugt – skifter udbyder")
                            DOED_UDBYDER.add(p["navn"])
                        break
                    if forsoeg == 0:
                        log(f"    · {p['navn']}/{m}: for mange kald – venter 20s")
                        time.sleep(20)
                        continue
                    break
                if kode >= 500:
                    fejl.append(f"{p['navn']}/{m}: {kode}")
                    log(f"    · {p['navn']}/{m}: serveren er overbelastet ({kode})")
                    svigt(m)
                    if m in DOEDE:
                        break
                    if forsoeg == 0:
                        time.sleep(8)
                        continue
                    break
                if kode == 400 and "token" in body.lower() and max_tokens > 4000:
                    max_tokens = 4000
                    continue
                if kode == 400 and ekstra:
                    UDEN_EKSTRA.add(m)
                    ekstra = {}
                    continue
                if kode == 413:
                    fejl.append(f"{p['navn']}/{m}: for lang tekst")
                    log(f"    · {p['navn']}/{m}: teksten er for lang til denne model")
                    break
                if kode >= 400:
                    fejl.append(f"{p['navn']}/{m}: {kode} {body[:160]}")
                    log(f"    · {p['navn']}/{m}: fejl {kode}")
                    if kode in (400, 404):
                        DOEDE.add(m)
                    if kode in (401, 403):
                        DOED_UDBYDER.add(p["navn"])
                    break
                try:
                    txt = r.json()["choices"][0]["message"].get("content") or ""
                except Exception:
                    txt = ""
                if len(txt.strip()) < 5:
                    fejl.append(f"{p['navn']}/{m}: tomt svar")
                    log(f"    · {p['navn']}/{m}: tomt svar ({sek}s)")
                    break
                log(f"    ✓ {p['navn']}/{m} ({sek}s, {len(txt.split())} ord)")
                BRUGT_MODEL.add(f"{p['navn']} {m}")
                return txt
    raise RuntimeError("Ingen sprogmodel svarede (" + "; ".join(f.replace("\n", " ")[:90] for f in fejl[-4:]) + ")")


DOEDE = set()


def chat_json(messages, **kw):
    msgs = list(messages)
    for _ in range(2):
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
    items = items[:45]
    liste = "\n".join(f"[{i}] ({it['kilde']}) {it['titel']} — {it['teaser'][:180]}" for i, it in enumerate(items))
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
        for i in g[:2]:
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
    """Ét kald: første forskningsnyhed, hvor hele artiklen må læses; ellers den første."""
    if not items:
        return None
    it, fuld = items[0], ""
    for kand in items[:6]:
        tekst = hent_artikeltekst(kand["link"])
        if len(tekst) > 600:
            it, fuld = kand, tekst
            break
    h = chat_json([{"role": "system", "content": SYSTEM},
                   {"role": "user", "content":
                    f"Skriv indslaget »Dagens forskning« på ca. 280 ord til at blive læst højt, på dansk.\n"
                    f"Kilde: {it['kilde']}\nOverskrift: {it['titel']}\nTeaser: {it['teaser']}\n"
                    f"Artikeltekst: {fuld or '(ikke tilgængelig)'}\n\n"
                    "Forklar enkelt: hvem forskede, hvad undersøgte de, hvordan, de konkrete resultater og "
                    "tal, og hvad det betyder. Kun fakta fra materialet. Start med »Og nu til dagens forskning.«\n"
                    'Svar kun med JSON: {"overskrift": "...", "tekst": "..."}'}])
    if len(h.get("tekst", "")) < 80:
        return None
    return {"overskrift": h.get("overskrift", it["titel"]), "tekst": h["tekst"].strip(),
            "kilder": [{"navn": it["kilde"], "titel": it["titel"], "link": it["link"]}]}


def rammer_uden_model(afsnit):
    alle = [h for s_ in afsnit for h in s_["historier"]]
    emner = [s_["historier"][0]["overskrift"].rstrip(".") for s_ in afsnit if s_["historier"]][:4]
    return {"velkomst": f"Godmorgen, og velkommen til dit morgenbriefing. Det er {DATO}. "
                        f"I dag skal vi blandt andet høre om: " + "; ".join(emner) + ".",
            "opsummering": "Og nu en kort opsummering.\n" + "\n".join(h["overskrift"].rstrip(".") + "." for h in alle),
            "afslutning": "Det var dagens morgenbriefing. Tak fordi du lyttede, og hav en god dag."}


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


def edge(tekst, sti, forsoeg=2):
    for n in range(forsoeg):
        try:
            asyncio.run(asyncio.wait_for(_tts(tekst, sti), timeout=90))
            if os.path.getsize(sti) > 1000:
                return True
        except Exception as e:
            log(f"   Microsoft-stemme fejlede ({n + 1}): {str(e)[:90]}")
            time.sleep(4)
    return False


PIPER_MODEL = os.path.join(WORK, "da-nst_talesyntese-medium.onnx")


def piper(tekst, sti):
    """Reservestemme: kører helt lokalt, så den altid virker (lyder mere maskinel)."""
    if not os.path.exists(PIPER_MODEL):
        log("   Henter reservestemme (Piper)…")
        tar = os.path.join(WORK, "da.tar.gz")
        r = requests.get("https://github.com/rhasspy/piper/releases/download/v0.0.2/"
                         "voice-da-nst_talesyntese-medium.tar.gz", timeout=90)
        r.raise_for_status()
        open(tar, "wb").write(r.content)
        subprocess.run(["tar", "xzf", tar, "-C", WORK], check=True)
    wav = sti[:-4] + ".wav"
    subprocess.run([sys.executable, "-m", "piper", "-m", PIPER_MODEL, "--sentence_silence", "0.35", "-f", wav],
                   input=tekst.encode(), check=True, stderr=subprocess.DEVNULL)
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", wav, "-ac", "1", "-ar", "24000",
                    "-c:a", "libmp3lame", "-b:a", "48k", sti], check=True)
    return True


STEMME_BRUGT = [CFG["stemme"]]


def stilhed(sek, sti):
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", "anullsrc=r=24000:cl=mono",
                    "-t", str(sek), "-c:a", "libmp3lame", "-b:a", "48k", sti], check=True)


def lav_lyd(dele):
    """dele: liste af (tekst, pause_foer_sek). Microsoft-stemmen først; svigter den, laves det hele med Piper."""
    os.makedirs(WORK, exist_ok=True)
    pauser = {}
    t0 = time.time()

    def byg(motor):
        liste = []
        for n, (tekst, pause) in enumerate(dele):
            if pause:
                if pause not in pauser:
                    pauser[pause] = os.path.join(WORK, f"pause_{pause}.mp3")
                    stilhed(pause, pauser[pause])
                liste.append(pauser[pause])
            sti = os.path.join(WORK, f"{motor.__name__}_{n:02d}.mp3")
            if not motor(tekst.replace("\\n", "\n"), sti):
                return None
            if motor is edge and time.time() - t0 > 12 * 60:
                log("   Microsoft-stemmen er for langsom i dag – skifter til reservestemme")
                return None
            liste.append(sti)
        return liste

    liste = byg(edge)
    if liste is None:
        log("   Bruger reservestemmen (Piper) til hele briefingen")
        STEMME_BRUGT[0] = "Piper (reserve – Microsoft-stemmen svarede ikke)"
        liste = byg(piper)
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
            "{{MODEL}}": esc(", ".join(sorted(BRUGT_MODEL)) or "–"), "{{STEMME}}": esc(STEMME_BRUGT[0]),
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
            items, grund = hent_feed(fd["navn"], fd["url"], max_timer, fd.get("type", "rss"))
            status.append((fd["navn"], bool(items), grund))
            log(f"  {'✓' if items else '·'} {fd['navn']}: {grund}")
            pr_kat[kat].extend(items)

    afsnit, brugt = [], []
    budget = CFG.get("tidsbudget_minutter", 22) * 60
    for noegle, opsaet in CFG["afsnit"].items():
        if time.time() - START > budget:
            log(f"Tidsbudget brugt – springer {opsaet['titel']} over")
            continue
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
        if time.time() - START > budget + 300:
            raise RuntimeError("tidsbudget brugt")
        forskning = lav_forskning(pr_kat.get("forskning", [])[:40])
    except Exception as e:
        log(f"  ! {e}")
        forskning = None

    log("Skriver velkomst og opsummering")
    alle_afsnit = afsnit + ([{"titel": "Forskning", "historier": [forskning]}] if forskning else [])
    try:
        rammer = lav_rammer(alle_afsnit)
        if not rammer.get("velkomst") or not rammer.get("opsummering"):
            raise RuntimeError("ufuldstændigt svar")
    except Exception as e:
        log(f"  ! {e} – bruger enkel velkomst/opsummering")
        rammer = rammer_uden_model(alle_afsnit)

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
