"""Benutzer des Servers: Name, Passwort, eigener Notizordner.

Eine JSON-Datei, kein Datenbankserver. Es sind ein paar Leute, nicht ein paar
tausend - und eine Datei kann man lesen, sichern und im Zweifel mit dem Editor
reparieren.

Passwoerter stehen als scrypt-Hash drin, nie im Klartext. Dieselbe Rechnung wie
im Tresor des Desktop-Programms (N=2^16, etwa 130 ms): langsam genug, dass
Durchprobieren nicht lohnt, schnell genug fuer eine Anmeldung.
"""
from __future__ import annotations

import base64
import hashlib
import urllib.parse
import struct
import hmac
import json
import os
import re
import socket
import secrets
import threading
import time
from pathlib import Path

N = 2 ** 16
R = 8
P = 1
MAXMEM = 160 * 1024 * 1024
NAME_MUSTER = re.compile(r"^[a-z0-9][a-z0-9._-]{1,30}$")
ROLLEN_MUSTER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._-]{1,30}$")

# Drei Rollen, fertig. Eine Rechtetabelle mit Haken zum Selberbauen waere das,
# was grosse Firmen brauchen; hier hat jeder seine eigenen Notizen und
# arbeitet manchmal zusammen. Wer einspringen koennen soll, wenn der eine nicht
# da ist, wird einfach auch Verwalter - davon darf es mehrere geben.
#
# Die Rechte darunter bleiben, weil der Server damit wirklich prueft. Sie sind
# nur nichts mehr, was jemand zusammenklicken muss.
RECHTE = {
    "lesen":     "Notizen lesen",
    "schreiben": "Notizen schreiben und anlegen",
    "anhaenge":  "Bilder und Dateien anhängen",
    "loeschen":  "Löschen und Papierkorb leeren",
    "verlauf":   "Frühere Fassungen und Papierkorb",
    "benutzer":  "Benutzer, Einladungen und Projekte verwalten",
}

ROLLEN = {
    "Verwalter": {
        "rechte": list(RECHTE),
        "erklaerung": "Alles: eigene Notizen, Benutzer anlegen, einladen, Projekte. "
                      "Davon darf es mehrere geben - so kann jemand einspringen.",
    },
    "Benutzer": {
        "rechte": ["lesen", "schreiben", "anhaenge", "loeschen", "verlauf"],
        "erklaerung": "Eigene Notizen vollständig; in Projekten so viel, wie dort "
                      "für ihn eingestellt ist.",
    },
    "Gast": {
        "rechte": ["lesen"],
        "erklaerung": "Darf nur mitlesen - nichts schreiben, nichts löschen.",
    },
}
FESTE_ROLLEN = {name: r["rechte"] for name, r in ROLLEN.items()}

# Was ein Mitglied in einem Projekt darf. Gilt zusaetzlich zur Rolle - und zwar
# das Schwaechere von beidem: wer als Gast angemeldet ist, darf auch in einem
# Projekt nichts schreiben, in dem er "verwalten" hat.
PROJEKTRECHTE = {
    "lesen":     ["lesen"],
    "schreiben": ["lesen", "schreiben", "anhaenge"],
    "verwalten": ["lesen", "schreiben", "anhaenge", "loeschen", "verlauf"],
}
PROJEKT_MUSTER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._-]{1,40}$")

_sperre = threading.RLock()


class BenutzerFehler(Exception):
    """Name schon vergeben, Passwort zu kurz, Benutzer gibt es nicht."""


def datenordner() -> Path:
    p = Path(os.environ.get("NOTIZMAPPE_DATEN", "/daten")).expanduser()
    p.mkdir(parents=True, exist_ok=True)
    return p


def datei() -> Path:
    return datenordner() / "benutzer.json"


def notizordner(name: str) -> Path:
    """Jeder Benutzer hat seinen eigenen Ordner - darin dieselbe Ablage wie auf
    dem Desktop (Notizbuch = Ordner, Seite = JSON)."""
    p = datenordner() / "notizen" / name
    p.mkdir(parents=True, exist_ok=True)
    return p


def konfigordner(name: str) -> Path:
    """Die Einstellungen, die auf dem Desktop "dieser Rechner" waeren: hier pro
    Benutzer, sonst teilen sich alle die Schriftfavoriten."""
    p = datenordner() / "konfig" / name
    p.mkdir(parents=True, exist_ok=True)
    return p


def _lesen() -> dict:
    """Die Zugaenge von der Platte.

    Der Unterschied zwischen "es gibt noch keine Datei" und "die Datei ist da,
    aber ich komme nicht heran" ist hier lebenswichtig: im ersten Fall gehoert
    die Ersteinrichtung hin, im zweiten waere sie eine offene Tuer. Wer dann
    vorbeikommt, legt sich einen Verwalter an und hat alles.

    Genau das ist passiert, als ein Befehl im Container als root lief und die
    Datei danach root gehoerte - der Server lief als 1000, konnte sie nicht mehr
    lesen und bot freundlich die Einrichtung an.
    """
    p = datei()
    if p.exists():
        try:
            roh = json.loads(p.read_text(encoding="utf-8"))
        except OSError as f:
            raise BenutzerFehler(
                f"Die Benutzerdatei {p} ist da, lässt sich aber nicht lesen ({f.strerror}). "
                "Wem gehört sie? Der Server läuft als "
                f"{os.getuid()}:{os.getgid()}.")
        except ValueError:
            raise BenutzerFehler(
                f"Die Benutzerdatei {p} ist beschädigt. Aus Sicherheitsgründen wird "
                "hier nichts angeboten - die Datei prüfen oder aus einer Sicherung holen.")
    else:
        roh = {}
    if not isinstance(roh, dict) or not isinstance(roh.get("benutzer"), dict):
        roh = {"benutzer": {}}
    rollen = roh.get("rollen")
    if not isinstance(rollen, dict):
        rollen = {}
    # Es gibt genau die drei Rollen - selbstgebaute aus frueheren Fassungen
    # verschwinden hier, und wer eine davon hatte, bekommt unten eine der drei.
    rollen = {name: {"rechte": list(rechte), "fest": True}
              for name, rechte in FESTE_ROLLEN.items()}
    roh["rollen"] = rollen
    if not isinstance(roh.get("projekte"), dict):
        roh["projekte"] = {}
    for name, pr in list(roh["projekte"].items()):
        if not isinstance(pr, dict) or not isinstance(pr.get("mitglieder"), dict):
            roh["projekte"].pop(name, None)
    # Aeltere Dateien kennen nur "verwalter": ja/nein - und Fassungen dazwischen
    # kennen Moderator oder selbstgebaute Rollen. Niemand darf dabei seinen
    # Zugang verlieren: wer verwalten durfte, bleibt Verwalter, alle anderen
    # werden Benutzer.
    for name, b in roh["benutzer"].items():
        if b.get("rolle") not in rollen:
            b["rolle"] = "Verwalter" if b.get("verwalter") else "Benutzer"
    return roh


def _schreiben(daten: dict) -> None:
    ziel = datei()
    tmp = ziel.with_name(f".{ziel.name}.neu")
    with _sperre:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(daten, f, ensure_ascii=False, indent=1)
        os.replace(tmp, ziel)


def _hash(passwort: str, salz: bytes) -> str:
    roh = hashlib.scrypt(passwort.encode("utf-8"), salt=salz, n=N, r=R, p=P,
                         dklen=32, maxmem=MAXMEM)
    return base64.b64encode(roh).decode("ascii")


def rollen() -> dict:
    """Alle Rollen mit ihren Rechten."""
    return _lesen()["rollen"]


# --- Zwei Schritte beim Anmelden ---------------------------------------------
#
# TOTP nach RFC 6238, selbst geschrieben: das sind dreissig Zeilen hmac und
# struct, und dafuer braucht es keine weitere Abhaengigkeit. Was die Apps
# erwarten, ist seit Jahren dasselbe - sechs Ziffern, alle 30 Sekunden neu,
# abgeleitet aus einem gemeinsamen Geheimnis.
TOTP_STELLEN = 6
TOTP_TAKT = 30
TOTP_FENSTER = 1                    # eine Stufe vor und zurueck: Uhren gehen auseinander
NOTFALLCODES = 10


def _totp(geheim_b32: str, zaehler: int) -> str:
    roh = base64.b32decode(geheim_b32 + "=" * (-len(geheim_b32) % 8), casefold=True)
    h = hmac.new(roh, struct.pack(">Q", zaehler), hashlib.sha1).digest()
    versatz = h[-1] & 0x0F
    zahl = struct.unpack(">I", h[versatz:versatz + 4])[0] & 0x7FFFFFFF
    return str(zahl % (10 ** TOTP_STELLEN)).zfill(TOTP_STELLEN)


def totp_geheimnis() -> str:
    """20 zufaellige Bytes als Base32 - das Format, das die Apps lesen."""
    return base64.b32encode(os.urandom(20)).decode("ascii").rstrip("=")


def totp_zaehler(geheim_b32: str, code: str, nach: int = -1) -> int | None:
    """Welcher Zeitschritt zu diesem Code passt - oder None.

    `nach` ist der zuletzt verbrauchte Schritt: alles bis dahin gilt nicht mehr.
    Ohne das laesst sich derselbe Code im Fenster von anderthalb Minuten
    mehrfach einloesen - wer ihn einmal mitliest, kommt damit hinterher. Die
    Spezifikation sagt dasselbe: ein eingeloester Code darf kein zweites Mal
    angenommen werden.
    """
    code = re.sub(r"\s", "", code or "")
    if not code.isdigit() or len(code) != TOTP_STELLEN:
        return None
    jetzt = int(time.time() // TOTP_TAKT)
    for stufe in range(-TOTP_FENSTER, TOTP_FENSTER + 1):
        zaehler = jetzt + stufe
        if zaehler <= nach:
            continue
        if secrets.compare_digest(code, _totp(geheim_b32, zaehler)):
            return zaehler
    return None


def totp_stimmt(geheim_b32: str, code: str) -> bool:
    return totp_zaehler(geheim_b32, code) is not None


def totp_adresse(name: str, geheim_b32: str) -> str:
    """Die otpauth-Adresse, aus der der QR-Code wird."""
    wer = urllib.parse.quote(f"Notizmappe:{name}")
    return (f"otpauth://totp/{wer}?secret={geheim_b32}&issuer=Notizmappe"
            f"&algorithm=SHA1&digits={TOTP_STELLEN}&period={TOTP_TAKT}")


def _codehash(code: str) -> str:
    """Notfallcodes sind lang und zufaellig - da genuegt ein schneller Hash.

    Passwoerter werden mit scrypt gerechnet, weil Menschen sie sich ausdenken.
    Diese hier kommen aus dem Zufallsgenerator; sie zu raten ist aussichtslos,
    und zehn scrypt-Durchlaeufe je Anmeldeversuch waeren eine Bremse ohne Nutzen.
    """
    return hashlib.sha256(re.sub(r"[\s-]", "", (code or "")).upper().encode()).hexdigest()


def notfallcodes_erzeugen() -> list[str]:
    # Kein O/0 und kein I/1: diese Codes werden abgeschrieben.
    zeichen = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    aus = []
    for _ in range(NOTFALLCODES):
        roh = "".join(secrets.choice(zeichen) for _ in range(10))
        aus.append(f"{roh[:5]}-{roh[5:]}")
    return aus


# --- Zweiter Schritt per Mail ------------------------------------------------
#
# Zweiter Weg neben der App, unabhaengig davon an- und abschaltbar. Er liegt
# bewusst unter einem eigenen Schluessel ("zweimail"): "zwei" wird beim
# Abschalten der App komplett weggeworfen, und das darf den Mailweg nicht
# mitnehmen. Fehlt der Schluessel - jede bestehende Installation -, ist er aus.
#
# Der Code ist schwaecher als die App und das steht auch so in der
# Oberflaeche: wer das Postfach hat, hat den Zugang. Er hat ihn allerdings
# ohnehin, denn das Zuruecksetzen des Passworts geht an dieselbe Adresse.
MAILCODE_MINUTEN = 10
MAILCODE_VERSUCHE = 5


def _mailcode_neu() -> str:
    return f"{secrets.randbelow(1000000):06d}"


def zwei_schritte_stand(name: str) -> dict:
    b = _lesen()["benutzer"].get((name or "").strip().lower()) or {}
    zwei = b.get("zwei") or {}
    mail = b.get("zweimail") or {}
    return {"an": bool(zwei.get("an")),
            "codes_uebrig": len(zwei.get("codes") or []) if zwei.get("an") else 0,
            # Nur mit Adresse. Ohne eine kann der Code nirgends ankommen - und
            # ein zweiter Schritt, den niemand erfuellen kann, ist kein Schutz,
            # sondern eine verschlossene Tuer ohne Schluessel.
            "mail": bool(mail.get("an") and b.get("email")),
            # Ohne Adresse im Profil kaeme der Code nirgends an - dann darf
            # die Oberflaeche den Schalter gar nicht erst anbieten.
            "mail_moeglich": bool(b.get("email"))}


def zweiter_schritt_noetig(name: str) -> bool:
    """Kommt nach dem Passwort noch etwas? Einer von beiden genuegt."""
    stand = zwei_schritte_stand(name)
    return bool(stand["an"] or stand["mail"])


def mail_schritt_setzen(name: str, an: bool) -> None:
    name = (name or "").strip().lower()
    with _sperre:
        daten = _lesen()
        b = daten["benutzer"].get(name)
        if not b:
            raise BenutzerFehler("Den Benutzer gibt es nicht")
        if an and not b.get("email"):
            raise BenutzerFehler("Erst eine Mailadresse im Profil eintragen - "
                                 "dorthin geht der Code.")
        if an:
            b["zweimail"] = {"an": True}
        else:
            b.pop("zweimail", None)
        _schreiben(daten)


def mailcode_erzeugen(name: str) -> str:
    """Einen frischen Code hinterlegen und zurueckgeben - zum Verschicken.

    Der neue ersetzt den alten: zwei gueltige Codes gleichzeitig waeren zwei
    Chancen zu raten, und wer zweimal drueckt, nimmt ohnehin den letzten.
    """
    name = (name or "").strip().lower()
    code = _mailcode_neu()
    with _sperre:
        daten = _lesen()
        b = daten["benutzer"].get(name) or {}
        mail = b.get("zweimail") or {}
        if not mail.get("an"):
            raise BenutzerFehler("Für diesen Zugang ist der Code per Mail nicht an")
        mail["code"] = _codehash(code)
        mail["bis"] = time.time() + MAILCODE_MINUTEN * 60
        mail["versuche"] = 0
        b["zweimail"] = mail
        _schreiben(daten)
    return code


def mailcode_pruefen(name: str, code: str) -> bool:
    """Gilt genau einmal, zehn Minuten, und nach fuenf Fehlgriffen gar nicht mehr.

    Die Versuche zaehlen am Code, nicht an der Anmeldung: die Bremse drueben
    zaehlt je Adresse, und wer von vielen Adressen aus raet, kaeme sonst an
    ihr vorbei.
    """
    name = (name or "").strip().lower()
    with _sperre:
        daten = _lesen()
        b = daten["benutzer"].get(name) or {}
        mail = b.get("zweimail") or {}
        if not mail.get("an") or not mail.get("code"):
            return False
        if time.time() > float(mail.get("bis") or 0):
            mail.pop("code", None)
            _schreiben(daten)
            return False
        if int(mail.get("versuche") or 0) >= MAILCODE_VERSUCHE:
            mail.pop("code", None)
            _schreiben(daten)
            return False
        if not secrets.compare_digest(_codehash(str(code or "").strip()), mail["code"]):
            mail["versuche"] = int(mail.get("versuche") or 0) + 1
            _schreiben(daten)
            return False
        mail.pop("code", None)                  # verbraucht
        mail.pop("bis", None)
        mail["versuche"] = 0
        _schreiben(daten)
        return True


def zwei_schritte_vorbereiten(name: str) -> dict:
    """Geheimnis und Notfallcodes erzeugen - aber noch nicht einschalten.

    Eingeschaltet wird erst, wenn ein Code aus der App stimmt. Sonst sperrt
    sich jemand aus, dessen App das Geheimnis gar nicht bekommen hat.
    """
    name = (name or "").strip().lower()
    geheim = totp_geheimnis()
    codes = notfallcodes_erzeugen()
    with _sperre:
        daten = _lesen()
        if name not in daten["benutzer"]:
            raise BenutzerFehler("Den Benutzer gibt es nicht")
        daten["benutzer"][name]["zwei"] = {
            "an": False, "geheim": geheim,
            "codes": [_codehash(c) for c in codes],
            "begonnen": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        _schreiben(daten)
    return {"geheim": geheim, "adresse": totp_adresse(name, geheim), "codes": codes}


def zwei_schritte_einschalten(name: str, code: str) -> None:
    name = (name or "").strip().lower()
    with _sperre:
        daten = _lesen()
        zwei = (daten["benutzer"].get(name) or {}).get("zwei") or {}
        if not zwei.get("geheim"):
            raise BenutzerFehler("Erst einrichten, dann einschalten")
        zaehler = totp_zaehler(zwei["geheim"], code, int(zwei.get("zuletzt") or -1))
        if zaehler is None:
            raise BenutzerFehler("Der Code stimmt nicht - geht die Uhr im Gerät richtig?")
        zwei["an"] = True
        # Auch der Code, mit dem eingeschaltet wurde, ist verbraucht.
        zwei["zuletzt"] = zaehler
        _schreiben(daten)


def zwei_schritte_aus(name: str) -> None:
    name = (name or "").strip().lower()
    with _sperre:
        daten = _lesen()
        if name in daten["benutzer"]:
            daten["benutzer"][name].pop("zwei", None)
            _schreiben(daten)


def zweiter_schritt_verbraucht(name: str, code: str) -> bool:
    """Stimmt der Code zwar, ist aber schon eingeloest?

    Nur fuer die Meldung. "Der Code stimmt nicht" waere hier gelogen und
    schickt jemanden auf die Suche nach der Uhrzeit seines Telefons, waehrend
    er in Wahrheit nur den naechsten Code abwarten muss.
    """
    zwei = (_lesen()["benutzer"].get((name or "").strip().lower()) or {}).get("zwei") or {}
    if not zwei.get("an") or not zwei.get("geheim"):
        return False
    bis = int(zwei.get("zuletzt") or -1)
    return bis >= 0 and totp_zaehler(zwei["geheim"], code) is not None \
        and totp_zaehler(zwei["geheim"], code, bis) is None


def zweiter_schritt_pruefen(name: str, code: str) -> bool:
    """Code aus der App, einer der Notfallcodes - oder der Code aus der Mail.

    Sind beide Wege an, zaehlt jeder fuer sich: wer die App dabei hat, tippt
    ihren Code, wer sie verloren hat, laesst sich einen schicken. Nur wenn
    **keiner** von beiden an ist, ist der zweite Schritt gar nicht gefordert.
    """
    name = (name or "").strip().lower()
    if not zweiter_schritt_noetig(name):
        return True                             # gar nicht eingeschaltet
    with _sperre:                               # RLock: mailcode_pruefen nimmt sie erneut
        daten = _lesen()
        zwei = (daten["benutzer"].get(name) or {}).get("zwei") or {}
        if not zwei.get("an"):
            return mailcode_pruefen(name, code)
        zaehler = totp_zaehler(zwei.get("geheim", ""), code,
                               int(zwei.get("zuletzt") or -1))
        if zaehler is not None:
            # Verbraucht. Sonst gilt derselbe Code noch anderthalb Minuten
            # weiter, und das ist genau die Zeit, die jemand braucht, der ihn
            # mitgelesen hat.
            zwei["zuletzt"] = zaehler
            _schreiben(daten)
            return True
        gesucht = _codehash(code)
        if gesucht in (zwei.get("codes") or []):
            zwei["codes"].remove(gesucht)       # jeder Code gilt einmal
            _schreiben(daten)
            return True
        # Beide Wege an: was nicht aus der App kam, kann der Code aus der Mail
        # sein. Ist der Mailweg aus oder liegt kein Code bereit, faellt das
        # sofort durch, ohne einen Versuch zu zaehlen.
        return mailcode_pruefen(name, code)


# --- Einladungen -------------------------------------------------------------
#
# Ein Link, der nur kurz gilt und genau einmal: damit jemand sich seinen Zugang
# selbst anlegen kann, ohne dass ein Passwort durch die Gegend geschickt wird.
# Der Link ist das Geheimnis - deshalb ist er lang, zufaellig und jedes Mal ein
# anderer, und er verschwindet, sobald er benutzt wurde oder die Zeit um ist.
EINLADUNG_MINUTEN = 5


def _einladungen(daten: dict) -> dict:
    if not isinstance(daten.get("einladungen"), dict):
        daten["einladungen"] = {}
    jetzt = time.time()
    for schluessel, e in list(daten["einladungen"].items()):
        if not isinstance(e, dict) or e.get("bis", 0) < jetzt:
            daten["einladungen"].pop(schluessel, None)
    return daten["einladungen"]


def einladung_anlegen(von: str, rolle: str = "Benutzer", projekt: str = "",
                      recht: str = "schreiben", minuten: int = EINLADUNG_MINUTEN) -> dict:
    minuten = max(1, min(int(minuten or EINLADUNG_MINUTEN), 60))
    with _sperre:
        daten = _lesen()
        if rolle not in daten["rollen"]:
            raise BenutzerFehler(f"Die Rolle „{rolle}“ gibt es nicht")
        if projekt and projekt not in daten["projekte"]:
            raise BenutzerFehler(f"Das Projekt „{projekt}“ gibt es nicht")
        if projekt and recht not in PROJEKTRECHTE:
            raise BenutzerFehler("Unbekanntes Projektrecht")
        marke = secrets.token_urlsafe(24)
        bis = time.time() + minuten * 60
        _einladungen(daten)[marke] = {
            "rolle": rolle, "projekt": projekt, "recht": recht,
            "von": (von or "").strip().lower(), "bis": bis,
            "angelegt": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        _schreiben(daten)
    return {"marke": marke, "bis": bis, "minuten": minuten,
            "rolle": rolle, "projekt": projekt}


def einladung_lesen(marke: str) -> dict | None:
    """Gilt diese Einladung noch?"""
    with _sperre:
        daten = _lesen()
        e = _einladungen(daten).get(str(marke or ""))
        return dict(e) if e else None


def einladungen() -> list[dict]:
    with _sperre:
        daten = _lesen()
        aus = [{"marke": m, **e} for m, e in _einladungen(daten).items()]
        _schreiben(daten)                       # abgelaufene gleich wegraeumen
    return sorted(aus, key=lambda e: e["bis"])


def einladung_zuruecknehmen(marke: str) -> None:
    with _sperre:
        daten = _lesen()
        if _einladungen(daten).pop(str(marke or ""), None) is None:
            raise BenutzerFehler("Diese Einladung gibt es nicht mehr")
        _schreiben(daten)


def einladung_einloesen(marke: str, name: str, passwort: str) -> str:
    """Zugang anlegen und die Einladung verbrauchen - beides oder keines."""
    with _sperre:
        daten = _lesen()
        e = _einladungen(daten).get(str(marke or ""))
        if not e:
            raise BenutzerFehler("Diese Einladung gilt nicht mehr")
    # anlegen() nimmt die Sperre selbst; erst danach die Einladung streichen,
    # sonst waere sie bei einem zu kurzen Passwort schon verbraucht.
    anlegen(name, passwort, rolle=e["rolle"])
    with _sperre:
        daten = _lesen()
        _einladungen(daten).pop(str(marke), None)
        if e.get("projekt") and e["projekt"] in daten["projekte"]:
            daten["projekte"][e["projekt"]]["mitglieder"][name.strip().lower()] = e["recht"]
        _schreiben(daten)
    return name.strip().lower()


# --- Projekte: geteilte Bereiche ---------------------------------------------
#
# Ein Projekt ist ein eigener Notizordner, an dem mehrere arbeiten. Die privaten
# Notizen bleiben davon unberuehrt - niemand sieht sie, auch kein Verwalter.

# --- Wie diese Mappe heisst --------------------------------------------------
#
# Wer zwei Installationen hat - eine zu Hause, eine auf dem Server der Firma -,
# sieht im Fenster sonst nur "Server: http://192.168.178.27:8112". Das sagt
# nichts. Mit einem Namen steht dort der Name der Mappe.
#
# Der Name gehoert zur Mappe, nicht zu einem Benutzer: er steht in derselben
# Datei wie Zugaenge und Projekte und wird mitgesichert. Setzen darf ihn, wer
# Benutzer verwalten darf.
MAPPENNAME_MUSTER = re.compile(r"^[^\x00-\x1f]{0,40}$")
MAPPENNAME_STANDARD = "Servermappe"
# Docker nennt den Rechner im Behaelter nach der Kennung des Behaelters -
# "3f2a9c1b2d4e" ist als Name schlechter als gar keiner.
_KENNUNG = re.compile(r"^[0-9a-f]{12}$")


def mappenname_gesetzt() -> str:
    """Nur das, was jemand von Hand eingetragen hat. Leer heisst: der Standard."""
    return str(_lesen().get("mappe") or "").strip()


def mappenname() -> str:
    """Wie diese Mappe heisst - mit Rueckfall, damit nie nichts dasteht.

    Der Reihe nach: was in der Verwaltung eingetragen wurde, sonst
    NOTIZMAPPE_NAME aus der Umgebung (damit es auch in der
    docker-compose.yml stehen kann, ohne sich dafuer anzumelden), sonst der
    Name des Rechners, falls er einer ist - und zuletzt schlicht
    "Notizmappe".
    """
    gesetzt = mappenname_gesetzt()
    if gesetzt:
        return gesetzt
    aus_umgebung = " ".join((os.environ.get("NOTIZMAPPE_NAME") or "").split())[:40]
    if aus_umgebung:
        return aus_umgebung
    try:
        rechner = socket.gethostname().split(".")[0].strip()
    except OSError:
        rechner = ""
    if rechner and not _KENNUNG.match(rechner) and rechner.lower() not in (
            "localhost", "docker", "container"):
        return rechner[:40]
    return MAPPENNAME_STANDARD


def mappenname_setzen(name: str) -> str:
    name = " ".join(str(name or "").split())[:40]
    if not MAPPENNAME_MUSTER.match(name):
        raise BenutzerFehler("Der Name hat Zeichen, die hier nicht hingehoeren")
    with _sperre:
        daten = _lesen()
        daten["mappe"] = name
        _schreiben(daten)
    return name


def projektordner(name: str) -> Path:
    p = datenordner() / "projekte" / _dateiname(name)
    p.mkdir(parents=True, exist_ok=True)
    return p


def _dateiname(name: str) -> str:
    """Aus einem Projektnamen einen Ordnernamen machen - ohne Ueberraschungen."""
    sauber = re.sub(r"[^A-Za-z0-9 ._-]", "-", (name or "").strip())
    sauber = sauber.strip(" .") or "Projekt"
    return sauber[:60]


def projekte() -> dict:
    return _lesen()["projekte"]


def projekte_von(benutzer: str) -> list[dict]:
    """Die Projekte, in denen jemand Mitglied ist - mit seinem Recht darin."""
    benutzer = (benutzer or "").strip().lower()
    aus = []
    for name, pr in sorted(_lesen()["projekte"].items()):
        recht = pr["mitglieder"].get(benutzer)
        if recht in PROJEKTRECHTE:
            aus.append({"name": name, "recht": recht})
    return aus


def projekt_recht(benutzer: str, projekt: str) -> str:
    for p in projekte_von(benutzer):
        if p["name"] == projekt:
            return p["recht"]
    return ""


def projekt_anlegen(name: str, von: str, recht: str = "verwalten") -> str:
    name = (name or "").strip()
    if not PROJEKT_MUSTER.match(name):
        raise BenutzerFehler("Der Projektname darf 2 bis 41 Zeichen haben, "
                             "Buchstaben, Zahlen, Leerzeichen, Punkt, Minus, Unterstrich")
    with _sperre:
        daten = _lesen()
        if name in daten["projekte"]:
            raise BenutzerFehler("Ein Projekt mit dem Namen gibt es schon")
        daten["projekte"][name] = {
            "angelegt": time.strftime("%Y-%m-%d %H:%M:%S"),
            "ordner": _dateiname(name),
            "mitglieder": {(von or "").strip().lower(): recht},
        }
        _schreiben(daten)
    projektordner(name)
    return name


def projekt_entfernen(name: str) -> None:
    """Nimmt das Projekt aus der Liste. Die Notizen bleiben liegen - Loeschen
    von Inhalten gehoert nicht in einen Knopf, der "Projekt entfernen" heisst."""
    with _sperre:
        daten = _lesen()
        if name not in daten["projekte"]:
            raise BenutzerFehler("Das Projekt gibt es nicht")
        daten["projekte"].pop(name)
        _schreiben(daten)


def mitglied_setzen(projekt: str, benutzer: str, recht: str) -> None:
    benutzer = (benutzer or "").strip().lower()
    with _sperre:
        daten = _lesen()
        if projekt not in daten["projekte"]:
            raise BenutzerFehler("Das Projekt gibt es nicht")
        if benutzer not in daten["benutzer"]:
            raise BenutzerFehler("Den Benutzer gibt es nicht")
        if recht not in PROJEKTRECHTE:
            raise BenutzerFehler("Unbekanntes Recht")
        daten["projekte"][projekt]["mitglieder"][benutzer] = recht
        _schreiben(daten)


def mitglied_entfernen(projekt: str, benutzer: str) -> None:
    benutzer = (benutzer or "").strip().lower()
    with _sperre:
        daten = _lesen()
        pr = daten["projekte"].get(projekt)
        if not pr:
            raise BenutzerFehler("Das Projekt gibt es nicht")
        uebrig = [b for b, r in pr["mitglieder"].items() if r == "verwalten" and b != benutzer]
        if pr["mitglieder"].get(benutzer) == "verwalten" and not uebrig:
            raise BenutzerFehler("Das ist der letzte, der dieses Projekt verwalten darf")
        pr["mitglieder"].pop(benutzer, None)
        _schreiben(daten)


def rechte_von(name: str) -> set:
    """Was dieser Benutzer darf."""
    daten = _lesen()
    b = daten["benutzer"].get((name or "").strip().lower())
    if not b:
        return set()
    rolle = daten["rollen"].get(b.get("rolle") or "")
    return set(rolle["rechte"]) if rolle else set()


def _verwalter_uebrig(daten: dict, ausser: str = "") -> int:
    """Wie viele koennen noch Benutzer verwalten?"""
    zahl = 0
    for n, b in daten["benutzer"].items():
        if n == ausser:
            continue
        rolle = daten["rollen"].get(b.get("rolle") or "")
        if rolle and "benutzer" in rolle["rechte"]:
            zahl += 1
    return zahl


def rolle_zuweisen(name: str, rolle: str) -> None:
    name = (name or "").strip().lower()
    with _sperre:
        daten = _lesen()
        if name not in daten["benutzer"]:
            raise BenutzerFehler("Den Benutzer gibt es nicht")
        if rolle not in daten["rollen"]:
            raise BenutzerFehler(f"Die Rolle „{rolle}“ gibt es nicht - "
                                 f"möglich sind: {', '.join(ROLLEN)}")
        # Niemand darf den letzten Verwalter entmachten - sonst kommt an die
        # Benutzerverwaltung nie wieder jemand heran.
        verliert = "benutzer" not in daten["rollen"][rolle]["rechte"]
        if verliert and _verwalter_uebrig(daten, ausser=name) == 0:
            raise BenutzerFehler("Das ist der letzte Zugang, der Benutzer verwalten darf")
        daten["benutzer"][name]["rolle"] = rolle
        daten["benutzer"][name]["verwalter"] = "benutzer" in daten["rollen"][rolle]["rechte"]
        _schreiben(daten)


def leer() -> bool:
    """Noch kein Benutzer da? Dann fuehrt der Server zur Ersteinrichtung."""
    return not _lesen()["benutzer"]


def _marke() -> Path:
    """Die Marke "hier war schon eingerichtet".

    Sie liegt im Einrichtungsordner, nicht bei den Notizen - und genau darum
    geht es: wird die Ablage umgestellt und zeigt auf einen leeren Ordner, ist
    benutzer.json weg, aber diese Marke bleibt. Ohne sie boete der Server
    freundlich die Ersteinrichtung an, und wer in dem Moment vorbeikommt, legt
    sich einen Verwalter an und hat alles.

    Dasselbe gilt fuer einen Mount, der nicht gegriffen hat, oder einen
    vertippten Pfad. Ein leerer Datenordner ist auf einem Server, der schon
    lief, nie eine gute Nachricht.
    """
    return Path(os.environ.get("NOTIZMAPPE_EINRICHTUNG", "/einrichtung")) / "eingerichtet"


def einrichtung_merken() -> None:
    try:
        p = _marke()
        p.parent.mkdir(parents=True, exist_ok=True)
        if not p.exists():
            p.write_text("ja\n", encoding="utf-8")
    except OSError as f:
        # Ohne Marke sieht ein leerer Datenordner spaeter wieder wie ein
        # frischer Server aus - und dann steht dort die Ersteinrichtung. Das
        # ist nichts, was sich hier reparieren laesst, aber es gehoert ins
        # Protokoll, statt lautlos zu verschwinden.
        print(f"[notizmappe] Die Einrichtungsmarke ließ sich nicht schreiben ({f}). "
              "Ist /einrichtung eingehängt und beschreibbar?", flush=True)


def war_schon_eingerichtet() -> bool:
    try:
        return _marke().is_file()
    except OSError:
        return False


def liste() -> list[dict]:
    aus = []
    for name, b in sorted(_lesen()["benutzer"].items()):
        aus.append({"name": name, "verwalter": bool(b.get("verwalter")),
                    "rolle": b.get("rolle") or "Benutzer",
                    "angelegt": b.get("angelegt", ""), "zuletzt": b.get("zuletzt", "")})
    return aus


def anlegen(name: str, passwort: str, verwalter: bool = False, rolle: str = "") -> None:
    name = (name or "").strip().lower()
    if not NAME_MUSTER.match(name):
        raise BenutzerFehler("Der Name darf nur Kleinbuchstaben, Zahlen, Punkt, "
                             "Minus und Unterstrich haben (2 bis 31 Zeichen)")
    if len(passwort or "") < 8:
        raise BenutzerFehler("Das Passwort braucht mindestens 8 Zeichen")
    with _sperre:
        daten = _lesen()
        if name in daten["benutzer"]:
            raise BenutzerFehler("Den Namen gibt es schon")
        gewuenscht = (rolle or "").strip() or ("Verwalter" if verwalter else "Benutzer")
        if gewuenscht not in daten["rollen"]:
            raise BenutzerFehler(f"Die Rolle „{gewuenscht}“ gibt es nicht")
        salz = os.urandom(16)
        daten["benutzer"][name] = {
            "salz": base64.b64encode(salz).decode("ascii"),
            "hash": _hash(passwort, salz),
            "rolle": gewuenscht,
            "verwalter": "benutzer" in daten["rollen"][gewuenscht]["rechte"],
            "angelegt": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        _schreiben(daten)
    notizordner(name)
    konfigordner(name)


def pruefen(name: str, passwort: str) -> dict | None:
    """Gibt den Benutzer zurueck, wenn das Passwort stimmt - sonst None.

    Auch bei einem unbekannten Namen wird gerechnet. Sonst waere an der
    Antwortzeit zu sehen, welche Namen es gibt."""
    name = (name or "").strip().lower()
    b = _lesen()["benutzer"].get(name)
    salz = base64.b64decode(b["salz"]) if b else os.urandom(16)
    versuch = _hash(passwort or "", salz)
    if not b or not secrets.compare_digest(versuch, b["hash"]):
        return None
    return {"name": name, "verwalter": bool(b.get("verwalter"))}


def gesehen(name: str) -> None:
    with _sperre:
        daten = _lesen()
        if name in daten["benutzer"]:
            daten["benutzer"][name]["zuletzt"] = time.strftime("%Y-%m-%d %H:%M:%S")
            _schreiben(daten)


def passwort_setzen(name: str, passwort: str) -> None:
    if len(passwort or "") < 8:
        raise BenutzerFehler("Das Passwort braucht mindestens 8 Zeichen")
    with _sperre:
        daten = _lesen()
        if name not in daten["benutzer"]:
            raise BenutzerFehler("Den Benutzer gibt es nicht")
        salz = os.urandom(16)
        daten["benutzer"][name]["salz"] = base64.b64encode(salz).decode("ascii")
        daten["benutzer"][name]["hash"] = _hash(passwort, salz)
        _schreiben(daten)


def entfernen(name: str) -> None:
    """Nimmt den Zugang weg. Die Notizen bleiben liegen - Loeschen von Daten
    gehoert nicht in einen Knopf, der "Benutzer entfernen" heisst."""
    with _sperre:
        daten = _lesen()
        if name not in daten["benutzer"]:
            raise BenutzerFehler("Den Benutzer gibt es nicht")
        if _verwalter_uebrig(daten, ausser=name) == 0:
            raise BenutzerFehler("Das ist der letzte Zugang, der Benutzer verwalten darf")
        del daten["benutzer"][name]
        # Auch aus den Projekten nehmen - sonst steht dort ein Mitglied, das es
        # nicht mehr gibt, und niemand weiss, wer das war.
        for pr in daten["projekte"].values():
            pr["mitglieder"].pop(name, None)
        _schreiben(daten)


def sitzungsmarke(name: str) -> str:
    """Kurzes Kennzeichen des aktuellen Passworts eines Benutzers.

    Steht mit im Sitzungs-Keks. Aendert sich das Passwort, aendert sich die
    Marke - und alle offenen Sitzungen gelten nicht mehr. Ohne das bliebe
    jemand, der hineingekommen ist, auch nach dem Passwortwechsel drin; und
    genau dann wechselt man es ja.

    Der Hash selbst steht nicht im Keks, nur ein davon abgeleitetes Kuerzel.
    """
    b = _lesen()["benutzer"].get((name or "").strip().lower())
    if not b:
        return ""
    roh = hashlib.sha256((b.get("hash", "") + b.get("salz", "")).encode("utf-8")).hexdigest()
    return roh[:10]


def geheimnis() -> bytes:
    """Der Schluessel, mit dem Sitzungs-Kekse unterschrieben werden. Liegt im
    Datenordner, damit eine Anmeldung einen Neustart ueberlebt."""
    p = datenordner() / ".sitzungsschluessel"
    with _sperre:
        if not p.is_file():
            fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(secrets.token_bytes(32))
        return p.read_bytes()


# --- E-Mail und Passwort zuruecksetzen ---------------------------------------
#
# Die Adresse ist freiwillig. Ohne sie laeuft alles wie bisher - nur
# zuruecksetzen kann man dann nichts, und das ist in Ordnung: ein Server, der
# keine Mail verschickt, ist einer weniger, der verschickt, was er nicht soll.
#
# Die Marke wird **gehasht** gespeichert, genau wie ein Passwort. Wer an die
# Benutzerdatei kommt, kann damit keinen gueltigen Link bauen. Sie gilt 30
# Minuten und genau einmal; mit dem neuen Passwort wechselt ausserdem die
# Sitzungsmarke, also fliegen alle offenen Sitzungen raus - auch die von
# jemandem, der schon drin war.
RUECK_MINUTEN = 30
RUECK_PRO_STUNDE = 3

EMAIL_MUSTER = re.compile(r"^[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9.-]{1,251}\.[A-Za-z]{2,24}$")


def email_von(name: str) -> str:
    b = _lesen()["benutzer"].get((name or "").strip().lower())
    return (b or {}).get("email", "")


def email_setzen(name: str, email: str) -> None:
    name = (name or "").strip().lower()
    # str(): was aus dem JSON kommt, muss kein Text sein.
    email = str(email or "").strip()
    if email and not EMAIL_MUSTER.match(email):
        raise BenutzerFehler("Das sieht nicht wie eine E-Mail-Adresse aus")
    with _sperre:
        daten = _lesen()
        if name not in daten["benutzer"]:
            raise BenutzerFehler("Den Benutzer gibt es nicht")
        # Zwei Zugaenge mit derselben Adresse waeren beim Zuruecksetzen nicht
        # auseinanderzuhalten - dann bekaeme einer den Link fuer den anderen.
        for anderer, b in daten["benutzer"].items():
            if anderer != name and email and str(b.get("email") or "").lower() == email.lower():
                raise BenutzerFehler("Diese Adresse ist schon bei einem anderen Zugang eingetragen")
        # Die Adresse ist der zweite Schritt, wenn der Mailweg an ist. Sie
        # einfach wegzunehmen hiesse: beim naechsten Anmelden fragt der Server
        # nach einem Code, den er an niemanden mehr schicken kann. Wer die
        # App nicht auch eingerichtet hat, kommt dann nicht mehr hinein.
        if not email and ((daten["benutzer"][name].get("zweimail") or {}).get("an")):
            raise BenutzerFehler(
                "Der Code per Mail ist für diesen Zugang eingeschaltet - ohne Adresse "
                "käme er nirgends an. Erst im Profil abschalten, dann die Adresse entfernen.")
        daten["benutzer"][name]["email"] = email
        daten["benutzer"][name].pop("rueck", None)      # alte Marken gelten nicht mehr
        _schreiben(daten)


def _wer_ist(wer: str, daten: dict) -> str:
    """Name oder E-Mail zu einem Benutzernamen - oder leer."""
    wer = (wer or "").strip()
    if not wer:
        return ""
    klein = wer.lower()
    if klein in daten["benutzer"]:
        return klein
    for name, b in daten["benutzer"].items():
        if b.get("email", "") and b["email"].lower() == klein:
            return name
    return ""


def _markenhash(marke: str) -> str:
    return hashlib.sha256((marke or "").encode("utf-8")).hexdigest()


def rueckstellung_anlegen(wer: str) -> dict | None:
    """Marke fuer "Passwort vergessen". Gibt None zurueck, wenn es nichts zu
    schicken gibt - der Aufrufer antwortet trotzdem immer dasselbe."""
    jetzt = time.time()
    with _sperre:
        daten = _lesen()
        name = _wer_ist(wer, daten)
        if not name:
            return None
        b = daten["benutzer"][name]
        if not b.get("email"):
            return None
        rueck = b.get("rueck") if isinstance(b.get("rueck"), dict) else {}
        # Bremse je Zugang: sonst ist der Knopf ein Weg, jemandem das Postfach
        # vollzuschicken.
        versuche = [t for t in rueck.get("wann", []) if isinstance(t, (int, float))
                    and jetzt - t < 3600]
        if len(versuche) >= RUECK_PRO_STUNDE:
            return None
        marke = secrets.token_urlsafe(32)
        versuche.append(jetzt)
        b["rueck"] = {"hash": _markenhash(marke), "bis": jetzt + RUECK_MINUTEN * 60,
                      "wann": versuche}
        _schreiben(daten)
        return {"name": name, "email": b["email"], "marke": marke}


def rueckstellung_name(marke: str) -> str:
    """Zu welchem Zugang gehoert die Marke - oder leer, wenn sie nichts taugt."""
    if not marke:
        return ""
    gesucht = _markenhash(marke)
    jetzt = time.time()
    daten = _lesen()
    for name, b in daten["benutzer"].items():
        rueck = b.get("rueck")
        if not isinstance(rueck, dict) or not rueck.get("hash"):
            continue
        if not secrets.compare_digest(rueck["hash"], gesucht):
            continue
        if jetzt > float(rueck.get("bis") or 0):
            return ""
        return name
    return ""


def rueckstellung_einloesen(marke: str, passwort: str) -> str:
    name = rueckstellung_name(marke)
    if not name:
        raise BenutzerFehler("Dieser Link gilt nicht mehr. Bitte neu anfordern.")
    if len(passwort or "") < 8:
        raise BenutzerFehler("Das Passwort braucht mindestens 8 Zeichen")
    passwort_setzen(name, passwort)
    with _sperre:
        daten = _lesen()
        if name in daten["benutzer"]:
            # Die Marke ist verbraucht. Der Zaehler bleibt stehen, sonst waere
            # die Bremse mit jedem erfolgreichen Zuruecksetzen wieder offen.
            rueck = daten["benutzer"][name].get("rueck")
            daten["benutzer"][name]["rueck"] = {
                "wann": (rueck or {}).get("wann", []) if isinstance(rueck, dict) else []}
            _schreiben(daten)
    return name


# --- Benachrichtigung bei Anmeldeversuchen -----------------------------------
#
# Drei Stufen, je Zugang: aus, nur fehlgeschlagene, alle. Fehlgeschlagene ist
# die Voreinstellung fuer jeden, der eine Adresse eintraegt - genau darum ging
# es: zu merken, wenn jemand an der eigenen Tuer ruettelt.
#
# Mit Bremse. Ohne sie ist die Warnung nach dem dritten Versuch Spam, und Spam
# wird weggeklickt - dann faellt auch der echte Einbruch nicht mehr auf. Also
# hoechstens eine Nachricht je Viertelstunde, und darin steht, wie viele
# Versuche seitdem noch kamen.
MELDE_ARTEN = ("aus", "fehler", "alle")
MELDE_PAUSE = 15 * 60


def meldung_von(name: str) -> str:
    b = _lesen()["benutzer"].get((name or "").strip().lower())
    if not b:
        return "aus"
    art = (b.get("melde") or {}).get("art")
    # Wer eine Adresse hat und nie etwas eingestellt hat, bekommt Bescheid,
    # wenn jemand sein Passwort raet. Das ist die Stufe, die man sich im
    # Nachhinein gewuenscht haette.
    return art if art in MELDE_ARTEN else ("fehler" if b.get("email") else "aus")


def meldung_setzen(name: str, art: str) -> None:
    art = str(art or "").strip()
    if art not in MELDE_ARTEN:
        raise BenutzerFehler("Benachrichtigung: aus, fehler oder alle")
    with _sperre:
        daten = _lesen()
        if name not in daten["benutzer"]:
            raise BenutzerFehler("Den Benutzer gibt es nicht")
        melde = daten["benutzer"][name].get("melde")
        if not isinstance(melde, dict):
            melde = {}
        melde["art"] = art
        daten["benutzer"][name]["melde"] = melde
        _schreiben(daten)


def meldung_faellig(name: str, geglueckt: bool) -> dict | None:
    """Soll jetzt eine Nachricht raus - und was stand seit der letzten an?

    Gibt None zurueck, wenn nichts zu melden ist. Zaehlt dabei mit, was die
    Bremse verschluckt hat, damit die naechste Nachricht es nachtragen kann.
    """
    name = (name or "").strip().lower()
    jetzt = time.time()
    with _sperre:
        daten = _lesen()
        b = daten["benutzer"].get(name)
        if not b or not b.get("email"):
            return None
        art = meldung_von(name)
        if art == "aus" or (art == "fehler" and geglueckt):
            return None
        melde = b.get("melde") if isinstance(b.get("melde"), dict) else {}
        zuletzt = float(melde.get("zuletzt") or 0)
        verschluckt = int(melde.get("verschluckt") or 0)
        if jetzt - zuletzt < MELDE_PAUSE:
            melde["verschluckt"] = verschluckt + 1
            melde["art"] = art
            b["melde"] = melde
            _schreiben(daten)
            return None
        melde.update({"art": art, "zuletzt": jetzt, "verschluckt": 0})
        b["melde"] = melde
        _schreiben(daten)
        return {"email": b["email"], "name": name, "verschluckt": verschluckt}
