"""Wochenzahlen von "Quiz um Fünf": schreibt den Auftrag fuer die Auswertung und liest das verschluesselte Ergebnis.

Die Zahlen holt das Repository selbst bei YouTube (tools/yt_queue.py, Auftragsart "analytics", nur lesend). Weil das Repository
oeffentlich ist, wird das Ergebnis nur verschluesselt abgelegt. Den Schluessel dazu erzeugt dieses Skript in einem privaten Ordner
AUSSERHALB des Repositorys; der private Schluessel wird nie eingecheckt und nie veroeffentlicht. Kanalzahlen gehoeren nie im
Klartext ins Repository - nur in die private Datenbank des Studios.

  1. python3 -I tools/quiz_zahlen.py auftrag <privater_ordner>     -> queue/zahlen_JJJJMMTT.json  (danach: git add queue, commit, push)
  2. warten, bis results/zahlen_JJJJMMTT.json auf main liegt        (git pull; meist ein bis zwei Minuten)
  3. python3 -I tools/quiz_zahlen.py lesen <privater_ordner>       -> Uebersicht + <privater_ordner>/wochenwerte.json (fuer die Datenbank)
Zusaetze: --id <name> (anderer Auftragsname), --tage 28 (Zeitraum der Abfrage).
Ein Auftrag je Tag; wiederholen nur mit neuem Namen (--id zahlen_JJJJMMTT_b). Nur Standardbibliothek und openssl.

Was YouTube ueber diesen Weg NICHT liefert: Impressionen und Klickrate der Vorschaubilder (nur in YouTube Studio sichtbar).
Die Zahlen hinken zwei bis drei Tage hinterher; "Aufrufe" zaehlen seit August 2026 schon das Anlaufen im Feed,
"echte" Aufrufe (engaged views) sind Zuschauer, die wirklich geschaut haben - mit denen wird hier gerechnet.
"""
import base64, json, os, re, statistics, subprocess, sys, tempfile
from datetime import date, timedelta
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
QUELLEN = {"SUBSCRIBER": "Startseite und Abo-Feed", "RELATED_VIDEO": "Vorgeschlagene Videos", "YT_SEARCH": "YouTube-Suche", "ADVERTISING": "Werbung",
           "SHORTS": "Shorts-Feed", "YT_CHANNEL": "Kanalseite", "EXT_URL": "Externe Seiten", "NO_LINK_OTHER": "Direkt oder unbekannt",
           "NOTIFICATION": "Benachrichtigungen", "PLAYLIST": "Playlists", "YT_OTHER_PAGE": "Andere YouTube-Seiten", "END_SCREEN": "Abspann",
           "SOUND_PAGE": "Shorts-Tonseite", "HASHTAGS": "Hashtags", "YT_PLAYLIST_PAGE": "Playlist-Seite", "CAMPAIGN_CARD": "Kampagnenkarte"}
ZIEL = {"stichtag": "2027-01-17", "aufrufe_je_folge": 150, "stunden_je_woche": 40, "untergrenze_aufrufe": 50}   # mit dem Nutzer am 03.12.2026 vereinbart

class Fehler(Exception):
    pass

def privat(ordner):
    d = Path(ordner).resolve()
    if d == REPO or REPO in d.parents: raise Fehler("Der private Ordner darf nicht im Repository liegen (der Schluessel wuerde sonst eingecheckt).")
    d.mkdir(parents=True, exist_ok=True); os.chmod(d, 0o700); return d

def ssl(*args, cwd=None):
    r = subprocess.run(["openssl", *args], cwd=cwd, capture_output=True, text=True)
    if r.returncode != 0: raise Fehler("openssl: " + (r.stderr.strip().splitlines() or ["Fehler"])[-1])

def optionen(argv):
    opt, pos = {}, []; it = iter(argv)
    for a in it:
        if a.startswith("--"): opt[a[2:]] = next(it, "")
        else: pos.append(a)
    return opt, pos

def ergebnisse():
    """Auftrag -> Video-Nummer, aus den Upload-Ergebnissen des Repositorys (oeffentliche Angaben)."""
    out = {}
    for p in sorted((REPO / "results").glob("qz_*.json")):
        if p.name.endswith(".fehler.json"): continue
        try:
            j = json.loads(p.read_text())
        except Exception:
            continue
        if re.fullmatch(r"[\w-]{11}", str(j.get("videoId", ""))): out[p.stem] = j["videoId"]
    return out

def nummer(jid):
    m = re.match(r"qz_(\d+)(?:_s(\d+))?", jid); return (int(m.group(1)), int(m.group(2) or 0)) if m else (0, 0)

def auftrag(ordner, opt):
    d = privat(ordner); heute = date.today()
    jid = opt.get("id") or f"zahlen_{heute:%Y%m%d}"
    if not re.fullmatch(r"zahlen_[\w]+", jid): raise Fehler("--id muss mit zahlen_ beginnen")
    if (REPO / "queue" / f"{jid}.json").exists(): raise Fehler(f"queue/{jid}.json gibt es schon - neuen Namen waehlen (--id {jid}_b)")
    priv, pub = d / f"{jid}_priv.pem", d / f"{jid}_pub.pem"
    ssl("genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:3072", "-out", str(priv)); os.chmod(priv, 0o600)
    ssl("pkey", "-in", str(priv), "-pubout", "-out", str(pub))
    erg = ergebnisse()
    lang = sorted((j for j in erg if nummer(j)[1] == 0), key=nummer, reverse=True)[:14]
    kurz = sorted((j for j in erg if nummer(j)[1] > 0), key=nummer, reverse=True)[:10]
    tage = int(opt.get("tage") or 28)
    job = {"id": jid, "type": "analytics", "von": (heute - timedelta(days=tage)).isoformat(), "bis": heute.isoformat(),
           "tage_von": (heute - timedelta(days=max(tage, 63))).isoformat(), "fokus": [erg[j] for j in lang + kurz], "pubkey": pub.read_text()}
    (REPO / "queue" / f"{jid}.json").write_text(json.dumps(job, ensure_ascii=False, indent=1) + "\n")
    print(f"Auftrag geschrieben: queue/{jid}.json ({len(lang)} Folgen und {len(kurz)} Shorts im Einzelnen). Schluessel liegt in {d} (bleibt dort).")
    print(f'Jetzt einreichen:  git -C {REPO} add queue/{jid}.json && git -C {REPO} commit -q -m "Auswertung: Wochenzahlen {heute:%d.%m.%Y}" && git -C {REPO} push -q origin HEAD:main')
    print(f"Dann warten, bis results/{jid}.json auf main liegt (git pull), und:  python3 -I {Path(__file__).resolve()} lesen {d}")

def entschluesseln(d, jid):
    res = REPO / "results" / f"{jid}.json"
    if not res.exists():
        f = REPO / "results" / f"{jid}.fehler.json"
        raise Fehler(f"results/{jid}.json fehlt" + (": " + json.loads(f.read_text()).get("error", "") if f.exists() else " - erst git pull, der Auftrag laeuft ein bis zwei Minuten"))
    priv = d / f"{jid}_priv.pem"
    if not priv.exists(): raise Fehler(f"Der private Schluessel {priv.name} liegt nicht in {d} - dieses Ergebnis kann nur der Lauf lesen, der den Auftrag geschrieben hat. Neuen Auftrag stellen.")
    j = json.loads(res.read_text()); t = Path(tempfile.mkdtemp())
    (t / "pw.enc").write_bytes(base64.b64decode(j["schluessel"])); (t / "daten.enc").write_bytes(base64.b64decode(j["daten"]))
    ssl("pkeyutl", "-decrypt", "-inkey", str(priv), "-pkeyopt", "rsa_padding_mode:oaep", "-pkeyopt", "rsa_oaep_md:sha256", "-in", "pw.enc", "-out", "pw", cwd=t)
    ziel = d / f"{jid}_roh.json"
    ssl("enc", "-d", "-aes-256-cbc", "-pbkdf2", "-iter", "100000", "-in", "daten.enc", "-out", str(ziel), "-pass", "file:pw", cwd=t)
    for f in t.iterdir(): f.unlink()
    os.chmod(ziel, 0o600); return json.loads(ziel.read_text())

def sekunden(iso):
    m = re.match(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", iso or ""); h, mi, s = (int(x or 0) for x in m.groups()) if m else (0, 0, 0)
    return h * 3600 + mi * 60 + s

def auswerten(roh):
    b = roh["berichte"]
    def zeilen(name, quelle=b):
        r = (quelle or {}).get(name) or {}
        return r.get("zeilen") or []
    videos = {v["id"]: v for v in roh.get("videos", [])}
    je = b.get("je_video") or {}
    echte = {z[0]: z[2] for z in zeilen("videos_echte_aufrufe")}
    zahl = {z[0]: z for z in zeilen("videos")}           # video, views, min, avgDur, avgPct, subs+, subs-, likes, comments, shares
    tage = [z for z in zeilen("tage")]                    # day, views, min, subs+, subs-
    mit = [z for z in tage if z[1] or z[2]]
    out = {"as_of": date.today().isoformat(), "zeitraum": roh.get("zeitraum"), "daten_bis": mit[-1][0] if mit else None,
           "abos": int(roh["kanal"]["statistics"].get("subscriberCount", 0))}
    lang365 = next((z[2] for z in zeilen("jahr_langformat") if z[0] == "videoOnDemand"), 0)
    out["stunden_365_lang"] = round(lang365 / 60, 1)
    if mit:
        ende = date.fromisoformat(mit[-1][0])
        def woche(a, e):
            w = [z for z in tage if a.isoformat() <= z[0] <= e.isoformat()]
            return {"von": a.isoformat(), "bis": e.isoformat(), "aufrufe": sum(z[1] for z in w), "stunden": round(sum(z[2] for z in w) / 60, 1), "abos_netto": sum(z[3] - z[4] for z in w)}
        out["woche"] = woche(ende - timedelta(days=6), ende); out["vorwoche"] = woche(ende - timedelta(days=13), ende - timedelta(days=7))
    g = (zeilen("gesamt") or [[0] * 9])[0]; ge = (zeilen("gesamt_echte_aufrufe") or [[0, 0]])[0]
    out["gesamt"] = {"aufrufe": g[0], "echte": ge[1], "stunden": round(g[1] / 60, 1), "dauer_s": g[2], "abos_plus": g[4], "abos_minus": g[5], "likes": g[6], "kommentare": g[7]}
    eq = {z[0]: z[2] for z in zeilen("quellen_echte_aufrufe")}
    out["quellen"] = {QUELLEN.get(z[0], z[0]): {"aufrufe": z[1], "echte": eq.get(z[0], 0), "minuten": z[2], "dauer_s": z[3], "anteil": round(z[4], 1)} for z in zeilen("quellen")}
    out["abonnenten_aufrufe"] = next((z[1] for z in zeilen("abo_status") if z[0] == "SUBSCRIBED"), 0)
    out["geraete"] = {z[0]: {"aufrufe": z[1], "minuten": z[2], "dauer_s": z[3]} for z in zeilen("geraete")}
    folgen, shorts = {}, {}
    for jid, vid in sorted(ergebnisse().items(), key=lambda x: nummer(x[0])):
        v = videos.get(vid)
        if not v: continue
        z = zahl.get(vid); d = sekunden(v.get("dauer")); online = (v.get("publishAt") or v.get("veroeffentlicht") or "")[:10]
        e = {"titel": v.get("titel"), "online": online, "status": v.get("status"), "zaehler": int((v.get("stat") or {}).get("viewCount") or 0),
             "aufrufe": z[1] if z else 0, "echte": echte.get(vid, 0), "minuten": z[2] if z else 0, "dauer_s": z[3] if z else 0, "anteil": round(z[4], 1) if z else 0}
        q = {x[0]: x[1] for x in zeilen("quellen", je.get(vid))}
        if q:
            e["werbung"] = q.get("ADVERTISING", 0); top = max(q, key=q.get); e["quelle"] = QUELLEN.get(top, top)
        k = zeilen("kurve", je.get(vid))                 # elapsedVideoTimeRatio, audienceWatchRatio, relativeRetentionPerformance
        if k and d:
            bei = lambda anteil: round(100 * min(k, key=lambda r: abs(r[0] - anteil))[1])
            e["nach30s"] = bei(min(0.5, 30 / d)); e["mitte"] = bei(0.5); e["ende"] = bei(0.95)
        (shorts if nummer(jid)[1] else folgen)[jid] = e
    out["folgen"] = folgen; out["shorts"] = shorts
    heute = date.today().isoformat()
    reif = [e["zaehler"] for e in folgen.values() if e["status"] == "public" and e["online"] and (date.today() - date.fromisoformat(e["online"])).days >= 4 and e["online"] >= (date.today() - timedelta(days=32)).isoformat() and not e.get("werbung")]
    out["messlatte"] = dict(ZIEL, aufrufe_je_folge_ist=round(statistics.median(reif)) if reif else None, folgen_gezaehlt=len(reif),
                            stunden_je_woche_ist=(out.get("woche") or {}).get("stunden"), tage_bis_stichtag=(date.fromisoformat(ZIEL["stichtag"]) - date.today()).days)
    return out

def drucken(w):
    p = print
    p(f"Wochenzahlen Quiz um Fünf - Stand {w['as_of']}, Daten bis {w['daten_bis']} (YouTube liefert zwei bis drei Tage verzoegert)")
    p(f"Abonnenten {w['abos']} | Langformat-Stunden der letzten 365 Tage: {w['stunden_365_lang']} (noetig 8.000 ab 01.02.2027) | Aufrufe von Abonnenten im Zeitraum: {w['abonnenten_aufrufe']}")
    for name in ("woche", "vorwoche"):
        x = w.get(name)
        if x: p(f"{name.capitalize():9} {x['von']} bis {x['bis']}: {x['aufrufe']} Aufrufe, {x['stunden']} Stunden, Abos netto {x['abos_netto']:+d}")
    m = w["messlatte"]
    p(f"Messlatte bis {m['stichtag']} (noch {m['tage_bis_stichtag']} Tage): {m['aufrufe_je_folge']} Aufrufe je Folge und {m['stunden_je_woche']} Stunden je Woche -> Stand: "
      f"{m['aufrufe_je_folge_ist']} Aufrufe (Median aus {m['folgen_gezaehlt']} Folgen, mind. 4 Tage online, ohne Werbung) und {m['stunden_je_woche_ist']} Stunden. Unter {m['untergrenze_aufrufe']} Aufrufen traegt das Format nicht.")
    g = w["gesamt"]
    p(f"Zeitraum {w['zeitraum'][0]} bis {w['zeitraum'][1]}: {g['aufrufe']} Aufrufe, davon {g['echte']} echte; {g['stunden']} Stunden; Abos +{g['abos_plus']}/-{g['abos_minus']}; {g['likes']} Likes, {g['kommentare']} Kommentare")
    p("Quellen (Aufrufe / echte / Minuten / mittlere Dauer / gesehen):")
    for n, q in sorted(w["quellen"].items(), key=lambda x: -x[1]["minuten"]):
        p(f"  {n:26} {q['aufrufe']:5} / {q['echte']:5} / {q['minuten']:5} min / {q['dauer_s']:4} s / {q['anteil']:5.1f} %")
    p("Geraete: " + ", ".join(f"{k} {v['aufrufe']} Aufrufe, {v['dauer_s']} s" for k, v in sorted(w["geraete"].items(), key=lambda x: -x[1]["minuten"])))
    def tabelle(titel, daten, kurz=False):
        if not daten: return
        p(titel); p("  Auftrag      online      Zaehler Aufrufe echte   Min  Dauer gesehen" + ("" if kurz else " nach30s Mitte Ende Werbung") + "  Titel")
        for jid, e in list(daten.items())[-16:]:
            pz = lambda k: f"{e[k]}%" if k in e else "-"
            extra = "" if kurz else f" {pz('nach30s'):>7} {pz('mitte'):>5} {pz('ende'):>4} {e.get('werbung', 0):7}"
            p(f"  {jid:12} {e['online']:10} {e['zaehler']:7} {e['aufrufe']:7} {e['echte']:5} {e['minuten']:5} {e['dauer_s']:5}s {e['anteil']:6.1f}%{extra}  {str(e['titel'])[:58]}")
    tabelle("Lange Folgen (Zaehler = oeffentlicher Stand heute; die uebrigen Spalten aus dem Zeitraum, verzoegert):", w["folgen"])
    tabelle("Quiz-Shorts:", w["shorts"], kurz=True)

def main(argv):
    if len(argv) < 3 or argv[1] not in ("auftrag", "lesen"): print(__doc__); return 0
    opt, pos = optionen(argv[2:])
    if not pos: raise Fehler("Privaten Ordner angeben (ausserhalb des Repositorys)")
    if argv[1] == "auftrag": auftrag(pos[0], opt); return 0
    d = privat(pos[0])
    jid = opt.get("id") or max((p.stem for p in (REPO / "results").glob("zahlen_*.json") if not p.name.endswith(".fehler.json") and (d / f"{p.stem}_priv.pem").exists()), default=None)
    if not jid: raise Fehler("Kein Ergebnis gefunden, zu dem in diesem Ordner ein Schluessel liegt - erst 'auftrag', einreichen, warten, git pull")
    w = auswerten(entschluesseln(d, jid))
    (d / "wochenwerte.json").write_text(json.dumps(w, ensure_ascii=False, indent=1) + "\n"); os.chmod(d / "wochenwerte.json", 0o600)
    drucken(w)
    print(f"Gespeichert: {d / 'wochenwerte.json'} (fuer die private Datenbank des Studios; nie ins Repository). Rohdaten: {d / (jid + '_roh.json')}")
    return 0

if __name__ == "__main__":
    try: sys.exit(main(sys.argv))
    except Fehler as e:
        print("FEHLER:", e); sys.exit(1)
