"""Laedt eingereihte Videos zu YouTube hoch. Laeuft in GitHub Actions; die Zugangsdaten kommen aus den Repository-Secrets
YT_CLIENT_ID, YT_CLIENT_SECRET, YT_REFRESH_TOKEN und werden nie ausgegeben.

Auftrag: queue/<id>.json = {"id", "branch", "video", "thumb", "sha256", "when", "meta": {"title", "description", "tags", "categoryId", "lang"}}
  branch = Branch dieses Repositorys, in dem Video und Vorschaubild liegen (Standard: handoff-quiz)
  when = ISO-Zeit mit Versatz (wird zu diesem Termin oeffentlich; liegt sie schon in der Vergangenheit: sofort oeffentlich),
         "sofort" (sofort oeffentlich) oder "privat" (bleibt privat, fuer Tests)
Die Mediendateien holt das Skript selbst aus dem genannten Branch. Nummerierte Branches (handoff-quiz-...) werden geloescht,
sobald kein offener Auftrag mehr Dateien daraus braucht, damit das Repository klein bleibt. Eine Folge und ihre Quiz-Shorts
(Auftraege qz_NNN, qz_NNN_s1, qz_NNN_s2 ...) liegen gemeinsam auf einem Branch; die Shorts gehoeren fuer das Fragen-Archiv zur Folge qz_NNN.
Nur Vorschaubild setzen: {"id", "type": "thumbnail", "videoId", "branch", "thumb"}
Fragen-Archiv: Zu jedem Video-Auftrag, der oeffentlich wird, muss archiv/<Folge>.json vorliegen (tools/quiz_archiv.py export).
  Der Eintrag wird vor dem Upload gegen alle frueheren Folgen geprueft; bei einer Dopplung wird nichts hochgeladen.
  Nur diese Pruefung, ohne Upload: {"id", "type": "archivprobe", "episode": "qz_NNN"} -> Ergebnis mit "archiv": "ok" oder "gesperrt" samt Grund.
Zahlen des Kanals lesen (nur lesend): {"id", "type": "analytics", "von": "JJJJ-MM-TT", "bis": "JJJJ-MM-TT", "fokus": [Video-IDs], "pubkey": "<PEM>"}
  (Auftrag schreiben und Ergebnis lesen: tools/quiz_zahlen.py)
  Das Ergebnis wird nie im Klartext abgelegt (das Repository ist oeffentlich): Es wird mit dem mitgegebenen oeffentlichen Schluessel
  verschluesselt, nur wer den privaten Schluessel hat, kann es lesen. Ohne "pubkey" wird nichts abgefragt.
Oeffentliche Vergleichsdaten lesen (YouTube-Suche, fremde Videos und Kanaele; nur lesend, Ergebnis ebenfalls verschluesselt):
  {"id", "type": "markt", "suchen": [{"name", "q", "order", "seit", "dauer"}], "videos": [IDs], "kommentare": [eigene Video-IDs], "pubkey"}
Ergebnis: results/<id>.json (Erfolg, wird nie zweimal hochgeladen) oder results/<id>.fehler.json (Grund des Fehlschlags).
"""
import base64, hashlib, json, os, re, secrets, subprocess, sys, tempfile, urllib.error, urllib.parse, urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

KANAL = "UCr0YDQrupcIcmU_y8vv67SA"      # Quiz um Fünf (@quizumfuenf) - es wird nur auf diesen Kanal hochgeladen
sys.path.insert(0, str(Path(__file__).resolve().parent))
API = "https://youtube.googleapis.com/youtube/v3"
UPLOAD = "https://www.googleapis.com/upload/youtube/v3"
ANALYTICS = "https://youtubeanalytics.googleapis.com/v2/reports"
RAW = "https://raw.githubusercontent.com/" + os.environ.get("GITHUB_REPOSITORY", "ShraTTT/big-bet-videos")

class Fehler(Exception):
    pass

def call(url, data=None, headers=None, method=None, want_headers=False):
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=180) as r:
            body = r.read()
            return (r.headers, body) if want_headers else body
    except urllib.error.HTTPError as e:
        txt = e.read().decode("utf-8", "replace")
        try:
            j = json.loads(txt); err = j.get("error")
            reason = err.get("message") if isinstance(err, dict) else f"{err}: {j.get('error_description', '')}"
        except Exception:
            reason = txt[:200]
        raise Fehler(f"{urllib.parse.urlsplit(url).netloc} antwortet {e.code}: {reason}")
    except urllib.error.URLError as e:
        raise Fehler(f"{urllib.parse.urlsplit(url).netloc} nicht erreichbar ({e.reason})")

def token():
    c = {k: os.environ.get(k, "").strip() for k in ("YT_CLIENT_ID", "YT_CLIENT_SECRET", "YT_REFRESH_TOKEN")}
    missing = [k for k, v in c.items() if not v]
    if missing: raise Fehler("Secret fehlt im Repository: " + ", ".join(missing))
    body = urllib.parse.urlencode({"client_id": c["YT_CLIENT_ID"], "client_secret": c["YT_CLIENT_SECRET"],
                                   "refresh_token": c["YT_REFRESH_TOKEN"], "grant_type": "refresh_token"}).encode()
    j = json.loads(call("https://oauth2.googleapis.com/token", body, {"Content-Type": "application/x-www-form-urlencoded"}))
    if "access_token" not in j: raise Fehler("Google hat keinen Zugang ausgestellt")
    print(f"::add-mask::{j['access_token']}")
    return j["access_token"]

def kanal(tok):
    j = json.loads(call(f"{API}/channels?part=snippet,status,contentDetails&mine=true", headers={"Authorization": f"Bearer {tok}"}))
    items = j.get("items") or []
    if not items: raise Fehler("Der Zugang gehoert zu keinem YouTube-Kanal (bei der Freigabe den Kanal Quiz um Fünf waehlen)")
    ch = items[0]
    if ch["id"] != KANAL: raise Fehler(f"Zugang gehoert zu Kanal {ch['id']}, erwartet {KANAL} - nichts hochgeladen")
    return ch["snippet"]["title"], ch["contentDetails"]["relatedPlaylists"]["uploads"], ch.get("status", {}).get("longUploadsStatus", "?")

def schon_da(tok, uploads, title):
    """Sucht den Titel unter den letzten Uploads, damit nach einem Abbruch nichts doppelt hochgeladen wird."""
    j = json.loads(call(f"{API}/playlistItems?part=snippet&maxResults=15&playlistId={uploads}", headers={"Authorization": f"Bearer {tok}"}))
    for it in j.get("items", []):
        if it["snippet"]["title"].strip() == title.strip():
            return it["snippet"]["resourceId"]["videoId"]
    return None

def holen(branch, name, dest):
    """Laedt eine Datei aus einem Branch dieses (oeffentlichen) Repositorys."""
    if not re.fullmatch(r"[\w.\-]+", name) or not re.fullmatch(r"[\w.\-/]+", branch): raise Fehler("Unzulaessiger Datei- oder Branchname im Auftrag")
    r = subprocess.run(["curl", "-sSfL", "--retry", "3", "-m", "900", "-o", str(dest), f"{RAW}/{branch}/{name}"], capture_output=True, text=True)
    if r.returncode != 0 or not dest.exists(): raise Fehler(f"Datei {name} im Branch {branch} nicht gefunden")
    return dest

def pruefsumme(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""): h.update(block)
    return h.hexdigest()

def vorschaubild(tok, vid, branch, name, media):
    """Setzt das Vorschaubild eines Videos; gibt "ok" oder den Ablehnungsgrund zurueck (bricht nie ab)."""
    try:
        tp = holen(branch, name, media / name)
    except Fehler:
        return "Datei fehlt"
    req = urllib.request.Request(f"{UPLOAD}/thumbnails/set?videoId={vid}&uploadType=media", data=tp.read_bytes(),
                                 headers={"Authorization": f"Bearer {tok}", "Content-Type": "image/jpeg"}, method="POST")
    try:
        urllib.request.urlopen(req, timeout=120).read(); return "ok"
    except urllib.error.HTTPError as e:
        try:
            msg = json.loads(e.read().decode("utf-8", "replace"))["error"]["message"]
        except Exception:
            msg = ""
        return f"abgelehnt (HTTP {e.code}): {msg[:200]}"
    except urllib.error.URLError as e:
        return f"nicht gesetzt ({e.reason})"

def hochladen(tok, job, media):
    meta = job["meta"]; branch = job.get("branch", "handoff-quiz"); media.mkdir(exist_ok=True)
    video = holen(branch, job["video"], media / job["video"])
    if video.stat().st_size < 100000: raise Fehler("Videodatei ist leer")
    if job.get("sha256") and pruefsumme(video) != job["sha256"]:
        raise Fehler(f"Videodatei passt nicht zum Auftrag (Pruefsumme) - Branch {branch} wurde inzwischen ueberschrieben")
    status = {"selfDeclaredMadeForKids": False, "containsSyntheticMedia": bool(meta.get("synthetic", True))}
    when = job.get("when", "privat")
    if when == "sofort": status["privacyStatus"] = "public"
    elif when == "privat": status["privacyStatus"] = "private"
    else:
        t = datetime.fromisoformat(when)
        if t.tzinfo is None: raise Fehler("Sendetermin braucht einen Zeitversatz, z. B. +01:00")
        if (t - datetime.now(timezone.utc)).total_seconds() < 600: status["privacyStatus"] = "public"      # Termin (fast) vorbei -> sofort
        else:
            status["privacyStatus"] = "private"; status["publishAt"] = t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    body = {"snippet": {"title": meta["title"][:100], "description": meta["description"][:4900], "tags": meta.get("tags", []),
                        "categoryId": str(meta.get("categoryId", 27)), "defaultLanguage": meta.get("lang", "de")}, "status": status}
    hdr, _ = call(f"{UPLOAD}/videos?uploadType=resumable&part=snippet,status", json.dumps(body).encode("utf-8"),
                  {"Authorization": f"Bearer {tok}", "Content-Type": "application/json; charset=UTF-8",
                   "X-Upload-Content-Length": str(video.stat().st_size), "X-Upload-Content-Type": "video/mp4"}, want_headers=True)
    session = hdr.get("Location")
    if not session: raise Fehler("YouTube hat keine Upload-Sitzung geoeffnet")
    with tempfile.NamedTemporaryFile("w", suffix=".hdr", delete=False) as f:
        os.chmod(f.name, 0o600); f.write(f"Authorization: Bearer {tok}\nContent-Type: video/mp4\n"); hf = f.name
    try:
        r = subprocess.run(["curl", "-sS", "--fail-with-body", "-m", "1500", "-T", str(video), "-H", f"@{hf}", session], capture_output=True, text=True)
    finally:
        os.unlink(hf)
    if r.returncode != 0: raise Fehler("Upload abgebrochen: " + (r.stdout or r.stderr)[:300].replace(tok, "***"))
    vid = json.loads(r.stdout).get("id")
    if not vid: raise Fehler("YouTube hat keine Video-Nummer zurueckgegeben")
    res = {"id": job["id"], "videoId": vid, "url": f"https://www.youtube.com/watch?v={vid}", "privacy": status["privacyStatus"],
           "publishAt": status.get("publishAt"), "uploaded_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "thumbnail": "keins"}
    if job.get("thumb"):
        res["thumbnail"] = vorschaubild(tok, vid, branch, job["thumb"], media)
    return res

def branch_frei(root, branch, eigener):
    """True, wenn kein anderer offener Auftrag (ohne Ergebnis) noch Dateien aus diesem Branch braucht."""
    for q in (root / "queue").glob("*.json"):
        if q.stem == eigener or (root / "results" / q.name).exists(): continue
        try:
            if json.loads(q.read_text()).get("branch", "handoff-quiz") == branch: return False
        except Exception:
            continue
    return True

def aufraeumen(root, job):
    """Nummerierten Uebergabe-Branch entfernen, wenn ihn kein offener Auftrag mehr braucht (Folge und Shorts teilen sich einen Branch)."""
    branch = job.get("branch", "handoff-quiz")
    if re.fullmatch(r"handoff-quiz-[\w\-]+", branch) and branch_frei(root, branch, job["id"]):
        subprocess.run(["git", "push", "-q", "origin", "--delete", branch], capture_output=True)

def archiv_sperre(root, job):
    """Laesst nur Folgen durch, deren Fragen im Archiv stehen und dort mit keiner frueheren Folge kollidieren."""
    import quiz_archiv
    m = re.match(r"(qz_\d+)", str(job.get("episode") or job["id"]))
    if not m: raise Fehler("Auftrag nennt keine Folge (id qz_NNN) - das Fragen-Archiv kann nicht geprueft werden")
    eintrag = root / "archiv" / f"{m.group(1)}.json"
    if not eintrag.exists():
        raise Fehler(f"Archiv-Eintrag archiv/{m.group(1)}.json fehlt - erst tools/quiz_archiv.py export ausfuehren und mit dem Auftrag einreichen")
    try:
        fehler = quiz_archiv.pruefe_eintrag(eintrag, root / "archiv")
    except (quiz_archiv.ArchivFehler, ValueError) as e:
        raise Fehler(f"Fragen-Archiv nicht lesbar - nichts hochgeladen: {e}")
    if fehler:
        raise Fehler("Fragen-Archiv: " + str(len(fehler)) + " Dopplung(en) mit frueheren Folgen - nichts hochgeladen. " + " || ".join(fehler[:6]))
    print(f"{job['id']}: Fragen-Archiv ok")

def bericht(tok, **p):
    """Eine Abfrage an YouTube Analytics (nur lesend). -> {"spalten", "zeilen"} oder {"fehler"}; bricht nie ab."""
    q = {"ids": "channel==MINE"}; q.update({k: v for k, v in p.items() if v not in (None, "")})
    try:
        j = json.loads(call(ANALYTICS + "?" + urllib.parse.urlencode(q), headers={"Authorization": f"Bearer {tok}"}))
        return {"spalten": [h.get("name") for h in j.get("columnHeaders", [])], "zeilen": j.get("rows", [])}
    except Exception as e:
        return {"fehler": str(e)[:400]}

def verschluesseln(klartext, pubkey):
    """Verschluesselt mit dem oeffentlichen Schluessel des Auftraggebers (RSA-OAEP fuer ein Zufallskennwort, AES-256 fuer die Daten)."""
    if "BEGIN PUBLIC KEY" not in str(pubkey): raise Fehler("Auswertung nur verschluesselt: im Auftrag fehlt ein oeffentlicher Schluessel (pubkey)")
    d = Path(tempfile.mkdtemp())
    (d / "pub.pem").write_text(pubkey); (d / "pw").write_text(secrets.token_hex(32)); (d / "klar").write_bytes(klartext)
    for cmd in (["openssl", "pkeyutl", "-encrypt", "-pubin", "-inkey", "pub.pem", "-pkeyopt", "rsa_padding_mode:oaep", "-pkeyopt", "rsa_oaep_md:sha256", "-in", "pw", "-out", "pw.enc"],
                ["openssl", "enc", "-aes-256-cbc", "-pbkdf2", "-iter", "100000", "-salt", "-in", "klar", "-out", "daten.enc", "-pass", "file:pw"]):
        r = subprocess.run(cmd, cwd=d, capture_output=True, text=True)
        if r.returncode != 0: raise Fehler("Verschluesselung fehlgeschlagen - nichts abgelegt")
    out = base64.b64encode((d / "pw.enc").read_bytes()).decode(), base64.b64encode((d / "daten.enc").read_bytes()).decode()
    for f in ("pw", "klar"): (d / f).unlink()
    return out

def auswertung(tok, job, uploads):
    """Liest die Zahlen des Kanals (Data API + YouTube Analytics, nur lesend) und gibt sie verschluesselt zurueck."""
    if "BEGIN PUBLIC KEY" not in str(job.get("pubkey")): raise Fehler("Auswertung nur verschluesselt: im Auftrag fehlt ein oeffentlicher Schluessel (pubkey)")
    hdr = {"Authorization": f"Bearer {tok}"}; heute = datetime.now(timezone.utc).date()
    datum = lambda v, ersatz: v if re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(v or "")) else ersatz
    bis = datum(job.get("bis"), heute.isoformat()); von = datum(job.get("von"), (heute - timedelta(days=28)).isoformat())
    A = lambda **p: bericht(tok, startDate=von, endDate=bis, **p)
    out = {"zeitraum": [von, bis], "abgerufen": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
    ch = json.loads(call(f"{API}/channels?part=snippet,statistics,brandingSettings,status,topicDetails&mine=true", headers=hdr))["items"][0]
    ch.get("snippet", {}).pop("thumbnails", None); out["kanal"] = ch
    ids, page = [], ""
    while len(ids) < 1000:
        j = json.loads(call(f"{API}/playlistItems?part=contentDetails&maxResults=50&playlistId={uploads}" + (f"&pageToken={page}" if page else ""), headers=hdr))
        ids += [it["contentDetails"]["videoId"] for it in j.get("items", [])]; page = j.get("nextPageToken")
        if not page: break
    videos = []
    for k in range(0, len(ids), 50):
        j = json.loads(call(f"{API}/videos?part=snippet,statistics,contentDetails,status&maxResults=50&id=" + ",".join(ids[k:k + 50]), headers=hdr))
        for v in j.get("items", []):
            sn = v.get("snippet", {}); st = v.get("status", {})
            videos.append({"id": v["id"], "titel": sn.get("title"), "veroeffentlicht": sn.get("publishedAt"), "dauer": v.get("contentDetails", {}).get("duration"),
                           "status": st.get("privacyStatus"), "publishAt": st.get("publishAt"), "sprache": sn.get("defaultAudioLanguage") or sn.get("defaultLanguage"),
                           "kategorie": sn.get("categoryId"), "tags": (sn.get("tags") or [])[:20], "beschreibung": (sn.get("description") or "")[:300],
                           "fuer_kinder": st.get("madeForKids"), "stat": v.get("statistics", {})})
    out["videos"] = videos
    M = "views,estimatedMinutesWatched,averageViewDuration,averageViewPercentage"
    R = {"gesamt": A(metrics=M + ",subscribersGained,subscribersLost,likes,comments,shares"),
         "gesamt_echte_aufrufe": A(metrics="views,engagedViews"),
         "tage": bericht(tok, startDate=datum(job.get("tage_von"), von), endDate=bis, metrics="views,estimatedMinutesWatched,subscribersGained,subscribersLost", dimensions="day", sort="day"),
         "videos": A(metrics=M + ",subscribersGained,subscribersLost,likes,comments,shares", dimensions="video", sort="-views", maxResults=200),
         "videos_echte_aufrufe": A(metrics="views,engagedViews", dimensions="video", sort="-views", maxResults=200),
         "quellen": A(metrics=M, dimensions="insightTrafficSourceType", sort="-views"),
         "quellen_echte_aufrufe": A(metrics="views,engagedViews", dimensions="insightTrafficSourceType", sort="-views"),
         "inhaltstyp": A(metrics="views,estimatedMinutesWatched,averageViewDuration", dimensions="creatorContentType"),
         "abo_status": A(metrics=M, dimensions="subscribedStatus"),
         "laender": A(metrics="views,estimatedMinutesWatched,averageViewDuration,subscribersGained,subscribersLost", dimensions="country", sort="-views", maxResults=40),
         "alter_geschlecht": A(metrics="viewerPercentage", dimensions="ageGroup,gender"),
         "geraete": A(metrics="views,estimatedMinutesWatched,averageViewDuration", dimensions="deviceType"),
         "wiedergabeorte": A(metrics="views,estimatedMinutesWatched", dimensions="insightPlaybackLocationType"),
         # Impressionen und Klickrate der Vorschaubilder liefert diese Schnittstelle nicht (03.12.2026 geprueft: "query is not supported") -
         # die gibt es nur in YouTube Studio oder ueber die Sammelberichte der Reporting-API.
         "jahr_langformat": bericht(tok, startDate=(heute - timedelta(days=365)).isoformat(), endDate=bis, metrics="views,estimatedMinutesWatched", dimensions="creatorContentType"),
         "jahr_gesamt": bericht(tok, startDate=(heute - timedelta(days=365)).isoformat(), endDate=bis, metrics="views,estimatedMinutesWatched,subscribersGained,subscribersLost")}
    for name, typ in (("suche", "YT_SEARCH"), ("werbung", "ADVERTISING"), ("extern", "EXT_URL"), ("vorschlaege", "RELATED_VIDEO"), ("kanalseiten", "YT_CHANNEL"), ("sonstige_seiten", "YT_OTHER_PAGE")):
        R["detail_" + name] = A(metrics="views,estimatedMinutesWatched", dimensions="insightTrafficSourceDetail", filters=f"insightTrafficSourceType=={typ}", sort="-views", maxResults=25)
    je = {}
    for vid in [v for v in job.get("fokus", []) if re.fullmatch(r"[\w-]{11}", str(v))][:40]:
        f = f"video=={vid}"
        je[vid] = {"gesamt": A(metrics=M + ",subscribersGained,subscribersLost,likes,comments,shares", filters=f),
                   "quellen": A(metrics=M, dimensions="insightTrafficSourceType", filters=f, sort="-views"),
                   "abo_status": A(metrics=M, dimensions="subscribedStatus", filters=f),
                   "tage": A(metrics="views,estimatedMinutesWatched,subscribersGained", dimensions="day", filters=f, sort="day"),
                   "laender": A(metrics="views,estimatedMinutesWatched", dimensions="country", filters=f, sort="-views", maxResults=8),
                   "kurve": A(metrics="audienceWatchRatio,relativeRetentionPerformance", dimensions="elapsedVideoTimeRatio", filters=f)}
    R["je_video"] = je; out["berichte"] = R
    flach = [b for k, b in R.items() if k != "je_video"] + [b for v in je.values() for b in v.values()]
    schluessel, daten = verschluesseln(json.dumps(out, ensure_ascii=False).encode("utf-8"), job["pubkey"])
    return {"id": job["id"], "typ": "analytics", "verschluesselt": "RSA-OAEP-SHA256 (Kennwort) + AES-256-CBC, openssl enc -pbkdf2 -iter 100000",
            "berichte": len(flach), "ohne_daten": sum(1 for b in flach if "fehler" in b), "videos": len(videos),
            "at": out["abgerufen"], "schluessel": schluessel, "daten": daten}

def markt(tok, job):
    """Oeffentliche Vergleichsdaten: Suchergebnisse, Videos und Kanaele (Data API, nur lesend). Jede Suche kostet 100 Kontingent-Einheiten."""
    if "BEGIN PUBLIC KEY" not in str(job.get("pubkey")): raise Fehler("Vergleichsdaten nur verschluesselt: im Auftrag fehlt ein oeffentlicher Schluessel (pubkey)")
    hdr = {"Authorization": f"Bearer {tok}"}
    def G(pfad, **q):
        try: return json.loads(call(f"{API}/{pfad}?" + urllib.parse.urlencode(q), headers=hdr))
        except Exception as e: return {"fehler": str(e)[:300]}
    def videos(ids):
        out = []; ids = [i for i in dict.fromkeys(ids) if re.fullmatch(r"[\w-]{11}", str(i))]
        for k in range(0, len(ids), 50):
            for v in G("videos", part="snippet,statistics,contentDetails", maxResults=50, id=",".join(ids[k:k + 50])).get("items", []):
                sn = v.get("snippet", {}); st = v.get("statistics", {})
                out.append({"id": v["id"], "titel": sn.get("title"), "kanal": sn.get("channelTitle"), "kanal_id": sn.get("channelId"), "veroeffentlicht": sn.get("publishedAt"),
                            "dauer": v.get("contentDetails", {}).get("duration"), "aufrufe": st.get("viewCount"), "likes": st.get("likeCount"), "kommentare": st.get("commentCount"),
                            "sprache": sn.get("defaultAudioLanguage") or sn.get("defaultLanguage"), "tags": (sn.get("tags") or [])[:12]})
        return out
    out = {"abgerufen": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "nachschlagen": videos(job.get("videos", [])[:150]), "suchen": {}}
    for s in job.get("suchen", [])[:16]:
        q = {"part": "snippet", "type": "video", "maxResults": 25, "q": str(s.get("q", ""))[:100], "regionCode": "DE", "relevanceLanguage": "de", "order": s.get("order", "viewCount")}
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(s.get("seit", ""))): q["publishedAfter"] = s["seit"] + "T00:00:00Z"
        if s.get("dauer") in ("medium", "long", "short"): q["videoDuration"] = s["dauer"]
        r = G("search", **q)
        out["suchen"][str(s.get("name") or s.get("q"))] = {"anfrage": q, "fehler": r.get("fehler"), "treffer_gesamt": (r.get("pageInfo") or {}).get("totalResults"),
                                                         "videos": videos([it.get("id", {}).get("videoId") for it in r.get("items", [])])}
    zahl = {}
    for v in out["nachschlagen"] + [v for x in out["suchen"].values() for v in x["videos"]]:
        if v.get("kanal_id") and v["kanal_id"] != KANAL: zahl[v["kanal_id"]] = zahl.get(v["kanal_id"], 0) + 1
    kan = list(dict.fromkeys([k for k in job.get("kanaele", []) if re.fullmatch(r"UC[\w-]{22}", str(k))] + sorted(zahl, key=lambda k: -zahl[k])))[:int(job.get("kanaele_max", 16))]
    out["kanaele"] = []
    for k in range(0, len(kan), 50):
        for c in G("channels", part="snippet,statistics,contentDetails", maxResults=50, id=",".join(kan[k:k + 50])).get("items", []):
            sn = c.get("snippet", {}); st = c.get("statistics", {}); up = c.get("contentDetails", {}).get("relatedPlaylists", {}).get("uploads")
            neu = G("playlistItems", part="contentDetails", maxResults=30, playlistId=up) if up else {}
            out["kanaele"].append({"id": c["id"], "titel": sn.get("title"), "handle": sn.get("customUrl"), "seit": sn.get("publishedAt"), "land": sn.get("country"), "treffer": zahl.get(c["id"], 0),
                                   "abos": st.get("subscriberCount"), "aufrufe": st.get("viewCount"), "videos": st.get("videoCount"), "beschreibung": (sn.get("description") or "")[:200],
                                   "neueste": videos([it["contentDetails"]["videoId"] for it in neu.get("items", [])])})
    out["kommentare"] = {}
    for vid in [v for v in job.get("kommentare", []) if re.fullmatch(r"[\w-]{11}", str(v))][:25]:
        r = G("commentThreads", part="snippet", videoId=vid, maxResults=30, order="time", textFormat="plainText")
        out["kommentare"][vid] = r.get("fehler") or [{"text": (it["snippet"]["topLevelComment"]["snippet"].get("textDisplay") or "")[:500], "likes": it["snippet"]["topLevelComment"]["snippet"].get("likeCount"),
                                                       "am": it["snippet"]["topLevelComment"]["snippet"].get("publishedAt")} for it in r.get("items", [])]
    schluessel, daten = verschluesseln(json.dumps(out, ensure_ascii=False).encode("utf-8"), job["pubkey"])
    return {"id": job["id"], "typ": "markt", "verschluesselt": "RSA-OAEP-SHA256 (Kennwort) + AES-256-CBC, openssl enc -pbkdf2 -iter 100000",
            "suchen": len(out["suchen"]), "kanaele": len(out["kanaele"]), "at": out["abgerufen"], "schluessel": schluessel, "daten": daten}

def main():
    root = Path("."); media = Path(tempfile.mkdtemp()); (root / "results").mkdir(exist_ok=True)
    jobs = [p for p in sorted((root / "queue").glob("*.json")) if not (root / "results" / p.name).exists()]
    if not jobs:
        print("Keine offenen Auftraege."); return 0
    bad = 0; tok = None
    for p in jobs:
        errfile = root / "results" / (p.stem + ".fehler.json")
        try:
            job = json.loads(p.read_text())
            if job.get("id") != p.stem: raise Fehler("id im Auftrag passt nicht zum Dateinamen")
            if job.get("type") == "archivprobe":        # nur das Fragen-Archiv pruefen - kein Kontakt zu YouTube, kein Upload
                try:
                    archiv_sperre(root, job); res = {"id": job["id"], "archiv": "ok"}
                except Fehler as e:
                    res = {"id": job["id"], "archiv": "gesperrt", "grund": str(e)}
                res["at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                (root / "results" / p.name).write_text(json.dumps(res, ensure_ascii=False, indent=1) + "\n")
                print(f"{job['id']}: Archiv-Probe {res['archiv']}")
                continue
            if job.get("type") != "thumbnail" and job.get("when", "privat") != "privat":
                archiv_sperre(root, job)                 # vor jedem Kontakt zu YouTube: steht die Folge im Archiv, und ist nichts doppelt?
            if tok is None:
                tok = token(); title, uploads, long_ok = kanal(tok); print(f"Kanal: {title}, lange Videos: {long_ok}")
            if job.get("type") == "markt":              # oeffentliche Vergleichsdaten lesen (nur lesend); Ergebnis verschluesselt
                res = markt(tok, job)
                (root / "results" / p.name).write_text(json.dumps(res, ensure_ascii=False) + "\n")
                if errfile.exists(): errfile.unlink()
                print(f"{job['id']}: Vergleichsdaten verschluesselt abgelegt ({res['suchen']} Suchen, {res['kanaele']} Kanaele)")
                continue
            if job.get("type") == "analytics":          # Zahlen des Kanals lesen (nur lesend); das Ergebnis wird nur verschluesselt abgelegt
                res = auswertung(tok, job, uploads)
                (root / "results" / p.name).write_text(json.dumps(res, ensure_ascii=False) + "\n")
                if errfile.exists(): errfile.unlink()
                print(f"{job['id']}: Auswertung verschluesselt abgelegt ({res['berichte']} Berichte, {res['ohne_daten']} ohne Daten, {res['videos']} Videos)")
                continue
            if job.get("type") == "thumbnail":          # nur das Vorschaubild eines vorhandenen Videos (neu) setzen
                media.mkdir(exist_ok=True)
                res = {"id": job["id"], "videoId": job["videoId"], "url": f"https://www.youtube.com/watch?v={job['videoId']}",
                       "thumbnail": vorschaubild(tok, job["videoId"], job.get("branch", "handoff-quiz"), job["thumb"], media),
                       "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
                (root / "results" / p.name).write_text(json.dumps(res, ensure_ascii=False, indent=1) + "\n")
                print(f"{job['id']}: Vorschaubild {res['thumbnail']}")
                continue
            vid = schon_da(tok, uploads, job["meta"]["title"])
            if vid:
                res = {"id": job["id"], "videoId": vid, "url": f"https://www.youtube.com/watch?v={vid}", "note": "war bereits hochgeladen - nicht doppelt gesendet"}
            else:
                res = hochladen(tok, job, media)
            (root / "results" / p.name).write_text(json.dumps(res, ensure_ascii=False, indent=1) + "\n")
            if errfile.exists(): errfile.unlink()
            aufraeumen(root, job)
            print(f"{job['id']}: {res['url']} ({res.get('privacy', '')}{', ' + res['publishAt'] if res.get('publishAt') else ''}; Vorschaubild: {res.get('thumbnail', '-')})")
        except Exception as e:
            bad += 1
            msg = str(e) if isinstance(e, Fehler) else f"{type(e).__name__}: {e}"
            errfile.write_text(json.dumps({"id": p.stem, "error": msg, "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}, ensure_ascii=False, indent=1) + "\n")
            print(f"::error::{p.stem}: {msg}")
    return 1 if bad else 0

if __name__ == "__main__":
    sys.exit(main())
