"""Die Notizmappe über eine Webadresse - mit Anmeldung, in Docker.

Der Desktop ist das Programm. Dieser Server ist nur eine zweite Tuer dazu: er
benutzt **dieselben Dateien** fuer Oberflaeche und Ablage, geholt aus einer
festen Fassung des Desktop-Repos (siehe tools/desktop_holen.sh). Hier wird
nichts nachgebaut und nichts kopiert - deshalb koennen die beiden Fassungen
nicht unterschiedlich aussehen.

Der einzige Beruehrungspunkt der Oberflaeche mit dem Programm ist
`window.pywebview.api.xyz`. Im Fenster sind das die Methoden aus bruecke.py im
selben Prozess. Im Browser legt web/shim.js dort einen Stellvertreter hin, der
jeden Aufruf als POST an /bruecke/xyz schickt. index.html, mappe.js und stil.css
werden dafuer nicht angefasst.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import inspect
import urllib.parse
import urllib.request

import segno
import json
import os
import re
import shutil
import sys
import threading
import time
from pathlib import Path

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool

import ablage
import benutzer as nutzer
import neues
import post
import selbst
import speicherorte
import verlauf

HIER = Path(__file__).resolve().parent
DESKTOP = Path(os.environ.get("NOTIZMAPPE_DESKTOP", "/desktop")).resolve()
# Derselbe Ordner, den benutzer.py verwaltet - hier fuer die nachgeladenen
# Fassungen unter .programm/ gebraucht.
DATEN = Path(os.environ.get("NOTIZMAPPE_DATEN", "/daten"))
OBERFLAECHE = DESKTOP / "app" / "oberflaeche"

# Das Desktop-Programm ist eine Abhaengigkeit wie jede andere - es liegt nur
# nicht auf PyPI, sondern kommt aus dem Release.
if str(DESKTOP / "app") not in sys.path:
    sys.path.insert(0, str(DESKTOP / "app"))

import bruecke as bruecke_modul                                    # noqa: E402
import speicher                                                    # noqa: E402

# Der Verlauf gilt hier anders als am Desktop: jede Aenderung bleibt, ein Jahr
# lang. Eingerichtet wird das, bevor die Bruecke steht - sonst liefe das erste
# Speichern noch nach der alten Regel. Siehe web/verlauf.py.
verlauf.einrichten(speicher)

BRUECKE = bruecke_modul.Bruecke()
DESKTOP_FASSUNG = bruecke_modul.VERSION

# Die eigene Fassung der Serverschicht. Bis hierher trug der Server die Nummer
# des Desktop-Programms, das in ihm steckt - und damit war eine Aenderung, die
# nur web/ betrifft, fuer den Update-Knopf unsichtbar: DESKTOP_VERSION blieb
# gleich, also galt "ist die neueste", obwohl neuer Servercode bereitlag.
FASSUNG = (Path(__file__).resolve().parent.parent / "VERSION").read_text(
    encoding="utf-8").strip()

# Ueber HTTPS gehoert "Secure" an den Keks. Im eigenen Netz ohne Zertifikat
# wuerde der Browser ihn damit wegwerfen und niemand kaeme hinein.
HTTPS = os.environ.get("NOTIZMAPPE_HTTPS", "").strip() not in ("", "0", "nein", "no", "false")
KEKS = "notizmappe"
SITZUNG_TAGE = 14

app = FastAPI(title="Notizmappe", docs_url=None, redoc_url=None, openapi_url=None)


# --- Kopfzeilen fuer jede Antwort --------------------------------------------
#
# Am offenen Netz ist der Reiniger die erste Reihe und das hier die zweite.
# Zwei Sachen stehen dabei nicht zur Wahl:
#
# * `frame-ancestors 'none'` - ohne das laesst sich die Mappe in einen fremden
#   Rahmen setzen, und der Besucher klickt in Wahrheit hier.
# * Inline-Skripte nur mit ihrem Hash. In index.html steht ein kurzes Skript,
#   das Ladefehler faengt; mit `unsafe-inline` waere die Regel fuer Skripte
#   wertlos, mit einem Hash bleibt genau dieses eine erlaubt. Der Hash wird
#   beim Start aus der Datei gerechnet - eine neue Desktop-Fassung bringt ihr
#   eigenes Skript mit, und dann stimmt er wieder.
#
# Stile brauchen `unsafe-inline`: die Oberflaeche setzt ihre Stilbloecke zur
# Laufzeit. Das ist der eine Punkt, an dem die Regel weich ist - ein Stil
# kann keine Daten abholen.
INLINE_SKRIPT = re.compile(r"<script(?![^>]*\ssrc=)[^>]*>(.*?)</script>", re.S | re.I)


def _skripthashes() -> list[str]:
    """sha256 jedes Inline-Skripts in den Seiten, die dieser Server ausliefert."""
    aus = []
    seiten = [DESKTOP / "app" / "oberflaeche" / "index.html"]
    seiten += sorted(HIER.glob("*.html"))
    for seite in seiten:
        try:
            roh = seite.read_text(encoding="utf-8")
        except OSError:
            continue
        for stueck in INLINE_SKRIPT.findall(roh):
            wert = base64.b64encode(hashlib.sha256(stueck.encode("utf-8")).digest()).decode()
            aus.append(f"'sha256-{wert}'")
    return sorted(set(aus))


def _csp() -> str:
    return "; ".join([
        "default-src 'self'",
        "script-src 'self' " + " ".join(_skripthashes()),
        "style-src 'self' 'unsafe-inline'",
        "img-src 'self' data: blob:",
        "font-src 'self' data:",
        "connect-src 'self'",
        "media-src 'self' data: blob:",
        "object-src 'none'",
        "base-uri 'none'",
        "form-action 'self'",
        "frame-ancestors 'none'",
    ])


_kopfzeilen = {}


@app.middleware("http")
async def schutzkopfzeilen(bitte: Request, weiter):
    antwort = await weiter(bitte)
    if not _kopfzeilen:
        _kopfzeilen.update({
            "Content-Security-Policy": _csp(),
            # Fuer Browser, die frame-ancestors noch nicht kennen.
            "X-Frame-Options": "DENY",
            "X-Content-Type-Options": "nosniff",
            # Kein Verweis auf die eigene Adresse, wenn jemand einem Link aus
            # einer Notiz folgt: der Pfad verraet, wie die Mappe heisst und wo
            # sie steht.
            "Referrer-Policy": "no-referrer",
            # Nichts von hier gehoert in einen Zwischenspeicher. Die Antworten
            # haengen alle am Keks, aber in ihnen steht kein Set-Cookie - ein
            # Reverse Proxy mit eingeschaltetem Cache darf sie deshalb
            # aufheben und dem Naechsten vorlegen. Dann sieht jemand die
            # Mailzugangsdaten oder die Benutzerliste einer fremden Sitzung,
            # oder umgekehrt eine leere Verwaltung, obwohl alles eingetragen
            # ist. setdefault laesst die beiden Stellen in Ruhe, die bewusst
            # etwas anderes sagen: die Oberflaechendateien stehen auf
            # "no-cache" und duerfen im Browser bleiben.
            "Cache-Control": "no-store",
        })
    for name, wert in _kopfzeilen.items():
        antwort.headers.setdefault(name, wert)
    return antwort


@app.on_event("startup")
def _beim_start() -> None:
    fehlen = _fehlende_methoden()
    if fehlen:
        print(f"[server] Achtung: Notizmappe {DESKTOP_FASSUNG} kennt diese Methoden "
              f"nicht: {', '.join(fehlen)}. DESKTOP_VERSION nachziehen.", flush=True)
    else:
        print(f"[server] Notizmappe {DESKTOP_FASSUNG}, alle freigegebenen Methoden da.",
              flush=True)
    # Der Start zaehlt als geglueckt - erst jetzt, nicht beim Hochfahren von
    # uvicorn. Kommt eine nachgeladene Fassung bis hierher, war sie in Ordnung;
    # sonst findet start.py beim naechsten Mal die Marke und wirft sie weg.
    selbst.versuch_gelungen(DATEN)
    # Eigene Speicher der Benutzer (NAS) im Hintergrund abgleichen. Wer keinen
    # eingerichtet hat, merkt davon nichts - der Faden sieht nach und schlaeft.
    speicherorte.hintergrund_starten()
    # Bestehende Installationen kennen die Marke noch nicht - wer Zugaenge hat,
    # bekommt sie jetzt. Sonst wuerde der Schutz erst beim naechsten frisch
    # eingerichteten Server greifen, also genau dort nicht, wo schon Notizen
    # liegen.
    try:
        if not nutzer.leer():
            nutzer.einrichtung_merken()
    except Exception:                                           # noqa: BLE001
        pass


# --- Was die Oberflaeche aufrufen darf ---------------------------------------
#
# Positivliste, keine Verbotsliste: kommt im Desktop eine Methode dazu, ist sie
# hier erst einmal gesperrt. Das ist die richtige Richtung - eine neue Methode,
# die versehentlich offen steht, faellt niemandem auf.
ERLAUBT = {
    "baum", "notizbuch_anlegen", "abschnitt_anlegen", "seite_anlegen",
    "seite_lesen", "seite_speichern", "seite_umbenennen", "stand", "loeschen",
    "anhang_ablegen", "anhang_bild", "anhang_roh", "einstellungen", "schriften",
    "favorit_setzen",
    # Verlauf und Papierkorb: reine Dateiarbeit im Ordner des angemeldeten
    # Benutzers. Der Reiter dafuer kommt mit der Oberflaeche des Desktops
    # automatisch mit - ohne diese Zeilen waeren alle drei Knoepfe dort tot.
    "versionen", "version_lesen", "version_zurueck",
    "papierkorb", "papierkorb_zurueck", "papierkorb_weg", "papierkorb_leeren",
}
# Welches Recht jede Methode braucht. Was hier nicht steht, braucht "lesen".
# Das ist die Stelle, an der aus einer angehakten Rolle eine Wirkung wird -
# ohne sie waere ein Recht nur eine Beschriftung.
RECHT_JE_METHODE = {
    "notizbuch_anlegen": "schreiben", "abschnitt_anlegen": "schreiben",
    "seite_anlegen": "schreiben", "seite_speichern": "schreiben",
    "seite_umbenennen": "schreiben", "favorit_setzen": "schreiben",
    "anhang_ablegen": "anhaenge",
    "loeschen": "loeschen", "papierkorb_weg": "loeschen", "papierkorb_leeren": "loeschen",
    "versionen": "verlauf", "version_lesen": "verlauf", "version_zurueck": "verlauf",
    "papierkorb": "verlauf", "papierkorb_zurueck": "verlauf",
}

# Ausdruecklich gesperrt, mit Grund:
#   ordner_waehlen, ordner_setzen  - Dateidialoge und Pfade des Servers
#   anhang_oeffnen, anhang_speichern_unter - starten Programme bzw. Dialoge auf
#       dem Server; im Browser macht das shim.js daraus einen Download
#   update, update_stand           - am Server ist das docker pull
#   version                        - wird hier ohne GitHub beantwortet
#   sperre_*, entsperren, sperren, rettung_* - der Tresorschluessel liegt im
#       Prozess und passt nicht zu mehreren Sitzungen; am Server ist die
#       Anmeldung die Sperre
#   optionen_setzen                - Update-Optionen gelten fuer den Rechner
#   onenote_einlesen               - braucht einen Dateidialog am Rechner; am
#       Server muesste das ein Upload werden

MAX_TEXT = 40 * 1024 * 1024          # ein Anhang kommt als Base64 durch
_arbeit = threading.Lock()


def _args_pruefen(roh) -> list:
    """Nur einfache Werte durchlassen, und nicht beliebig tief."""
    if not isinstance(roh, list):
        raise ValueError("args muss eine Liste sein")
    if len(roh) > 8:
        raise ValueError("zu viele Werte")

    def tief(wert, stufe=0):
        if stufe > 6:
            raise ValueError("zu tief verschachtelt")
        if isinstance(wert, str):
            if len(wert) > MAX_TEXT:
                raise ValueError("Wert zu lang")
        elif isinstance(wert, (int, float, bool)) or wert is None:
            pass
        elif isinstance(wert, list):
            if len(wert) > 2000:
                raise ValueError("Liste zu lang")
            for e in wert:
                tief(e, stufe + 1)
        elif isinstance(wert, dict):
            if len(wert) > 200:
                raise ValueError("zu viele Felder")
            for k, v in wert.items():
                if not isinstance(k, str) or len(k) > 80:
                    raise ValueError("ungueltiger Feldname")
                tief(v, stufe + 1)
        else:
            raise ValueError("unerlaubte Art von Wert")
        return wert

    return [tief(w) for w in roh]


def _fehlende_methoden() -> list[str]:
    """Was in der Positivliste steht, aber im eingefrorenen Desktop fehlt.

    Die Oberflaeche kommt aus derselben Fassung, kennt die Methode also auch
    nicht - aufrufen wird sie dort niemand. Haengt das Image aber hinterher,
    waehrend jemand mit einem neueren Browser-Zwischenspeicher kommt, gab es
    vorher einen Absturz mit HTTP 500. Beim Start steht es jetzt im Protokoll.
    """
    return sorted(m for m in ERLAUBT if not hasattr(BRUECKE, m))


def _passt(methode: str, args: list) -> str | None:
    """Passt die Anzahl der Werte zur Methode?

    Ohne diese Pruefung faengt die Bruecke den TypeError ab und schickt ihn
    wortwoertlich zurueck - mitsamt dem Namen der Methode und der Zahl ihrer
    Werte. Das ist eine Auskunft ueber das Innere des Programms, die niemanden
    etwas angeht, und als Meldung ist sie auch nichts wert.
    """
    sig = inspect.signature(getattr(BRUECKE, methode))
    stellen = [p for p in sig.parameters.values()
               if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)]
    noetig = [p for p in stellen if p.default is p.empty]
    if not len(noetig) <= len(args) <= len(stellen):
        return (f"Der Aufruf erwartet {len(noetig)} bis {len(stellen)} Werte, "
                f"bekommen hat er {len(args)}")
    return None


def bereich_lesen(name: str) -> str:
    """In welchem Bereich arbeitet dieser Benutzer gerade?

    "" heisst: in den eigenen Notizen. Sonst der Name eines Projekts. Die Wahl
    liegt in seinem Konfigordner und ueberlebt damit einen Neustart - sonst
    staende man nach jedem Update wieder woanders, ohne es zu merken.
    """
    try:
        roh = json.loads((nutzer.konfigordner(name) / "bereich.json").read_text(encoding="utf-8"))
        gewaehlt = str(roh.get("bereich") or "")
    except (OSError, ValueError, AttributeError):
        return ""
    return gewaehlt if nutzer.projekt_recht(name, gewaehlt) else ""


def bereich_setzen(name: str, bereich: str) -> str:
    bereich = (bereich or "").strip()
    if bereich and not nutzer.projekt_recht(name, bereich):
        raise nutzer.BenutzerFehler("In diesem Projekt bist du nicht")
    (nutzer.konfigordner(name) / "bereich.json").write_text(
        json.dumps({"bereich": bereich}), encoding="utf-8")
    return bereich


def arbeitsordner(name: str) -> Path:
    bereich = bereich_lesen(name)
    if bereich:
        return nutzer.projektordner(bereich)
    # In den eigenen Notizen: der Speicher, in dem gerade geschrieben wird.
    # Ohne eingerichteten Speicher ist das der Standardordner wie bisher.
    return speicherorte.ordner(name, speicherorte.lesen(name)["aktiv"])


# Aufrufe, die etwas veraendern - danach wird der Speicher bald abgeglichen.
VERAENDERND = {m for m, r in RECHT_JE_METHODE.items() if r in ("schreiben", "anhaenge", "loeschen")} | {
    "version_zurueck", "papierkorb_zurueck"}


def _mit_speichern(name: str) -> bool:
    """Zeigt die Leiste mehrere Speicher? Nur in den eigenen Notizen, und nur
    wenn einer eingerichtet ist - sonst bleibt alles, wie es war."""
    return not bereich_lesen(name) and bool(speicherorte.lesen(name)["orte"])


def _baum_alle(name: str) -> dict:
    """Alle Speicher in einer Leiste, jeder Notizbuch-Eintrag mit seiner Quelle.

    "quellen" steht dabei, damit auch ein leerer Speicher seine Ueberschrift
    bekommt - sonst koennte man nichts hineinziehen, solange nichts drin ist.
    """
    quellen = speicherorte.sichtbar(name)
    buecher = []
    with _arbeit:
        os.environ["NOTIZMAPPE_KONFIG"] = str(nutzer.konfigordner(name))
        for q in quellen:
            os.environ["NOTIZEN_ORDNER"] = str(speicherorte.ordner(name, q["kennung"]))
            try:
                teil = BRUECKE.baum()
            except Exception:                                   # noqa: BLE001
                continue
            if isinstance(teil, dict) and not teil.get("fehler"):
                buecher += [{**b, "quelle": q["kennung"]} for b in (teil.get("notizbuecher") or [])]
    return {"notizbuecher": buecher, "jetzt": speicherorte.lesen(name)["aktiv"],
            "quellen": quellen, "mappe": nutzer.mappenname() or "Servermappe", "ordner": ""}


def _teile(roh, anzahl: tuple[int, ...]) -> list[str]:
    """Ein Pfad aus der Oberflaeche: nur Namen, keine Wege."""
    if not isinstance(roh, list) or len(roh) not in anzahl:
        raise speicherorte.SpeicherortFehler("Pfad passt nicht")
    aus = []
    for t in roh:
        t = str(t or "").strip()
        if (not t or len(t) > 120 or t.startswith(".") or "/" in t or "\\" in t
                or "\x00" in t):
            raise speicherorte.SpeicherortFehler("Pfad passt nicht")
        aus.append(t)
    return aus


def _groessen(p: Path) -> dict:
    if p.is_file():
        return {"": p.stat().st_size}
    return {str(f.relative_to(p)): f.stat().st_size for f in p.rglob("*") if f.is_file()}


def _verschieben(name: str, rumpf: dict) -> dict:
    """Notizbuch, Abschnitt oder Seite in einen anderen Speicher (oder an eine
    andere Stelle im selben).

    Erst kopieren, dann die Kopie nachzaehlen, dann das Original in SEINEN
    Papierkorb. Faellt unterwegs etwas um, ist hoechstens eine Kopie zu viel
    da - nie eine zu wenig.
    """
    art = str(rumpf.get("art") or "")
    tiefe = {"notizbuch": 1, "abschnitt": 2, "seite": 3}
    if art not in tiefe:
        raise speicherorte.SpeicherortFehler("Unbekannte Art")
    von = rumpf.get("von") if isinstance(rumpf.get("von"), dict) else {}
    nach = rumpf.get("nach") if isinstance(rumpf.get("nach"), dict) else {}
    gueltig = {q["kennung"] for q in speicherorte.sichtbar(name)}
    vq, nq = str(von.get("quelle") or ""), str(nach.get("quelle") or "")
    if vq not in gueltig or nq not in gueltig:
        raise speicherorte.SpeicherortFehler("Diesen Speicher gibt es nicht")
    vt = _teile(von.get("pfad"), (tiefe[art],))
    nt = _teile(nach.get("pfad") or [], tuple(range(0, tiefe[art])))
    # Fehlt beim Ziel ein Teil (auf die Ueberschrift des Speichers gezogen),
    # heisst er wie beim Original: ein Abschnitt landet in einem Notizbuch
    # gleichen Namens, eine Seite in Notizbuch und Abschnitt gleichen Namens.
    nt = nt + vt[len(nt):tiefe[art] - 1]
    if vq == nq and nt == vt[:-1]:
        raise speicherorte.SpeicherortFehler("Das liegt schon dort")

    wurzel_von = speicherorte.ordner(name, vq)
    wurzel_nach = speicherorte.ordner(name, nq)
    with _arbeit:
        if art == "seite":
            quelle = wurzel_von.joinpath(*vt[:-1], vt[-1] + ".json")
        else:
            quelle = wurzel_von.joinpath(*vt)
        if not quelle.exists():
            raise speicherorte.SpeicherortFehler("Gibt es nicht (mehr)")
        zielordner = wurzel_nach.joinpath(*nt)
        if art != "seite" and zielordner.resolve().is_relative_to(quelle.resolve()):
            raise speicherorte.SpeicherortFehler("Etwas lässt sich nicht in sich selbst schieben")
        zielordner.mkdir(parents=True, exist_ok=True)
        kopien: list[Path] = []
        try:
            if art == "seite":
                neu = speicher.frei(zielordner, vt[-1], ".json")
                paare = [(quelle, zielordner / f"{neu}.json"),
                         (quelle.with_name(f"{vt[-1]}{speicher.ANHANG}"),
                          zielordner / f"{neu}{speicher.ANHANG}"),
                         (quelle.parent / speicher.VERLAUF / vt[-1],
                          zielordner / speicher.VERLAUF / neu)]
            else:
                neu = speicher.frei(zielordner, vt[-1])
                paare = [(quelle, zielordner / neu)]
            for a, b in paare:
                if not a.exists():
                    continue
                b.parent.mkdir(parents=True, exist_ok=True)
                kopien.append(b)
                if a.is_dir():
                    shutil.copytree(a, b)
                else:
                    shutil.copy2(a, b)
                if _groessen(a) != _groessen(b):
                    raise speicherorte.SpeicherortFehler(
                        "Die Kopie ist nicht vollständig - das Original bleibt, wo es ist.")
        except Exception:
            for k in kopien:
                if k.is_dir():
                    shutil.rmtree(k, ignore_errors=True)
                else:
                    k.unlink(missing_ok=True)
            raise
        os.environ["NOTIZEN_ORDNER"] = str(wurzel_von)
        os.environ["NOTIZMAPPE_KONFIG"] = str(nutzer.konfigordner(name))
        speicher.in_papierkorb(vt[:-1] + [vt[-1] + ".json"] if art == "seite" else vt)
    speicherorte.anstossen(name, vq)
    speicherorte.anstossen(name, nq)
    if art != "seite":
        speicherorte.grosse_loeschung_erlaubt(name, vq)
    return {"ok": True, "name": neu, "pfad": nt + [neu]}


def _quelle_wechseln(name: str, rumpf: dict) -> dict:
    return {"jetzt": speicherorte.aktiv_setzen(name, str(rumpf.get("quelle") or ""))}


# Nur am Server: die Desktop-Bruecke kennt sie nicht, sie arbeiten ueber
# mehrere Speicher hinweg. Recht wie bei den anderen - verschieben ist
# schreiben dort UND loeschen hier.
SERVER_METHODEN = {
    "quelle_wechseln": (_quelle_wechseln, ("lesen",)),
    "verschieben": (_verschieben, ("schreiben", "loeschen")),
}


def rechte_hier(name: str) -> set:
    """Was jemand im gerade gewaehlten Bereich darf.

    In einem Projekt gilt das Schwaechere von Rolle und Mitgliedsrecht: wer als
    Gast angemeldet ist, darf auch in einem Projekt nichts schreiben, in dem er
    "verwalten" hat - und umgekehrt bringt eine maechtige Rolle nichts, wenn man
    im Projekt nur lesen darf.
    """
    rolle = nutzer.rechte_von(name)
    bereich = bereich_lesen(name)
    if not bereich:
        return rolle
    recht = nutzer.projekt_recht(name, bereich)
    return rolle & set(nutzer.PROJEKTRECHTE.get(recht, []))


def _ausfuehren(name: str, methode: str, args: list):
    """Eine Bruecken-Methode fuer einen Benutzer laufen lassen.

    speicher.wurzel() liest NOTIZEN_ORDNER bei jedem Aufruf - also wird er je
    Aufruf gesetzt. Dafuer laufen die Aufrufe hintereinander statt gleichzeitig:
    bei einer Handvoll Leuten und JSON-Dateien von ein paar Kilobyte ist das
    keine Bremse, und es ist der einzige Weg, der ohne Aenderung am
    Desktop-Programm auskommt.
    """
    with _arbeit:
        os.environ["NOTIZEN_ORDNER"] = str(arbeitsordner(name))
        os.environ["NOTIZMAPPE_KONFIG"] = str(nutzer.konfigordner(name))
        return getattr(BRUECKE, methode)(*args)


# --- Sitzungen ---------------------------------------------------------------

def _unterschreiben(text: str) -> str:
    unterschrift = hmac.new(nutzer.geheimnis(), text.encode("utf-8"), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(unterschrift).decode("ascii").rstrip("=")


HALBKEKS = "notizmappe_halb"
HALB_MINUTEN = 5


def halbkeks_bauen(name: str) -> str:
    """Zwischen Passwort und zweitem Schritt.

    Dieser Keks oeffnet nichts - er merkt sich nur, wer gerade beim zweiten
    Schritt steht, und das fuenf Minuten lang statt zwei Wochen. Er ist
    ausdruecklich anders unterschrieben als der richtige, damit sich der eine
    nie als der andere ausgeben kann.
    """
    ablauf = int(time.time()) + HALB_MINUTEN * 60
    return f"{name}:{ablauf}:{_unterschreiben(f'halb:{name}:{ablauf}')}"


def halbkeks_lesen(wert: str | None) -> str | None:
    if not wert or wert.count(":") != 2:
        return None
    name, ablauf, unterschrift = wert.split(":")
    if not hmac.compare_digest(unterschrift, _unterschreiben(f"halb:{name}:{ablauf}")):
        return None
    try:
        if int(ablauf) < time.time():
            return None
    except ValueError:
        return None
    return name


def keks_bauen(name: str) -> str:
    ablauf = int(time.time()) + SITZUNG_TAGE * 24 * 3600
    kern = f"{name}:{ablauf}:{nutzer.sitzungsmarke(name)}"
    return f"{kern}:{_unterschreiben(kern)}"


def keks_lesen(wert: str | None) -> str | None:
    if not wert or wert.count(":") != 3:
        return None                         # auch alte Kekse ohne Marke
    name, ablauf, marke, unterschrift = wert.split(":")
    kern = f"{name}:{ablauf}:{marke}"
    if not hmac.compare_digest(unterschrift, _unterschreiben(kern)):
        return None
    try:
        if int(ablauf) < time.time():
            return None
    except ValueError:
        return None
    if name not in {b["name"] for b in nutzer.liste()}:
        return None                         # Zugang entfernt: Keks gilt nicht mehr
    # Und: gehoert der Keks noch zum jetzigen Passwort? Nach einem Wechsel
    # sollen offene Sitzungen enden - das ist der Sinn eines Wechsels.
    jetzige = nutzer.sitzungsmarke(name)
    if not jetzige or not hmac.compare_digest(marke, jetzige):
        return None
    return name


def angemeldet(bitte: Request) -> str | None:
    return keks_lesen(bitte.cookies.get(KEKS))


def keks_setzen(antwort: Response, name: str) -> None:
    antwort.set_cookie(KEKS, keks_bauen(name), max_age=SITZUNG_TAGE * 24 * 3600,
                       httponly=True, samesite="lax", secure=HTTPS, path="/")


# --- Bremse gegen Durchprobieren --------------------------------------------
#
# Gezaehlt wird je **Herkunft und Name**, nicht je Name allein. Sonst kann ein
# Fremder jemanden aus dem eigenen Zugang aussperren, indem er oft genug mit
# dessen Namen danebenliegt - er braucht das Passwort gar nicht zu erraten, nur
# die Geduld. Genau das ist beim Durchprobieren herausgekommen.
_fehlversuche: dict[str, list] = {}
# Die Bremse wird aus dem Threadpool heraus angefasst, und zaehlen heisst
# lesen, aendern, schreiben. Ohne Sperre koennen zwei gleichzeitige Fehlgriffe
# denselben Stand lesen und beide auf 2 setzen - gezaehlt waere dann einer.
_bremssperre = threading.Lock()
MAX_BREMSE = 2000               # mehr Eintraege nicht; sonst waere das Fuellen
                                # dieses Woerterbuchs selbst der Angriff


def bremsschluessel(bitte: Request, name: str) -> str:
    herkunft = bitte.client.host if bitte.client else "?"
    return f"{herkunft}|{(name or '').strip().lower()}"


def _aufraeumen() -> None:
    """Abgelaufene Eintraege wegwerfen, und notfalls die aeltesten dazu."""
    jetzt = time.time()
    for schluessel, (_, bis) in list(_fehlversuche.items()):
        if bis + 3600 < jetzt:
            _fehlversuche.pop(schluessel, None)
    while len(_fehlversuche) > MAX_BREMSE:
        aeltester = min(_fehlversuche, key=lambda k: _fehlversuche[k][1])
        _fehlversuche.pop(aeltester, None)


def gebremst(wer: str) -> int:
    """Wie viele Sekunden noch zu warten sind."""
    eintrag = _fehlversuche.get(wer)
    if not eintrag:
        return 0
    anzahl, bis = eintrag
    return max(0, int(bis - time.time()))


def fehlversuch(wer: str) -> None:
    with _bremssperre:
        anzahl = (_fehlversuche.get(wer) or [0, 0])[0] + 1
        # 1-3 Versuche frei, danach steigend bis 5 Minuten
        wartezeit = 0 if anzahl <= 3 else min(300, 5 * 2 ** (anzahl - 4))
        _fehlversuche[wer] = [anzahl, time.time() + wartezeit]
        _aufraeumen()


def geklappt(wer: str) -> None:
    _fehlversuche.pop(wer, None)


# --- Seiten ------------------------------------------------------------------

_PLATZHALTER = re.compile(r"\{\{(\w+)\}\}")


def _vorlage(name: str, **werte) -> str:
    """Platzhalter fuellen - in einem Durchgang.

    Nacheinander zu ersetzen hiesse: was eingesetzt wird, wird gleich wieder
    durchsucht. Ein Wert, der selbst wie ein Platzhalter aussieht, fuellt sich
    dann mit dem naechsten - und _text() entschaerft zwar spitze Klammern,
    geschweifte aber nicht. Heute kommt dabei hoechstens eine Fassungsnummer
    an der falschen Stelle heraus; einen Schritt weiter waere es eine
    Ruecksetzmarke.
    """
    roh = (HIER / name).read_text(encoding="utf-8")
    return _PLATZHALTER.sub(
        lambda t: str(werte[t.group(1)]) if t.group(1) in werte else t.group(0), roh)


def _text(roh: str) -> str:
    """Fuer Namen, die in eine Seite geschrieben werden."""
    return (str(roh).replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


def anmeldung_melden(bitte: Request, name: str, geglueckt: bool):
    """Nachricht ueber einen Anmeldeversuch - als Nachlauf, nicht als Umweg.

    Wichtig ist das **Nachher**: verschickt wird erst, wenn die Antwort schon
    draussen ist. Sonst dauert eine Anmeldung an einem Zugang mit Adresse
    messbar laenger als an einem erfundenen Namen - und damit waere die
    Anmeldeseite wieder eine Auskunft darueber, welche Zugaenge es gibt.
    Nebenbei haengt niemand fuenfzehn Sekunden vor einer weissen Seite, nur
    weil der Mailserver gerade traeumt.
    """
    try:
        if not post.eingerichtet():
            return None
        auftrag = nutzer.meldung_faellig(name, geglueckt)
    except (nutzer.BenutzerFehler, post.PostFehler):
        return None
    if not auftrag:
        return None
    herkunft = bitte.client.host if bitte.client else "unbekannt"

    def schicken():
        try:
            post.anmeldemail(auftrag["email"], auftrag["name"], geglueckt, herkunft,
                             auftrag.get("verschluckt", 0))
        except post.PostFehler as f:
            print(f"[notizmappe] Anmeldemeldung nicht zugestellt: {f}", flush=True)

    return BackgroundTask(schicken)


@app.get("/anmelden", response_class=HTMLResponse)
def anmeldeseite(bitte: Request, fehler: str = ""):
    try:
        keiner_da = nutzer.leer()
    except nutzer.BenutzerFehler as f:
        # Lieber gar nichts anbieten als die Einrichtung: wer die hier bekommt,
        # legt sich einen Verwalter an und hat alles.
        return HTMLResponse(
            "<h2>Die Notizmappe kann ihre Zugänge nicht lesen</h2>"
            f"<p>{_text(str(f))}</p>"
            "<p>Bis das behoben ist, wird hier nichts angeboten.</p>",
            status_code=503)
    if keiner_da and nutzer.war_schon_eingerichtet():
        # Hier gab es schon Zugaenge, jetzt ist der Datenordner leer. Das ist
        # kein frischer Server, sondern ein Hinweis: Ablage umgestellt und der
        # neue Ordner ist leer, ein Mount hat nicht gegriffen, oder der Pfad
        # war vertippt. Die Ersteinrichtung hier anzubieten hiesse, dem
        # Naechstbesten einen Verwalterzugang zu schenken.
        return HTMLResponse(
            "<h2>Der Datenordner ist leer</h2>"
            "<p>Auf diesem Server gab es schon Zugänge - jetzt ist "
            f"<code>{_text(ablage.datenordner_jetzt())}</code> leer.</p>"
            "<p>Meist heißt das: die Ablage wurde umgestellt und der neue Ort ist "
            "leer, eine Freigabe hat nicht eingehängt, oder der Pfad stimmt nicht. "
            "Die bisherigen Notizen sind dabei nicht weg, sie liegen am alten Ort.</p>"
            "<p>Eine Ersteinrichtung wird hier mit Absicht nicht angeboten - wer "
            "sie bekäme, hätte einen Verwalterzugang zu diesem Server.</p>"
            "<p>Im Protokoll steht, was beim Start passiert ist: "
            "<code>docker compose logs --tail 40 notizmappe</code></p>",
            status_code=503)
    if keiner_da:
        return HTMLResponse(_vorlage("einrichten.html", fehler=_text(fehler),
                                     fassung=DESKTOP_FASSUNG))
    return HTMLResponse(_vorlage("anmelden.html", fehler=_text(fehler),
                                 fassung=DESKTOP_FASSUNG))


@app.post("/anmelden")
def anmelden(bitte: Request, name: str = Form(""), passwort: str = Form("")):
    wer = bremsschluessel(bitte, name)
    warte = gebremst(wer)
    if warte:
        return RedirectResponse(f"/anmelden?fehler=Zu+viele+Versuche.+Bitte+{warte}+Sekunden+warten.",
                                status_code=303)
    try:
        b = nutzer.pruefen(name, passwort)
    except nutzer.BenutzerFehler as f:
        return RedirectResponse(f"/anmelden?fehler={urllib.parse.quote_plus(str(f))}",
                                status_code=303)
    if not b:
        fehlversuch(wer)
        # Nicht sagen, ob der Name oder das Passwort falsch war: sonst ist die
        # Seite eine Auskunft darueber, welche Namen es gibt.
        return RedirectResponse("/anmelden?fehler=Name+oder+Passwort+stimmt+nicht.",
                                status_code=303,
                                background=anmeldung_melden(bitte, name, False))
    geklappt(wer)
    if nutzer.zweiter_schritt_noetig(b["name"]):
        antwort = RedirectResponse("/zweiter-schritt", status_code=303)
        antwort.set_cookie(HALBKEKS, halbkeks_bauen(b["name"]),
                           max_age=HALB_MINUTEN * 60, httponly=True,
                           samesite="lax", secure=HTTPS, path="/")
        return antwort
    nutzer.gesehen(b["name"])
    antwort = RedirectResponse("/", status_code=303,
                               background=anmeldung_melden(bitte, b["name"], True))
    keks_setzen(antwort, b["name"])
    return antwort


# --- Passwort vergessen ------------------------------------------------------
#
# Der einzige Weg in einen Zugang hinein, der ohne Passwort auskommt. Deshalb
# drei Dinge, die nicht verhandelbar sind:
#
# 1. Die Antwort ist immer dieselbe - auch bei einem Namen, den es nicht gibt.
#    Sonst ist die Seite eine Auskunft darueber, welche Zugaenge es gibt.
# 2. Die Marke steht gehasht in der Benutzerdatei, gilt 30 Minuten und genau
#    einmal.
# 3. Die Adresse im Link kommt aus den Einstellungen, nicht aus dem Host-Kopf
#    der Anfrage. Sonst schickt der Server auf Zuruf einen Link, der auf den
#    Rechner des Fragenden zeigt - und faengt dort das neue Passwort ab.
MARKE_MUSTER = re.compile(r"^[A-Za-z0-9_-]{10,200}$")
VERGESSEN_ANTWORT = ("Wenn es diesen Zugang gibt und eine Adresse hinterlegt ist, "
                     "ist eine Nachricht unterwegs.")


@app.get("/passwort-vergessen", response_class=HTMLResponse)
def vergessen_seite(fehler: str = "", hinweis: str = ""):
    if not post.eingerichtet():
        return HTMLResponse(_vorlage("vergessen.html", fehler="",
                                     hinweis="Auf diesem Server ist kein Mailversand "
                                             "eingerichtet - bitte an die Verwaltung wenden.",
                                     aus="disabled", fassung=DESKTOP_FASSUNG))
    return HTMLResponse(_vorlage("vergessen.html", fehler=_text(fehler),
                                 hinweis=_text(hinweis), aus="",
                                 fassung=DESKTOP_FASSUNG))


@app.post("/passwort-vergessen")
async def vergessen(bitte: Request, wer: str = Form("")):
    if not post.eingerichtet():
        return RedirectResponse("/passwort-vergessen", status_code=303)
    schluessel = bremsschluessel(bitte, "vergessen")
    if gebremst(schluessel):
        # Auch hier keine andere Auskunft als sonst: die Bremse soll niemandem
        # verraten, dass er einen Treffer gelandet hat.
        return RedirectResponse(
            f"/passwort-vergessen?hinweis={urllib.parse.quote_plus(VERGESSEN_ANTWORT)}",
            status_code=303)
    fehlversuch(schluessel)
    auftrag = None
    try:
        auftrag = await run_in_threadpool(nutzer.rueckstellung_anlegen, wer)
    except nutzer.BenutzerFehler as f:
        # Dem Fragenden sagt das nichts - im Protokoll steht es, damit man
        # nachsehen kann, wenn sich jemand beschwert, es komme nichts an.
        print(f"[notizmappe] Zuruecksetzen fehlgeschlagen: {f}", flush=True)

    def schicken():
        try:
            post.ruecksetzmail(auftrag["email"], auftrag["name"], auftrag["marke"])
        except post.PostFehler as f:
            print(f"[notizmappe] Ruecksetzmail nicht zugestellt: {f}", flush=True)

    # Verschickt wird NACH der Antwort. Die Antwort ist zwar immer dieselbe -
    # aber nicht gleich schnell: ein Name mit hinterlegter Adresse dauerte
    # genau so lange wie das Gespraech mit dem Mailserver, ein erfundener kam
    # sofort zurueck. Damit war die Seite ueber die Uhr doch wieder eine
    # Auskunft darueber, welche Zugaenge es gibt. Bei der Anmeldemeldung steht
    # es aus demselben Grund so.
    return RedirectResponse(
        f"/passwort-vergessen?hinweis={urllib.parse.quote_plus(VERGESSEN_ANTWORT)}",
        status_code=303,
        background=BackgroundTask(schicken) if auftrag else None)


@app.get("/neues-passwort", response_class=HTMLResponse)
def neues_passwort_seite(marke: str = "", fehler: str = ""):
    if not MARKE_MUSTER.match(marke or "") or not nutzer.rueckstellung_name(marke):
        return HTMLResponse(_vorlage("neues-passwort.html", marke="", aus="disabled",
                                     fehler="Dieser Link gilt nicht mehr. "
                                            "Bitte neu anfordern.",
                                     fassung=DESKTOP_FASSUNG))
    return HTMLResponse(_vorlage("neues-passwort.html", marke=_text(marke), aus="",
                                 fehler=_text(fehler), fassung=DESKTOP_FASSUNG))


@app.post("/neues-passwort")
def neues_passwort(marke: str = Form(""), passwort: str = Form(""),
                   passwort2: str = Form("")):
    ziel = f"/neues-passwort?marke={urllib.parse.quote_plus(marke)}&fehler="
    if not MARKE_MUSTER.match(marke or ""):
        return RedirectResponse("/anmelden?fehler=Dieser+Link+gilt+nicht+mehr.", status_code=303)
    if passwort != passwort2:
        return RedirectResponse(ziel + "Die+Passw%C3%B6rter+sind+nicht+gleich.",
                                status_code=303)
    try:
        nutzer.rueckstellung_einloesen(marke, passwort)
    except nutzer.BenutzerFehler as f:
        return RedirectResponse(ziel + urllib.parse.quote_plus(str(f)), status_code=303)
    # Kein Keks, keine Anmeldung nebenbei: wer das Passwort gesetzt hat, meldet
    # sich damit an. Sonst waere der Link ein Weg hinein, ohne es zu kennen.
    return RedirectResponse("/anmelden?fehler=Passwort+gesetzt.+Bitte+anmelden.",
                            status_code=303)


@app.get("/zweiter-schritt", response_class=HTMLResponse)
def zweiter_schritt_seite(bitte: Request, fehler: str = "", hinweis: str = ""):
    wer = halbkeks_lesen(bitte.cookies.get(HALBKEKS))
    if not wer:
        return RedirectResponse("/anmelden", status_code=303)
    stand = nutzer.zwei_schritte_stand(wer)
    # Die Seite sagt nur das, was fuer diesen Zugang auch gilt: ohne App kein
    # Satz ueber die App, ohne Mailweg kein Knopf dafuer.
    return HTMLResponse(_vorlage(
        "zweischritt.html", wer=_text(wer), fehler=_text(fehler),
        hinweis=_text(hinweis),
        woher=("Gib den Code aus deiner Authenticator-App ein"
               if stand["an"] else "Gib den Code aus der Mail ein"),
        mailform=('<form method="post" action="/zweiter-schritt/mail">'
                  '<button type="submit" class="flach">Code per Mail schicken</button>'
                  '</form>' if stand["mail"] else ""),
        appteil=("" if stand["an"] else "hidden")))


@app.post("/zweiter-schritt/mail")
def zweiter_schritt_mail(bitte: Request):
    """Einen frischen Code an die Adresse aus dem Profil schicken.

    Dieselbe Bremse wie die Codeeingabe, und sie zaehlt mit: sonst waere der
    Knopf ein Weg, jemandem beliebig viele Mails zu schicken - das Passwort
    reicht dafuer, der zweite Schritt ist ja noch offen.
    """
    wer = halbkeks_lesen(bitte.cookies.get(HALBKEKS))
    if not wer:
        return RedirectResponse("/anmelden?fehler=Bitte+neu+anmelden.", status_code=303)
    bremse = bremsschluessel(bitte, wer + "/zweitermail")
    warte = gebremst(bremse)
    if warte:
        return RedirectResponse(
            f"/zweiter-schritt?fehler=Zu+viele+Versuche.+Bitte+{warte}+Sekunden+warten.",
            status_code=303)
    fehlversuch(bremse)
    ziel = nutzer.email_von(wer)
    try:
        code = nutzer.mailcode_erzeugen(wer)
        post.senden(ziel, "Notizmappe: Code zum Anmelden",
                    f"Dein Code lautet: {code}\n\n"
                    f"Er gilt {nutzer.MAILCODE_MINUTEN} Minuten und genau einmal.\n\n"
                    "Hast du dich gerade nicht angemeldet, dann kennt jemand dein "
                    "Passwort - ändere es, sobald du wieder hineinkommst.\n")
    except (nutzer.BenutzerFehler, post.PostFehler) as f:
        return RedirectResponse(f"/zweiter-schritt?fehler={urllib.parse.quote_plus(str(f))}",
                                status_code=303)
    return RedirectResponse("/zweiter-schritt?hinweis=Der+Code+ist+unterwegs.",
                            status_code=303)


@app.post("/zweiter-schritt")
def zweiter_schritt(bitte: Request, code: str = Form("")):
    wer = halbkeks_lesen(bitte.cookies.get(HALBKEKS))
    if not wer:
        return RedirectResponse("/anmelden?fehler=Bitte+neu+anmelden.", status_code=303)
    bremse = bremsschluessel(bitte, wer + "/zweiter")
    warte = gebremst(bremse)
    if warte:
        return RedirectResponse(
            f"/zweiter-schritt?fehler=Zu+viele+Versuche.+Bitte+{warte}+Sekunden+warten.",
            status_code=303)
    if not nutzer.zweiter_schritt_pruefen(wer, code):
        fehlversuch(bremse)
        # Ein schon benutzter Code ist kein falscher. Wer das nicht
        # auseinanderhaelt, schickt jemanden die Uhr seines Telefons
        # nachstellen, obwohl er nur den naechsten Code abwarten muss.
        grund = ("Diesen+Code+hast+du+schon+benutzt+-+bitte+den+n%C3%A4chsten+abwarten."
                 if nutzer.zweiter_schritt_verbraucht(wer, code)
                 else "Der+Code+stimmt+nicht.")
        # Auch das ist ein Anmeldeversuch - und zwar einer von jemandem, der das
        # Passwort schon hat. Der gehoert erst recht gemeldet.
        return RedirectResponse(f"/zweiter-schritt?fehler={grund}",
                                status_code=303,
                                background=anmeldung_melden(bitte, wer, False))
    geklappt(bremse)
    nutzer.gesehen(wer)
    antwort = RedirectResponse("/", status_code=303,
                               background=anmeldung_melden(bitte, wer, True))
    keks_setzen(antwort, wer)
    antwort.delete_cookie(HALBKEKS, path="/")
    return antwort


@app.post("/einrichten")
def einrichten(name: str = Form(""), passwort: str = Form(""), passwort2: str = Form("")):
    """Nur solange es keinen einzigen Benutzer gibt."""
    try:
        if not nutzer.leer():
            return RedirectResponse("/anmelden", status_code=303)
    except nutzer.BenutzerFehler:
        # Unlesbare Datei ist nicht dasselbe wie "noch niemand da".
        return RedirectResponse("/anmelden", status_code=303)
    if nutzer.war_schon_eingerichtet():
        # Siehe /anmelden: leerer Datenordner auf einem Server, der schon lief.
        return RedirectResponse("/anmelden", status_code=303)
    if passwort != passwort2:
        return RedirectResponse("/anmelden?fehler=Die+Passw%C3%B6rter+sind+nicht+gleich.", status_code=303)
    try:
        nutzer.anlegen(name, passwort, verwalter=True)
    except nutzer.BenutzerFehler as f:
        # In eine Adresse gehoert eine Adress-Kodierung, keine HTML-Kodierung:
        # die Anmeldeseite escapet selbst noch einmal, und dann stand da
        # &quot; statt eines Anfuehrungszeichens.
        return RedirectResponse(f"/anmelden?fehler={urllib.parse.quote_plus(str(f))}",
                                status_code=303)
    nutzer.einrichtung_merken()
    antwort = RedirectResponse("/", status_code=303)
    keks_setzen(antwort, (name or "").strip().lower())
    return antwort


@app.post("/abmelden")
@app.get("/abmelden")
def abmelden():
    antwort = RedirectResponse("/anmelden", status_code=303)
    antwort.delete_cookie(KEKS, path="/")
    # Den halben auch. Wer beim zweiten Schritt stand und dann abmeldet, liess
    # sonst eine halbe Anmeldung liegen: mit dem Halbkeks allein reicht ein
    # gueltiger Code, um daraus eine volle Sitzung zu machen - abgemeldet hin
    # oder her.
    antwort.delete_cookie(HALBKEKS, path="/")
    return antwort


@app.get("/", response_class=HTMLResponse)
def mappe(bitte: Request):
    if not angemeldet(bitte):
        return RedirectResponse("/anmelden", status_code=303)
    roh = (OBERFLAECHE / "index.html").read_text(encoding="utf-8")
    # Der Stellvertreter muss **vor** mappe.js geladen sein, sonst sucht die
    # Oberflaeche ein Fenster, das es hier nicht gibt. Eine Zeile eingesetzt,
    # sonst nichts - die Datei selbst bleibt, wie sie im Desktop-Repo liegt.
    marke = '<script src="mappe.js"></script>'
    if marke not in roh:
        raise RuntimeError("In index.html steht kein mappe.js - falsche Desktop-Fassung?")
    roh = roh.replace(marke, '<script src="shim.js"></script>\n' + marke)
    return HTMLResponse(roh, headers={"Cache-Control": "no-store"})


@app.get("/shim.js")
def shim():
    return FileResponse(HIER / "shim.js", media_type="application/javascript",
                        headers={"Cache-Control": "no-store"})


# --- Anhaenge herunterladen --------------------------------------------------
#
# Am Desktop oeffnet bruecke.py einen Anhang mit dem Programm des Systems oder
# legt ihn ueber den Dialog ab. Beides gibt es hier nicht, also macht shim.js
# daraus einen Download auf diese Stelle. Die Oberflaeche selbst bleibt gleich.

@app.get("/anhang")
def anhang(bitte: Request, notizbuch: str = "", abschnitt: str = "",
           name: str = "", datei: str = ""):
    wer = angemeldet(bitte)
    if not wer:
        return RedirectResponse("/anmelden", status_code=303)
    if "lesen" not in rechte_hier(wer):
        return JSONResponse({"fehler": "Dafür fehlt deiner Rolle das Recht zum Lesen."},
                            status_code=403)
    try:
        with _arbeit:
            os.environ["NOTIZEN_ORDNER"] = str(arbeitsordner(wer))
            os.environ["NOTIZMAPPE_KONFIG"] = str(nutzer.konfigordner(wer))
            pfad = speicher.anhang_lesen(notizbuch, abschnitt, name, datei)
            inhalt = speicher.anhang_inhalt(notizbuch, abschnitt, name, datei)
            dateiname = pfad.name
    except Exception as f:                                  # noqa: BLE001
        return JSONResponse({"fehler": f"Gibt es nicht: {f}"}, status_code=404)
    # Immer als Anhang und als Strom von Bytes: eine hochgeladene HTML- oder
    # SVG-Datei soll der Browser nicht anzeigen und schon gar nicht ausfuehren.
    return Response(inhalt, media_type="application/octet-stream", headers={
        "Content-Disposition": f'attachment; filename="{dateiname}"',
        "X-Content-Type-Options": "nosniff",
    })


# --- Benutzer verwalten ------------------------------------------------------
#
# Eine eigene Seite unter /benutzer, kein Knopf in der Oberflaeche: die soll in
# beiden Fassungen gleich aussehen, und einen Benutzerknopf gibt es am Desktop
# nicht.

def _eigener_aufruf(bitte: Request) -> bool:
    """Kommt der Aufruf aus der eigenen Oberflaeche?

    Einen eigenen Kopf kann eine fremde Seite nicht mitschicken, ohne dass der
    Browser vorher um Erlaubnis fragt. SameSite am Keks ist die zweite Reihe -
    aber eben nur die zweite, und sie haengt am Browser. Die Bruecke und die
    Verwaltung pruefen das laengst; die Routen, an denen die Zugangsdaten
    fuer Mail und NAS haengen, taten es nicht.
    """
    return bitte.headers.get("x-notizmappe") == "1"


def _verwalter(bitte: Request) -> str | None:
    """Wer darf Benutzer und Rollen verwalten?"""
    wer = angemeldet(bitte)
    if wer and "benutzer" in nutzer.rechte_von(wer):
        return wer
    return None


def _nur_verwalter(bitte: Request) -> str:
    wer = _verwalter(bitte)
    if not wer:
        raise HTTPException(status_code=403, detail="Das darf nur, wer Benutzer verwalten kann.")
    return wer


@app.post("/aktualisieren")
async def aktualisieren(bitte: Request):
    """Die neue Fassung bereitlegen und neu starten.

    Das Nachladen laeuft in einem Nebenlauf, weil es ein paar Sekunden dauert
    und sonst die ganze Oberflaeche steht. Neu gestartet wird erst, nachdem die
    Antwort draussen ist - sonst saehe der Browser nur einen Abbruch und
    niemand wuesste, ob es geklappt hat.
    """
    _nur_verwalter(bitte)
    if not _eigener_aufruf(bitte):
        return JSONResponse({"fehler": "Falscher Aufruf"}, status_code=400)
    hier = Path(__file__).resolve().parent.parent / "requirements.txt"
    try:
        ergebnis = await run_in_threadpool(selbst.vorbereiten, DATEN,
                                           FASSUNG, hier)
    except selbst.SelbstFehler as f:
        return JSONResponse({"fehler": str(f)}, status_code=400)
    except Exception as f:                                      # noqa: BLE001
        return JSONResponse({"fehler": f"Das Nachladen ging schief: {f}"},
                            status_code=502)
    if ergebnis.get("getan"):
        threading.Timer(1.5, lambda: os._exit(0)).start()
    return ergebnis


@app.post("/aktualisieren/zurueck")
def aktualisieren_zurueck(bitte: Request):
    """Die nachgeladene Fassung fallen lassen - zurueck auf die aus dem Image."""
    _nur_verwalter(bitte)
    if not _eigener_aufruf(bitte):
        return JSONResponse({"fehler": "Falscher Aufruf"}, status_code=400)
    ergebnis = selbst.zuruecknehmen(DATEN)
    # Nur neu starten, wenn es auch etwas zurueckzunehmen gab. Vorher flog bei
    # jedem Druck auf den Knopf jeder aus seiner Sitzung - auch dann, wenn hier
    # laengst die Fassung aus dem Image lief.
    if ergebnis.get("getan"):
        threading.Timer(1.5, lambda: os._exit(0)).start()
    return ergebnis


@app.get("/ablage")
def ablage_lesen(bitte: Request):
    """Wo die Notizen liegen - und ob das gerade wirklich so ist."""
    _nur_verwalter(bitte)
    return ablage.stand()


# Die Designs stehen in shim.js - hier wird nur gemerkt, welches einer gewaehlt
# hat. Die Liste ist trotzdem hier, damit der Server nichts annimmt, was die
# Oberflaeche gar nicht kennt.
AUSSEHEN = ("system", "hell", "dunkel", "mitternacht", "sepia", "wald",
            "flieder", "kontrast", "eigene")

# Die Namen, aus denen die Oberflaeche besteht. Mehr wird nicht angenommen:
# was hier hereinkommt, landet als CSS-Eigenschaft am <html>, und eine Liste
# dessen, was erlaubt ist, ist dort besser als eine Liste dessen, was es nicht
# sein darf.
FARBNAMEN = ("--papier", "--linie", "--schrift", "--matt", "--leiste",
             "--flaeche", "--akzent", "--warnung", "--kasten-rand")
FARBWERT = re.compile(r"^#[0-9a-fA-F]{6}$")


@app.get("/aussehen")
def aussehen_lesen(bitte: Request):
    """Welches Design dieser Benutzer gewaehlt hat.

    Pro Benutzer, nicht pro Browser: wer sich an einem anderen Rechner
    anmeldet, soll seine Oberflaeche wiedererkennen.
    """
    wer = angemeldet(bitte)
    if not wer:
        return JSONResponse({"fehler": "Nicht angemeldet"}, status_code=401)
    try:
        roh = json.loads((nutzer.konfigordner(wer) / "aussehen.json")
                         .read_text(encoding="utf-8"))
        gewaehlt = roh.get("thema")
        eigene = roh.get("farben") if isinstance(roh.get("farben"), dict) else {}
    except (OSError, ValueError, AttributeError):
        gewaehlt, eigene = None, {}
    return {"thema": gewaehlt if gewaehlt in AUSSEHEN else "system",
            "farben": {k: v for k, v in eigene.items() if k in FARBNAMEN},
            "moeglich": list(AUSSEHEN)}


@app.post("/aussehen")
async def aussehen_setzen(bitte: Request):
    wer = angemeldet(bitte)
    if not wer:
        return JSONResponse({"fehler": "Nicht angemeldet"}, status_code=401)
    if not _eigener_aufruf(bitte):
        return JSONResponse({"fehler": "Falscher Aufruf"}, status_code=400)
    rumpf = await _rumpf_von(bitte)
    gewaehlt = str(rumpf.get("thema") or "").strip()
    if gewaehlt not in AUSSEHEN:
        return JSONResponse({"fehler": f"Unbekanntes Design: {gewaehlt!r}"},
                            status_code=400)

    # Eigene Farben: nur die bekannten Namen, nur #rrggbb. Was hier
    # durchkaeme, stuende spaeter als CSS-Eigenschaft am <html>.
    eigene = {}
    roh = rumpf.get("farben")
    if isinstance(roh, dict):
        for name, wert in roh.items():
            if name not in FARBNAMEN:
                return JSONResponse({"fehler": f"Unbekannte Farbe: {name!r}"},
                                    status_code=400)
            if not isinstance(wert, str) or not FARBWERT.match(wert):
                return JSONResponse(
                    {"fehler": f"{name} muss eine Farbe wie #336699 sein, nicht {wert!r}"},
                    status_code=400)
            eigene[name] = wert.lower()
    if gewaehlt == "eigene" and len(eigene) != len(FARBNAMEN):
        return JSONResponse({"fehler": "Für eigene Farben müssen alle neun gesetzt sein."},
                            status_code=400)

    ziel = nutzer.konfigordner(wer) / "aussehen.json"
    # Eindeutig je Aufruf: zwei Browser desselben Menschen, die gleichzeitig
    # speichern, schrieben sonst in dieselbe Zwischendatei - und einer von
    # beiden ersetzte das Ziel durch eine halb geschriebene.
    vorlaeufig = ziel.with_name(f".aussehen.{os.getpid()}.{threading.get_ident()}.neu")
    try:
        vorlaeufig.write_text(json.dumps({"thema": gewaehlt, "farben": eigene}),
                              encoding="utf-8")
        os.replace(vorlaeufig, ziel)
    except OSError as f:
        return JSONResponse({"fehler": f"Ließ sich nicht merken: {f.strerror}"},
                            status_code=500)
    return {"thema": gewaehlt, "farben": eigene}


@app.get("/profil")
def profil_lesen(bitte: Request):
    """Das eigene Konto - und nur das.

    Bewusst getrennt von /verwaltung: dort geht es um andere Leute, hier um
    einen selbst. Wer kein Verwalter ist, hatte bisher ueberhaupt keine
    Stelle, an der er sein eigenes Passwort aendern konnte.
    """
    wer = angemeldet(bitte)
    if not wer:
        return JSONResponse({"fehler": "Nicht angemeldet"}, status_code=401)
    rechte = sorted(nutzer.rechte_von(wer))
    return {"ich": wer, "rechte": rechte,
            "rolle": ("Verwalter" if "benutzer" in rechte
                      else ("Benutzer" if "schreiben" in rechte else "Gast")),
            # Einer der beiden Wege genuegt - die Oberflaeche fragt damit nur,
            # ob nach dem Passwort noch etwas kommt.
            "zwei": nutzer.zweiter_schritt_noetig(wer),
            "email": nutzer.email_von(wer),
            "melde": nutzer.meldung_von(wer),
            "post_an": post.eingerichtet(),
            "darf_verwalten": "benutzer" in rechte}


@app.post("/profil/email")
async def profil_email(bitte: Request):
    """Die eigene Adresse eintragen oder wieder loeschen.

    Freiwillig. Sie hat genau einen Zweck: den Link zum Zuruecksetzen. Deshalb
    steht sie auch nur im eigenen Profil - ein Verwalter, der sie fuer andere
    eintragen koennte, koennte sich damit fremde Zugaenge schicken lassen.
    """
    wer = angemeldet(bitte)
    if not wer:
        return JSONResponse({"fehler": "Nicht angemeldet"}, status_code=401)
    if not _eigener_aufruf(bitte):
        return JSONResponse({"fehler": "Falscher Aufruf"}, status_code=400)
    rumpf = await _rumpf_von(bitte)
    try:
        nutzer.email_setzen(wer, str(rumpf.get("email") or ""))
    except nutzer.BenutzerFehler as f:
        return JSONResponse({"fehler": str(f)}, status_code=400)
    neue = nutzer.email_von(wer)
    return {"email": neue, "melde": nutzer.meldung_von(wer),
            "hinweis": ("Adresse gespeichert." if neue
                        else "Adresse entfernt - ohne sie geht kein Zurücksetzen.")}


@app.post("/profil/meldung")
async def profil_meldung(bitte: Request):
    """Wann der Zugang Bescheid gibt: aus, nur fehlgeschlagene, alle."""
    wer = angemeldet(bitte)
    if not wer:
        return JSONResponse({"fehler": "Nicht angemeldet"}, status_code=401)
    if not _eigener_aufruf(bitte):
        return JSONResponse({"fehler": "Falscher Aufruf"}, status_code=400)
    rumpf = await _rumpf_von(bitte)
    try:
        nutzer.meldung_setzen(wer, str(rumpf.get("art") or ""))
    except nutzer.BenutzerFehler as f:
        return JSONResponse({"fehler": str(f)}, status_code=400)
    art = nutzer.meldung_von(wer)
    return {"melde": art,
            "hinweis": {"aus": "Es kommt keine Nachricht mehr.",
                        "fehler": "Nachricht bei fehlgeschlagenen Versuchen.",
                        "alle": "Nachricht bei jeder Anmeldung."}[art]}


# --- Mailversand ------------------------------------------------------------

@app.get("/post")
def post_lesen(bitte: Request):
    wer = angemeldet(bitte)
    if not wer or "benutzer" not in nutzer.rechte_von(wer):
        return JSONResponse({"fehler": "Dafür fehlt das Recht"}, status_code=403)
    return post.stand()


@app.post("/post")
async def post_setzen(bitte: Request):
    wer = angemeldet(bitte)
    if not wer or "benutzer" not in nutzer.rechte_von(wer):
        return JSONResponse({"fehler": "Dafür fehlt das Recht"}, status_code=403)
    if not _eigener_aufruf(bitte):
        return JSONResponse({"fehler": "Falscher Aufruf"}, status_code=400)
    rumpf = await _rumpf_von(bitte)
    # Kein Passwort im Rumpf heisst "das bisherige behalten" - sonst muesste
    # man es bei jeder Kleinigkeit neu eintippen.
    passwort = rumpf.get("passwort")
    try:
        post.setzen(an=bool(rumpf.get("an")), server=rumpf.get("server", ""),
                    port=rumpf.get("port"), sicherheit=rumpf.get("sicherheit", "starttls"),
                    benutzer=rumpf.get("benutzer", ""),
                    passwort=None if passwort in (None, "") else str(passwort),
                    absender=rumpf.get("absender", ""), stelle=rumpf.get("stelle", ""))
    except post.PostFehler as f:
        return JSONResponse({"fehler": str(f)}, status_code=400)
    stand = post.stand()
    stand["hinweis"] = "Gespeichert."
    return stand


@app.post("/post/probe")
async def post_probe(bitte: Request):
    """Testnachricht an die eigene Adresse. Ohne das merkt man den Tippfehler
    erst, wenn jemand sein Passwort braucht."""
    wer = angemeldet(bitte)
    if not wer or "benutzer" not in nutzer.rechte_von(wer):
        return JSONResponse({"fehler": "Dafür fehlt das Recht"}, status_code=403)
    if not _eigener_aufruf(bitte):
        return JSONResponse({"fehler": "Falscher Aufruf"}, status_code=400)
    ziel = nutzer.email_von(wer)
    if not ziel:
        return JSONResponse({"fehler": "Erst im eigenen Profil eine Adresse eintragen - "
                                       "die Testnachricht geht dorthin."}, status_code=400)
    try:
        await run_in_threadpool(post.probe, ziel)
    except post.PostFehler as f:
        return JSONResponse({"fehler": str(f)}, status_code=400)
    return {"hinweis": f"Testnachricht an {ziel} abgeschickt."}


@app.post("/profil/passwort")
async def profil_passwort(bitte: Request):
    """Sein eigenes Passwort aendern - mit dem alten als Nachweis.

    Das alte Passwort ist hier kein Formalismus: wer an einem offen stehenden
    Rechner vorbeikommt, soll nicht in zwei Klicks den Zugang uebernehmen
    koennen. Und weil passwort_setzen die Sitzungsmarke mitaendert, fliegen
    danach ohnehin alle anderen Sitzungen heraus.
    """
    wer = angemeldet(bitte)
    if not wer:
        return JSONResponse({"fehler": "Nicht angemeldet"}, status_code=401)
    if not _eigener_aufruf(bitte):
        return JSONResponse({"fehler": "Falscher Aufruf"}, status_code=400)
    rumpf = await _rumpf_von(bitte)
    alt = str(rumpf.get("alt") or "")
    neu = str(rumpf.get("neu") or "")
    if not nutzer.pruefen(wer, alt):
        return JSONResponse({"fehler": "Das bisherige Passwort stimmt nicht."},
                            status_code=400)
    try:
        nutzer.passwort_setzen(wer, neu)
    except nutzer.BenutzerFehler as f:
        return JSONResponse({"fehler": str(f)}, status_code=400)
    antwort = JSONResponse({"hinweis": "Passwort geändert. Andere Sitzungen sind "
                                       "damit abgemeldet."})
    keks_setzen(antwort, wer)
    return antwort


@app.post("/ablage/pruefen")
async def ablage_pruefen(bitte: Request):
    """Taugt dieser Ordner? Antwort, bevor etwas gespeichert wird."""
    _nur_verwalter(bitte)
    if not _eigener_aufruf(bitte):
        return JSONResponse({"fehler": "Falscher Aufruf"}, status_code=400)
    rumpf = await _rumpf_von(bitte)
    gut, text = ablage.ordner_pruefen(str(rumpf.get("pfad") or "").strip())
    return {"gut": gut, "text": text}


@app.post("/ablage")
async def ablage_setzen(bitte: Request):
    """Die Ablage einstellen. Wirksam wird sie beim naechsten Start.

    Eingehaengt wird hier mit Absicht nicht: der Serverprozess hat die Rechte
    dafuer laengst abgelegt (und soll sie auch nicht haben). start.py macht es
    in dem Moment, in dem er noch root ist.
    """
    _nur_verwalter(bitte)
    if not _eigener_aufruf(bitte):
        return JSONResponse({"fehler": "Falscher Aufruf"}, status_code=400)
    rumpf = await _rumpf_von(bitte)
    try:
        neu = ablage.pruefen(rumpf)
        ablage.schreiben(neu, str(rumpf.get("passwort") or ""))
    except ablage.AblageFehler as f:
        return JSONResponse({"fehler": str(f)}, status_code=400)
    except OSError as f:
        return JSONResponse({"fehler": f"Die Einstellung ließ sich nicht ablegen: {f}"},
                            status_code=500)
    stand = ablage.stand()
    if neu["art"] == "lokal":
        stand["hinweis"] = "Beim nächsten Start liegen die Notizen wieder im Volume."
    elif not stand["darf"]:
        stand["hinweis"] = (
            "Gespeichert - aber einhängen darf dieser Container nicht. Dafür muss in "
            "der docker-compose.yml beim Dienst notizmappe stehen:\n"
            "    cap_add:\n      - SYS_ADMIN\n"
            "Danach docker compose up -d.")
    else:
        stand["hinweis"] = ("Gespeichert. Beim nächsten Start wird eingehängt - "
                            "docker compose restart notizmappe.")
    return stand


# --- Eigene Speicher ------------------------------------------------------------
#
# Jeder richtet seine eigenen ein - kein Verwalterrecht noetig, aber
# schreiben muss man duerfen: ein Gast soll keine Verbindung zu irgendeinem
# Rechner im Netz aufbauen lassen koennen.

def _speicher_wer(bitte: Request) -> tuple[str | None, JSONResponse | None]:
    wer = angemeldet(bitte)
    if not wer:
        return None, JSONResponse({"fehler": "Nicht angemeldet"}, status_code=401)
    if bitte.method == "POST" and not _eigener_aufruf(bitte):
        return None, JSONResponse({"fehler": "Falscher Aufruf"}, status_code=400)
    if "schreiben" not in nutzer.rechte_von(wer):
        return None, JSONResponse({"fehler": "Dafür fehlt deiner Rolle das Recht zu schreiben."},
                                  status_code=403)
    return wer, None


def _speicher_stand(wer: str) -> dict:
    stand = speicherorte.lesen(wer)
    return {
        "aktiv": stand["aktiv"],
        "standard_aus": stand["standard_aus"],
        "standard_leer": speicherorte.leer(nutzer.notizordner(wer)),
        # Was im Formular stand - ohne Passwort, das geht nie zurueck.
        "orte": [{**{k: o[k] for k in ("kennung", "name", "art", "wirt", "freigabe", "adresse",
                                       "anbieter", "port", "benutzer", "unterordner") if k in o},
                  **speicherorte.zustand(wer, o["kennung"])} for o in stand["orte"]],
    }


@app.get("/speicher")
def speicher_lesen(bitte: Request):
    wer, nein = _speicher_wer(bitte)
    return nein or _speicher_stand(wer)


@app.post("/speicher")
async def speicher_anlegen(bitte: Request):
    """Neuen Speicher verbinden. Erst wenn die Verbindung klappt, wird er
    gespeichert - ein Eintrag, der nie ging, waere nur ein roter Abschnitt
    mehr in der Leiste."""
    wer, nein = _speicher_wer(bitte)
    if nein:
        return nein
    rumpf = await _rumpf_von(bitte)
    try:
        da = await run_in_threadpool(speicherorte.anlegen, wer, rumpf)
    except speicherorte.SpeicherortFehler as f:
        return JSONResponse({"fehler": str(f)}, status_code=400)
    stand = _speicher_stand(wer)
    stand["hinweis"] = ("Verbunden. Was dort schon liegt, kommt beim ersten Abgleich herüber."
                        if da.get("dateien") else "Verbunden.")
    return stand


@app.post("/speicher/{was}")
async def speicher_aendern(was: str, bitte: Request):
    wer, nein = _speicher_wer(bitte)
    if nein:
        return nein
    rumpf = await _rumpf_von(bitte)
    kennung = str(rumpf.get("kennung") or "")
    hinweis = ""
    try:
        if was == "entfernen":
            hinweis = await run_in_threadpool(speicherorte.entfernen, wer, kennung)
        elif was == "abgleichen":
            if not speicherorte.ort(wer, kennung):
                raise speicherorte.SpeicherortFehler("Diesen Speicher gibt es nicht.")
            z = await run_in_threadpool(speicherorte.abgleichen, wer, kennung)
            hinweis = "Abgeglichen." if z["stand"] == "ok" else z["fehler"]
        elif was == "standard":
            await run_in_threadpool(speicherorte.standard_aus, wer, bool(rumpf.get("aus")))
        elif was == "uebertragen":
            hinweis = await run_in_threadpool(_alles_uebertragen, wer, kennung)
        else:
            return JSONResponse({"fehler": "Unbekannt"}, status_code=404)
    except speicherorte.SpeicherortFehler as f:
        return JSONResponse({"fehler": str(f)}, status_code=400)
    stand = _speicher_stand(wer)
    stand["hinweis"] = hinweis
    return stand


def _alles_uebertragen(wer: str, kennung: str) -> str:
    """Jedes Notizbuch aus dem Standardordner in diesen Speicher."""
    if not speicherorte.ort(wer, kennung):
        raise speicherorte.SpeicherortFehler("Diesen Speicher gibt es nicht.")
    if speicherorte.lesen(wer)["standard_aus"]:
        raise speicherorte.SpeicherortFehler("Der Standardordner ist abgeschaltet.")
    quelle = nutzer.notizordner(wer)
    buecher = sorted(c.name for c in quelle.iterdir()
                     if c.is_dir() and not c.name.startswith("."))
    if not buecher:
        return "Im Standardordner liegt nichts."
    fertig, schief = 0, []
    for b in buecher:
        try:
            _verschieben(wer, {"art": "notizbuch",
                               "von": {"quelle": speicherorte.STANDARD, "pfad": [b]},
                               "nach": {"quelle": kennung, "pfad": []}})
            fertig += 1
        except (speicherorte.SpeicherortFehler, speicher.SpeicherFehler, OSError) as f:
            schief.append(f"{b}: {f}")
    text = f"{fertig} von {len(buecher)} Notizbüchern übertragen."
    if schief:
        text += " Nicht übertragen: " + "; ".join(schief)
    return text


_fassung_geholt = [0.0, {}]


@app.get("/fassung")
def fassung(bitte: Request):
    """Welche Fassung laeuft, und gibt es eine neuere?

    Die Antwort wird eine Stunde wiederverwendet, damit nicht jeder
    Seitenaufruf bei GitHub anklopft.

    Wer aber ausdruecklich auf "Nach Updates sehen" drueckt, will nachgesehen
    haben - nicht eine Stunde alte Auskunft. Genau das ist passiert: der Knopf
    meldete "das ist die neueste", waehrend die naechste Fassung laengst
    bereitlag, und das eine Stunde lang. Ein Knopf, der nicht tut, was
    draufsteht, ist schlimmer als keiner.

    Deshalb umgeht "frisch" den Zwischenspeicher - mit einer kleinen Bremse,
    damit daraus kein Hammer auf GitHub wird.
    """
    if not angemeldet(bitte):
        return JSONResponse({"fehler": "Nicht angemeldet"}, status_code=401)
    jetzt = time.time()
    frisch = bitte.query_params.get("frisch") == "1"
    alt_genug = jetzt - _fassung_geholt[0] >= 10
    if _fassung_geholt[1] and not (frisch and alt_genug):
        # Vier Minuten. Eine Stunde war zu lang: die Oberflaeche sieht alle
        # fuenf Minuten nach, bekaeme aber bis zu einer Stunde lang die alte
        # Antwort - und waehrend dieser Stunde erfaehrt niemand von einer neuen
        # Fassung. Bei GitHub sind das hoechstens 15 Anfragen je Stunde, die
        # Grenze ohne Anmeldung liegt bei 60.
        if jetzt - _fassung_geholt[0] < 240:
            return _fassung_geholt[1]

    stand = {"laeuft": FASSUNG, "oberflaeche": DESKTOP_FASSUNG,
             "neueste": "", "neuer": False, "fehler": ""}
    try:
        # Die eigene VERSION aus dem Repo - nicht das Desktop-Release. Sonst
        # bliebe eine Aenderung, die nur den Server betrifft, unsichtbar.
        #
        # Und ueber die API, nicht ueber raw.githubusercontent: raw haengt
        # hinter einem eigenen Zwischenspeicher von einigen Minuten. Direkt
        # nach einem Push meldet es noch die vorige Nummer - und der Knopf
        # saehe wieder "das ist die neueste", obwohl es das nicht ist.
        # phobos-bot fragt aus demselben Grund die API.
        bitte_api = urllib.request.Request(
            "https://api.github.com/repos/LucyWolf/notizmappe-server"
            "/contents/VERSION?ref=master",
            headers={"Accept": "application/vnd.github.raw",
                     "User-Agent": "notizmappe-server"})
        with urllib.request.urlopen(bitte_api, timeout=8) as antwort:
            stand["neueste"] = antwort.read(64).decode("utf-8").strip()
        stand["neuer"] = selbst.neuer_als(stand["neueste"], FASSUNG)
    except Exception as f:                                  # noqa: BLE001
        stand["fehler"] = f"GitHub nicht erreichbar: {f}"
        # Was wir schon wussten, bleibt stehen. Sonst macht ein einziger
        # Aussetzer aus "es gibt eine neue Fassung" ein "alles aktuell" - und
        # das vier Minuten lang, in denen der Hinweis verschwindet.
        vorher = _fassung_geholt[1].get("neueste") if _fassung_geholt[1] else ""
        if vorher:
            stand["neueste"] = vorher
            stand["neuer"] = selbst.neuer_als(vorher, FASSUNG)
    _fassung_geholt[0], _fassung_geholt[1] = jetzt, stand
    return stand


@app.get("/bereiche")
def bereiche(bitte: Request):
    """Wo dieser Benutzer arbeiten kann: eigene Notizen und seine Projekte."""
    wer = angemeldet(bitte)
    if not wer:
        return JSONResponse({"fehler": "Nicht angemeldet"}, status_code=401)
    return {"jetzt": bereich_lesen(wer), "projekte": nutzer.projekte_von(wer),
            "rechte_hier": sorted(rechte_hier(wer)),
            # Wie diese Mappe heisst. Das Fenster drueben schreibt den Namen in
            # seine Leiste, statt dort eine Adresse stehen zu lassen.
            "mappe": nutzer.mappenname()}


@app.post("/bereich")
async def bereich_wechseln(bitte: Request):
    wer = angemeldet(bitte)
    if not wer:
        return JSONResponse({"fehler": "Nicht angemeldet"}, status_code=401)
    if bitte.headers.get("x-notizmappe") != "1":
        return JSONResponse({"fehler": "Falscher Aufruf"}, status_code=400)
    d = await _rumpf_von(bitte)
    try:
        jetzt = bereich_setzen(wer, str(d.get("bereich") or ""))
    except nutzer.BenutzerFehler as f:
        return JSONResponse({"fehler": str(f)}, status_code=400)
    return {"jetzt": jetzt}


@app.get("/autoren")
async def autoren(bitte: Request):
    """Wer hat im Projekt woran zuletzt gearbeitet (Reiter Verlauf).

    Nur im Projekt. In den eigenen Notizen steht im Feld `geraet` die
    Zufallskennung des eigenen Browsers - "Autor" waere dort ein grosses
    Wort fuer "dieser Rechner hier".
    """
    wer = angemeldet(bitte)
    if not wer:
        return JSONResponse({"fehler": "Nicht angemeldet"}, status_code=401)
    bereich = bereich_lesen(wer)
    if not bereich:
        return JSONResponse({"fehler": "Das gibt es nur in einem Projekt."},
                            status_code=400)
    baum = await run_in_threadpool(_ausfuehren, wer, "baum", [])
    namen = {b["name"] for b in nutzer.liste()}
    return await run_in_threadpool(neues.autoren, arbeitsordner(wer), baum, namen)


@app.post("/gelesen")
async def gelesen(bitte: Request):
    """Alles im Projekt als gesehen ablegen (Reiter Verlauf).

    Nur im Projekt: in den eigenen Notizen fuehrt der Server gar keine
    Leseliste, dort gibt es nichts zu markieren. Die Oberflaeche zeigt den
    Knopf deshalb auch nur dort - hier steht die Absicherung dazu, damit
    nicht eine veraltete Oberflaeche etwas anlegt, was es nicht geben soll.
    """
    wer = angemeldet(bitte)
    if not wer:
        return JSONResponse({"fehler": "Nicht angemeldet"}, status_code=401)
    if bitte.headers.get("x-notizmappe") != "1":
        return JSONResponse({"fehler": "Falscher Aufruf"}, status_code=400)
    bereich = bereich_lesen(wer)
    if not bereich:
        return JSONResponse({"fehler": "Das gibt es nur in einem Projekt."},
                            status_code=400)
    d = await _rumpf_von(bitte)
    buch = str(d.get("notizbuch") or "")[:200]
    abschnitt = str(d.get("abschnitt") or "")[:200]
    baum = await run_in_threadpool(_ausfuehren, wer, "baum", [])
    if not isinstance(baum, dict):
        return JSONResponse({"fehler": "Der Baum liess sich nicht lesen."},
                            status_code=500)
    wieviele = neues.alles_gesehen(nutzer.konfigordner(wer), bereich, baum,
                                   buch, abschnitt)
    return {"gelesen": wieviele}


@app.get("/zwei-schritte")
def zwei_schritte_lesen(bitte: Request):
    wer = angemeldet(bitte)
    if not wer:
        return JSONResponse({"fehler": "Nicht angemeldet"}, status_code=401)
    return nutzer.zwei_schritte_stand(wer)


@app.post("/zwei-schritte")
async def zwei_schritte(bitte: Request):
    """Einrichten, einschalten, abschalten - immer nur fuer sich selbst.

    Ausnahme: ein Verwalter darf sie bei jemand anderem abschalten. Ohne das
    waere ein verlorenes Telefon mit aufgebrauchten Notfallcodes das Ende des
    Zugangs - und jemand muss ja helfen koennen.
    """
    wer = angemeldet(bitte)
    if not wer:
        return JSONResponse({"fehler": "Nicht angemeldet"}, status_code=401)
    if bitte.headers.get("x-notizmappe") != "1":
        return JSONResponse({"fehler": "Falscher Aufruf"}, status_code=400)
    d = await _rumpf_von(bitte)
    was = str(d.get("was") or "")
    ziel = str(d.get("benutzer") or "").strip().lower() or wer
    if ziel != wer and "benutzer" not in nutzer.rechte_von(wer):
        return JSONResponse({"fehler": "Das geht nur für den eigenen Zugang."}, status_code=403)
    try:
        if was in ("vorbereiten", "einschalten") and ziel != wer:
            return JSONResponse({"fehler": "Einrichten muss jeder selbst - "
                                           "das Geheimnis gehört in seine App."},
                                status_code=403)
        if was == "vorbereiten":
            vor = nutzer.zwei_schritte_vorbereiten(wer)
            # Schwarz auf weiss, auch in einer dunklen Oberflaeche: manche
            # Kameras lesen umgekehrte QR-Codes nicht. Der weisse Rand gehoert
            # dazu, sonst findet der Scanner die Ecken nicht.
            qr = segno.make(vor["adresse"], error="m")
            return {**vor, "qr": qr.svg_inline(scale=4, border=3,
                                               dark="#000000", light="#ffffff")}
        if was == "einschalten":
            nutzer.zwei_schritte_einschalten(wer, str(d.get("code") or ""))
        elif was == "aus":
            nutzer.zwei_schritte_aus(ziel)
        elif was == "mail":
            # Der zweite Weg, unabhaengig von der App. Einschalten nur fuer
            # sich selbst - die Mails gingen sonst an jemand anderen, und
            # wer sie nicht liest, kommt nicht mehr hinein. Abschalten darf
            # ein Verwalter auch hier, aus demselben Grund wie oben.
            if ziel != wer and d.get("an"):
                return JSONResponse({"fehler": "Einschalten muss jeder selbst."},
                                    status_code=403)
            nutzer.mail_schritt_setzen(ziel, bool(d.get("an")))
        else:
            return JSONResponse({"fehler": "Unbekannt"}, status_code=400)
    except nutzer.BenutzerFehler as f:
        return JSONResponse({"fehler": str(f)}, status_code=400)
    return {"ok": True, **nutzer.zwei_schritte_stand(ziel)}


@app.post("/verwaltung/einladung")
async def verwaltung_einladung(bitte: Request):
    """Einen Einladungslink erzeugen oder zuruecknehmen."""
    _nur_verwalter(bitte)
    if bitte.headers.get("x-notizmappe") != "1":
        return JSONResponse({"fehler": "Falscher Aufruf"}, status_code=400)
    d = await _rumpf_von(bitte)
    try:
        if d.get("was") == "zuruecknehmen":
            nutzer.einladung_zuruecknehmen(str(d.get("marke") or ""))
            return {"ok": True}
        e = nutzer.einladung_anlegen(
            angemeldet(bitte), str(d.get("rolle") or "Benutzer"),
            str(d.get("projekt") or ""), str(d.get("recht") or "schreiben"),
            int(d.get("minuten") or nutzer.EINLADUNG_MINUTEN))
    except (nutzer.BenutzerFehler, ValueError, TypeError) as f:
        return JSONResponse({"fehler": str(f)}, status_code=400)
    # Wenn eine Adresse eingestellt ist, gilt die. Der Host-Kopf der Anfrage
    # ist nur der Rueckfall: ueber ihn liesse sich ein Einladungslink auf einen
    # fremden Rechner zeigen lassen, und wer ihn oeffnet, legt dort Name und
    # Passwort an. Beim Zuruecksetzen wird aus demselben Grund nie geraten.
    grund = (post.stand().get("stelle") or "").rstrip("/") or str(bitte.base_url).rstrip("/")
    return {**e, "link": f"{grund}/einladung/{e['marke']}"}


@app.get("/einladung/{marke}", response_class=HTMLResponse)
def einladungsseite(marke: str, fehler: str = ""):
    e = nutzer.einladung_lesen(marke)
    if not e:
        # Nicht verraten, ob es die Marke mal gab - es gibt nichts zu holen.
        return HTMLResponse(
            "<h2>Diese Einladung gilt nicht mehr</h2>"
            "<p>Einladungen laufen nach wenigen Minuten ab und gelten einmal. "
            "Bitte um eine neue.</p>", status_code=410)
    projekt = f" · Projekt {_text(e['projekt'])} ({_text(e['recht'])})" if e.get("projekt") else ""
    rest = max(0, int(e["bis"] - time.time()))
    return HTMLResponse(_vorlage(
        "einladung.html", wer=_text(e.get("von") or "Jemand"), rolle=_text(e["rolle"]),
        projekt=projekt, marke=_text(marke), bis=int(e["bis"]),
        rest=f"{rest // 60}:{rest % 60:02d}", fehler=_text(fehler)))


@app.post("/einladung/{marke}")
def einladung_einloesen(marke: str, bitte: Request, name: str = Form(""),
                        passwort: str = Form(""), passwort2: str = Form("")):
    if passwort != passwort2:
        return RedirectResponse(f"/einladung/{marke}?fehler=Die+Passw%C3%B6rter+sind+nicht+gleich.",
                                status_code=303)
    try:
        wer = nutzer.einladung_einloesen(marke, name, passwort)
    except nutzer.BenutzerFehler as f:
        return RedirectResponse(
            f"/einladung/{marke}?fehler={urllib.parse.quote_plus(str(f))}", status_code=303)
    antwort = RedirectResponse("/", status_code=303)
    keks_setzen(antwort, wer)
    return antwort


@app.post("/verwaltung/projekt")
async def verwaltung_projekt(bitte: Request):
    """Projekte anlegen, Mitglieder setzen, entfernen."""
    wer = angemeldet(bitte)
    if not wer:
        return JSONResponse({"fehler": "Nicht angemeldet"}, status_code=401)
    if bitte.headers.get("x-notizmappe") != "1":
        return JSONResponse({"fehler": "Falscher Aufruf"}, status_code=400)
    d = await _rumpf_von(bitte)
    was = str(d.get("was") or "")
    projekt = str(d.get("projekt") or "")
    meine = nutzer.rechte_von(wer)

    # Anlegen darf ein Verwalter. Innerhalb eines Projekts darf auch, wer dort
    # "verwalten" ist - sonst muesste fuer jede Kleinigkeit ein Verwalter
    # kommen, und das ist genau die Art Huerde, die niemand will.
    darf_hier = "benutzer" in meine or nutzer.projekt_recht(wer, projekt) == "verwalten"
    try:
        if was == "anlegen":
            if "benutzer" not in meine:
                return JSONResponse({"fehler": "Projekte anlegen darf nur ein Verwalter."},
                                    status_code=403)
            nutzer.projekt_anlegen(str(d.get("name") or ""), wer)
        elif not darf_hier:
            return JSONResponse({"fehler": "Dieses Projekt darfst du nicht verwalten."},
                                status_code=403)
        elif was == "mitglied":
            nutzer.mitglied_setzen(projekt, str(d.get("benutzer") or ""),
                                   str(d.get("recht") or ""))
        elif was == "mitglied-raus":
            nutzer.mitglied_entfernen(projekt, str(d.get("benutzer") or ""))
        elif was == "entfernen":
            nutzer.projekt_entfernen(projekt)
        else:
            return JSONResponse({"fehler": "Unbekannt"}, status_code=400)
    except nutzer.BenutzerFehler as f:
        return JSONResponse({"fehler": str(f)}, status_code=400)
    return {"ok": True}


@app.get("/verwaltung")
def verwaltung(bitte: Request):
    """Alles, was der Abschnitt in den Einstellungen braucht - als JSON."""
    wer = angemeldet(bitte)
    if not wer:
        return JSONResponse({"fehler": "Nicht angemeldet"}, status_code=401)
    meine = sorted(nutzer.rechte_von(wer))
    if "benutzer" not in meine:
        # Kein Verwalter: nur die eigene Lage, damit die Oberflaeche weiss,
        # dass sie den Abschnitt gar nicht erst zeigen muss.
        return {"darf": False, "ich": wer, "meine_rechte": meine}
    return {
        "darf": "benutzer" in meine, "ich": wer, "meine_rechte": meine,
        "benutzer": [{**b, "zwei": nutzer.zwei_schritte_stand(b["name"])["an"]}
                     for b in nutzer.liste()],
        "rollen": [{"name": n, "erklaerung": r["erklaerung"]}
                   for n, r in nutzer.ROLLEN.items()],
        "projekte": [{"name": n, "mitglieder": pr["mitglieder"]}
                     for n, pr in sorted(nutzer.projekte().items())],
        "projektrechte": list(nutzer.PROJEKTRECHTE),
        "darf_projekte": "benutzer" in nutzer.rechte_von(wer),
        "einladungen": nutzer.einladungen() if "benutzer" in meine else [],
        "einladung_minuten": nutzer.EINLADUNG_MINUTEN,
        # Beides: was eingetragen ist (leer heisst "Standard") und was
        # deshalb gerade wirklich dasteht.
        "mappe": nutzer.mappenname_gesetzt(),
        "mappe_jetzt": nutzer.mappenname(),
    }


@app.post("/verwaltung/mappe")
async def verwaltung_mappe(bitte: Request):
    """Der Mappe einen Namen geben - oder ihn wieder wegnehmen."""
    wer = angemeldet(bitte)
    if not wer:
        return JSONResponse({"fehler": "Nicht angemeldet"}, status_code=401)
    if bitte.headers.get("x-notizmappe") != "1":
        return JSONResponse({"fehler": "Falscher Aufruf"}, status_code=400)
    if "benutzer" not in nutzer.rechte_von(wer):
        return JSONResponse({"fehler": "Dafür fehlt dir das Recht."}, status_code=403)
    d = await _rumpf_von(bitte)
    try:
        return {"mappe": nutzer.mappenname_setzen(str(d.get("name") or ""))}
    except nutzer.BenutzerFehler as f:
        return JSONResponse({"fehler": str(f)}, status_code=400)


def _rumpf(wert) -> dict:
    return wert if isinstance(wert, dict) else {}


async def _rumpf_von(bitte: Request) -> dict:
    """Den JSON-Rumpf lesen - und alles abfangen, was keiner ist.

    Ein leerer Rumpf, eine kaputte Klammer, eine Liste statt eines Objekts:
    das kam vorher als Ausnahme hoch und wurde zu einem 500er. Ein 500er sagt
    niemandem etwas und sieht aus wie ein kaputter Server; hier ist es aber
    nur ein Aufruf, der so nicht gemeint war. Also ein leeres Woerterbuch -
    die Pruefungen dahinter sagen dann, was fehlt.
    """
    try:
        roh = await bitte.json() if await bitte.body() else {}
    except (ValueError, UnicodeDecodeError):
        return {}
    return roh if isinstance(roh, dict) else {}


@app.post("/verwaltung/benutzer")
async def verwaltung_benutzer(bitte: Request):
    """Anlegen, Rolle setzen, Passwort setzen, entfernen - je nach "was"."""
    _nur_verwalter(bitte)
    if bitte.headers.get("x-notizmappe") != "1":
        return JSONResponse({"fehler": "Falscher Aufruf"}, status_code=400)
    d = await _rumpf_von(bitte)
    was = str(d.get("was") or "")
    name = str(d.get("name") or "").strip().lower()
    try:
        if was == "anlegen":
            nutzer.anlegen(name, str(d.get("passwort") or ""), rolle=str(d.get("rolle") or ""))
        elif was == "rolle":
            nutzer.rolle_zuweisen(name, str(d.get("rolle") or ""))
        elif was == "passwort":
            nutzer.passwort_setzen(name, str(d.get("passwort") or ""))
        elif was == "entfernen":
            if name == angemeldet(bitte):
                return JSONResponse({"fehler": "Den eigenen Zugang nicht"}, status_code=400)
            nutzer.entfernen(name)
        else:
            return JSONResponse({"fehler": "Unbekannt"}, status_code=400)
    except nutzer.BenutzerFehler as f:
        return JSONResponse({"fehler": str(f)}, status_code=400)
    return {"ok": True}


@app.get("/benutzer", response_class=HTMLResponse)
def benutzerseite(bitte: Request, meldung: str = ""):
    wer = _verwalter(bitte)
    if not wer:
        if angemeldet(bitte):
            return HTMLResponse("<p>Das darf nur ein Verwalter.</p>", status_code=403)
        return RedirectResponse("/anmelden", status_code=303)
    zeilen = []
    for b in nutzer.liste():
        rolle = " · Verwalter" if b["verwalter"] else ""
        zuletzt = f" · zuletzt {_text(b['zuletzt'])}" if b["zuletzt"] else " · noch nie angemeldet"
        knopf = ""
        if b["name"] != wer:
            knopf = (f'<form method="post" action="/benutzer/entfernen" style="display:inline">'
                     f'<input type="hidden" name="name" value="{_text(b["name"])}">'
                     f'<button type="submit">Zugang entfernen</button></form>')
        zeilen.append(f'<p class="zeile2"><span><strong>{_text(b["name"])}</strong>{rolle}'
                      f'{zuletzt}</span><span>{knopf}</span></p>')
    return HTMLResponse(_vorlage("benutzer.html", liste="\n".join(zeilen),
                                 meldung=_text(meldung)))


@app.post("/benutzer/anlegen")
def benutzer_anlegen(bitte: Request, name: str = Form(""), passwort: str = Form(""),
                     verwalter: str = Form("")):
    if not _verwalter(bitte):
        return RedirectResponse("/anmelden", status_code=303)
    try:
        nutzer.anlegen(name, passwort, verwalter=bool(verwalter))
    except nutzer.BenutzerFehler as f:
        return RedirectResponse(f"/benutzer?meldung={f}", status_code=303)
    return RedirectResponse(f"/benutzer?meldung=Angelegt: {name.strip().lower()}", status_code=303)


@app.post("/benutzer/passwort")
def benutzer_passwort(bitte: Request, name: str = Form(""), passwort: str = Form("")):
    if not _verwalter(bitte):
        return RedirectResponse("/anmelden", status_code=303)
    try:
        nutzer.passwort_setzen((name or "").strip().lower(), passwort)
    except nutzer.BenutzerFehler as f:
        return RedirectResponse(f"/benutzer?meldung={f}", status_code=303)
    return RedirectResponse("/benutzer?meldung=Passwort gesetzt", status_code=303)


@app.post("/benutzer/entfernen")
def benutzer_entfernen(bitte: Request, name: str = Form("")):
    wer = _verwalter(bitte)
    if not wer:
        return RedirectResponse("/anmelden", status_code=303)
    ziel = (name or "").strip().lower()
    if ziel == wer:
        return RedirectResponse("/benutzer?meldung=Den eigenen Zugang nicht", status_code=303)
    try:
        nutzer.entfernen(ziel)
    except nutzer.BenutzerFehler as f:
        return RedirectResponse(f"/benutzer?meldung={f}", status_code=303)
    return RedirectResponse(f"/benutzer?meldung=Zugang entfernt: {ziel}. "
                            "Die Notizen liegen weiter im Datenordner.", status_code=303)


MITGELIEFERT = {"mappe.js": "application/javascript",
                # Die Verwaltung des Servers. Liegt seit 1.2.29 beim uebrigen
                # Oberflaechencode im Desktop-Repo statt in shim.js: das
                # Fenster soll sie auch anzeigen koennen, wenn es mit einem
                # Server verbunden ist, und zweimal gebaut liefe sie
                # auseinander.
                "verwaltung.js": "application/javascript",
                "stil.css": "text/css",
                "icon.png": "image/png", "icon-128.png": "image/png"}


@app.get("/{datei}")
def oberflaeche(datei: str):
    """Oberflaeche ohne Anmeldung - und das mit Absicht.

    Die Anmeldeseite braucht stil.css und das Icon, sonst steht man vor einem
    nackten Formular. Geheim ist daran nichts: es sind dieselben Dateien, die
    im oeffentlichen Desktop-Repo liegen. Geheim sind die Notizen, und die
    kommen nur ueber /bruecke."""
    typ = MITGELIEFERT.get(datei)
    if not typ:
        return JSONResponse({"fehler": "Gibt es nicht"}, status_code=404)
    # "no-cache" heisst nicht "nicht speichern", sondern "vorher nachfragen":
    # der Browser behaelt die Datei, holt sie aber nur neu, wenn sie sich
    # geaendert hat (FileResponse schickt dafuer ETag und Datum mit). Ohne das
    # kann nach einem Update des Images noch tagelang die alte Oberflaeche im
    # Fenster stehen - und niemand versteht, warum eine Aenderung nicht ankommt.
    return FileResponse(OBERFLAECHE / datei, media_type=typ,
                        headers={"Cache-Control": "no-cache"})


# --- Die Bruecke -------------------------------------------------------------

MAX_RUMPF = 48 * 1024 * 1024         # Anhang (25 MB) als Base64 plus Luft


@app.post("/bruecke/{methode}")
async def bruecke(methode: str, bitte: Request):
    name = angemeldet(bitte)
    if not name:
        return JSONResponse({"fehler": "Nicht angemeldet", "art": "anmelden"}, status_code=401)
    # Ein eigener Kopf laesst sich von einer fremden Seite nicht mitschicken,
    # ohne dass der Browser vorher um Erlaubnis fragt. Zusammen mit SameSite ist
    # das die Absicherung dagegen, dass eine andere Seite hier etwas aufruft.
    if bitte.headers.get("x-notizmappe") != "1":
        return JSONResponse({"fehler": "Falscher Aufruf"}, status_code=400)
    if methode in SERVER_METHODEN:
        tun, noetig_hier = SERVER_METHODEN[methode]
        fehlt = [r for r in noetig_hier if r not in rechte_hier(name)]
        if fehlt:
            return JSONResponse(
                {"fehler": f"Dafür fehlt deiner Rolle das Recht „{nutzer.RECHTE.get(fehlt[0], fehlt[0])}“."},
                status_code=403)
        if not _mit_speichern(name):
            return JSONResponse({"fehler": "Das geht nur mit eigenen Speichern."}, status_code=400)
        d = await _rumpf_von(bitte)
        args = d.get("args") if isinstance(d.get("args"), list) else []
        try:
            return JSONResponse(await run_in_threadpool(tun, name, _rumpf(args[0] if args else {})))
        except (speicherorte.SpeicherortFehler, speicher.SpeicherFehler) as f:
            return JSONResponse({"fehler": str(f)})
        except OSError as f:
            return JSONResponse({"fehler": f"Ging nicht: {f.strerror or f}"})
    if methode in ERLAUBT and not hasattr(BRUECKE, methode):
        return JSONResponse(
            {"fehler": "Diese Fassung des Programms kennt das noch nicht - "
                       f"im Image steckt Notizmappe {DESKTOP_FASSUNG}."},
            status_code=501)
    noetig = RECHT_JE_METHODE.get(methode, "lesen")
    if methode in ERLAUBT and noetig not in rechte_hier(name):
        return JSONResponse(
            {"fehler": f"Dafür fehlt deiner Rolle das Recht „{nutzer.RECHTE.get(noetig, noetig)}“."},
            status_code=403)
    if methode not in ERLAUBT:
        if methode == "version":
            return JSONResponse({"installiert": DESKTOP_FASSUNG, "verfuegbar": DESKTOP_FASSUNG,
                                 "neuer": False, "aktualisierbar": False,
                                 "fehler": "Am Server wird über docker pull aktualisiert."})
        return JSONResponse({"fehler": "Das geht nur am eigenen Rechner."}, status_code=403)

    # Erst die Groesse, dann lesen: sonst liegt ein Gigabyte im Arbeitsspeicher,
    # bevor ueberhaupt jemand nachgesehen hat, was da kommt.
    laenge = bitte.headers.get("content-length")
    if laenge and laenge.isdigit() and int(laenge) > MAX_RUMPF:
        return JSONResponse({"fehler": "Das ist zu groß"}, status_code=413)
    roh = await bitte.body()
    if len(roh) > MAX_RUMPF:
        return JSONResponse({"fehler": "Das ist zu groß"}, status_code=413)
    try:
        rumpf = json.loads(roh or b"{}")
    except ValueError:
        return JSONResponse({"fehler": "Konnte den Aufruf nicht lesen"}, status_code=400)
    if not isinstance(rumpf, dict):
        return JSONResponse({"fehler": "Konnte den Aufruf nicht lesen"}, status_code=400)
    # Die Bruecke rechnet und schreibt Dateien - das darf die Schleife nicht
    # anhalten, die gerade die anderen Anfragen bedient.
    mehrere = bitte.headers.get("x-notizmappe-quellen") == "1"
    return JSONResponse(await run_in_threadpool(_antwort, name, methode, rumpf, mehrere))


# Welche Aufrufe heissen "der hat die Seite gesehen". Anlegen und Umbenennen
# gehoeren dazu: sonst steht hinter der Seite, die man gerade selbst angelegt
# hat, ein Zeichen - und nach dem Umbenennen hat sie einen neuen Namen und
# faengt damit fuer alle wieder von vorne an, auch fuer den, der umbenannt hat.
GESEHEN_BEI = ("seite_lesen", "seite_speichern", "seite_anlegen", "seite_umbenennen")


def _seitenpfad(methode: str, args: list, aus) -> list:
    """Welche Seite meint dieser Aufruf? [] wenn keine."""
    if methode == "seite_lesen" and len(args) == 3:
        return [str(a) for a in args]
    if methode == "seite_speichern" and len(args) == 1 and isinstance(args[0], dict):
        d = args[0]
        return [str(d.get("notizbuch") or ""), str(d.get("abschnitt") or ""),
                str(d.get("name") or "")]
    # Der Name entsteht erst beim Anlegen - er steht in der Antwort, nicht im
    # Aufruf.
    if methode in ("seite_anlegen", "seite_umbenennen") and len(args) >= 2:
        if isinstance(aus, dict) and aus.get("name"):
            return [str(args[0]), str(args[1]), str(aus["name"])]
    return []


def _seitenstand(name: str, teile: list) -> int:
    """Wann wurde diese Seite zuletzt geschrieben? 0, wenn es sie nicht gibt."""
    if len(teile) != 3 or not all(teile):
        return 0
    # Keine zusammengesetzten Namen: ein ".." im Pfad soll hier nicht
    # irgendwo anders hinzeigen.
    if any(("/" in t) or ("\\" in t) or t in (".", "..") for t in teile):
        return 0
    datei = arbeitsordner(name).joinpath(*teile[:2], teile[2] + ".json")
    try:
        return int(datei.stat().st_mtime)
    except OSError:
        return 0


def _antwort(name: str, methode: str, rumpf: dict, mehrere: bool = False):
    try:
        args = _args_pruefen(rumpf.get("args") or [])
    except ValueError as f:
        return {"fehler": f"Ungültiger Aufruf: {f}"}
    schief = _passt(methode, args)
    if schief:
        return {"fehler": f"Ungültiger Aufruf: {schief}"}
    bereich = bereich_lesen(name)
    # In einer Gruppe gehoert an eine Aenderung, wer sie war. Die Oberflaeche
    # schickt dafuer eine Zufallskennung des Browsers mit ("Geraet") - die
    # sagt am eigenen Rechner etwas ("welcher meiner Rechner war das"), im
    # Projekt niemandem. Also traegt der Server den Namen ein. Dass er es tut
    # und nicht die Oberflaeche, ist der Punkt: so kann sich niemand als
    # jemand anderes eintragen.
    if bereich and methode == "seite_speichern" and args and isinstance(args[0], dict):
        args[0] = {**args[0], "geraet": name[:40]}
    if methode == "baum" and mehrere and _mit_speichern(name):
        return _baum_alle(name)
    try:
        aus = _ausfuehren(name, methode, args)
    except TypeError as f:
        return {"fehler": f"Ungültiger Aufruf: {f}"}
    if not bereich and methode in VERAENDERND:
        speicherorte.anstossen(name, speicherorte.lesen(name)["aktiv"])
    if isinstance(aus, dict) and aus.get("art") == "zu":
        # Die Mappe ist mit der Sperre des Desktop-Programms verschluesselt.
        # "art": "zu" darf hier nicht durchgehen: die Oberflaeche laedt daraufhin
        # neu, damit der Sperrschirm kommt - und bekommt wieder dasselbe. Das
        # waere eine Seite, die sich endlos neu laedt. Also ein klarer Satz
        # statt des Signals.
        return {"fehler": "Diese Notizen sind mit der Sperre des Desktop-Programms "
                          "verschlüsselt. Am Server lässt sie sich nicht öffnen - "
                          "dort abschalten oder einen anderen Ordner verwenden."}
    # Wo die Dateien auf dem Server liegen, geht den Browser nichts an - das
    # ist eine Auskunft ueber den Rechner, nicht ueber die Notizen.
    if isinstance(aus, dict) and isinstance(aus.get("ordner"), str):
        aus = dict(aus)
        wie = nutzer.mappenname()
        aus["ordner"] = (f"Projekt: {bereich}" if bereich
                         else (f"{wie}: {name}" if wie else f"Server: {name}"))
    # In einer Gruppe: was sich seit dem letzten Blick geaendert hat, bekommt
    # im Baum ein Zeichen - und was man aufmacht oder speichert, gilt als
    # gesehen. In den eigenen Notizen gibt es beides nicht.
    if bereich and isinstance(aus, dict):
        konfig = nutzer.konfigordner(name)
        if methode == "baum":
            aus = neues.markieren(konfig, bereich, aus)
            # Nur fuer die markierten Seiten nachsehen, wer es war: das sind
            # ein paar, nicht alle. Bei tausend Seiten waere "jede Datei
            # aufmachen" ein Preis, den der Baum nicht zahlen kann.
            aus = neues.wer_dazu(arbeitsordner(name), aus,
                                 {b["name"] for b in nutzer.liste()})
        elif methode in GESEHEN_BEI:
            teile = _seitenpfad(methode, args, aus)
            neues.merken(konfig, bereich, teile, _seitenstand(name, teile))
    if methode == "einstellungen" and isinstance(aus, dict):
        aus = dict(aus)
        # Die Oberflaeche richtet sich danach: nicht am selben Rechner, also kein
        # Umstellen des Ordners und keine Updates per Knopf. Genau dafuer ist das
        # Feld da - hier ist es ehrlich falsch, es auf true zu setzen.
        aus["hier"] = False
        aus["ordner_waehlbar"] = False
        aus["aus_installation"] = True
        # Zweimal dieselbe Zeile: oben fuer alle Antworten mit "ordner", hier
        # noch einmal, weil dieser Block sie sonst wieder ueberschreibt.
        wie = nutzer.mappenname()
        aus["ordner"] = (f"Projekt: {bereich}" if bereich
                         else (f"{wie}: {name}" if wie else f"Server: {name}"))
    return aus
