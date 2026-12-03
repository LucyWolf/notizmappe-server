"""Der Server am Stück: Anmeldung, Trennung der Benutzer, Positivliste.

    .venv/bin/python tests/test_server.py

Läuft gegen eine Wegwerf-Ablage unter /tmp und gegen das Desktop-Programm in
./desktop (tools/desktop_holen.sh holt es dorthin).

Worauf es ankommt:
* Ohne Anmeldung kommt nichts heraus - auch nicht über Umwege.
* Zwei Benutzer sehen einander nicht. Das ist die Eigenschaft, die man nicht
  nachträglich einbauen kann, wenn sie einmal falsch war.
* Methoden, die auf einem Server nichts zu suchen haben (Dateidialoge, Updates,
  Programme starten), sind gesperrt - und zwar über eine Positivliste, damit
  eine neue Methode im Desktop nicht versehentlich offen steht.
"""
import os
import shutil
import sys
import tempfile
import json
import time
import urllib.parse
from pathlib import Path

WURZEL = Path(__file__).resolve().parent.parent
DESKTOP = WURZEL / "desktop"
if not (DESKTOP / "app").is_dir():
    sys.exit(f"Erst das Desktop-Programm holen: DESKTOP_PFAD=../notizmappe {WURZEL}/tools/desktop_holen.sh")

DATEN = Path(tempfile.mkdtemp(prefix="notizserver-test-"))
os.environ["NOTIZMAPPE_DATEN"] = str(DATEN)
os.environ["NOTIZMAPPE_DESKTOP"] = str(DESKTOP)
os.environ["NOTIZMAPPE_QUELLE"] = "http://127.0.0.1:1"     # kein echtes GitHub
os.environ.pop("NOTIZEN_ORDNER", None)
sys.path.insert(0, str(WURZEL / "web"))

from fastapi.testclient import TestClient                   # noqa: E402

import server                                              # noqa: E402

fehler = []


def pruefe(was, bedingung, extra=""):
    print(("  ok  " if bedingung else "FEHLER") + "  " + was + (f"   {extra}" if extra and not bedingung else ""))
    if not bedingung:
        fehler.append(was)


def klient_roh(klient, methode, args):
    return klient.post(f"/bruecke/{methode}", json={"args": args},
                       headers={"X-Notizmappe": "1"})


def ruf(klient, methode, *args):
    a = klient.post(f"/bruecke/{methode}", json={"args": list(args)},
                    headers={"X-Notizmappe": "1"})
    try:
        return a.status_code, a.json()
    except ValueError:
        return a.status_code, {}


# --- Ersteinrichtung ---------------------------------------------------------
print("Einrichtung")
k = TestClient(server.app, follow_redirects=False)
a = k.get("/")
pruefe("Ohne Anmeldung keine Notizen", a.status_code == 303 and a.headers["location"] == "/anmelden")
a = k.get("/anmelden")
pruefe("Ohne Benutzer kommt die Einrichtungsseite", "einrichten" in a.text and "Verwalter" in a.text)
pruefe("stil.css gibt es ohne Anmeldung (sonst nacktes Formular)",
       k.get("/stil.css").status_code == 200)
pruefe("mappe.js ist dieselbe Datei wie im Desktop",
       k.get("/mappe.js").text == (DESKTOP / "app/oberflaeche/mappe.js").read_text(encoding="utf-8"))

a = k.post("/einrichten", data={"name": "lucy", "passwort": "kurz", "passwort2": "kurz"})
pruefe("Zu kurzes Passwort wird abgelehnt", server.nutzer.leer())
a = k.post("/einrichten", data={"name": "lucy", "passwort": "geheim1234", "passwort2": "anders1234"})
pruefe("Zwei verschiedene Passwörter werden abgelehnt", server.nutzer.leer())
a = k.post("/einrichten", data={"name": "Lucy", "passwort": "geheim1234", "passwort2": "geheim1234"})
pruefe("Erster Benutzer angelegt und gleich angemeldet",
       a.status_code == 303 and a.headers["location"] == "/" and not server.nutzer.leer())
pruefe("Name klein geschrieben", [b["name"] for b in server.nutzer.liste()] == ["lucy"])
pruefe("Der Erste ist Verwalter", server.nutzer.liste()[0]["verwalter"])
a = k.post("/einrichten", data={"name": "zweiter", "passwort": "geheim1234", "passwort2": "geheim1234"})
pruefe("Einrichten geht nur, solange es keinen Benutzer gibt",
       len(server.nutzer.liste()) == 1)

# --- Keks --------------------------------------------------------------------
print("\nAnmeldung")
keks = next((c for c in k.cookies.jar if c.name == server.KEKS), None)
pruefe("Sitzungs-Keks ist gesetzt", keks is not None)
rohkeks = k.get("/").headers.get("set-cookie", "")
k2 = TestClient(server.app, follow_redirects=False)
a = k2.post("/anmelden", data={"name": "lucy", "passwort": "falsch12345"})
pruefe("Falsches Passwort fuehrt zurueck zur Anmeldung",
       a.status_code == 303 and "fehler" in a.headers["location"])
pruefe("Und setzt keinen Keks", server.KEKS not in a.headers.get("set-cookie", ""))
a = k2.post("/anmelden", data={"name": "gibtsnicht", "passwort": "falsch12345"})
pruefe("Unbekannter Name sagt nicht, dass es ihn nicht gibt",
       "Name+oder+Passwort" in a.headers["location"])
a = k2.post("/anmelden", data={"name": "lucy", "passwort": "geheim1234"})
pruefe("Richtiges Passwort meldet an", a.status_code == 303 and a.headers["location"] == "/")
keks_kopf = a.headers.get("set-cookie", "")
pruefe("Keks ist HttpOnly", "httponly" in keks_kopf.lower())
pruefe("Keks hat SameSite", "samesite" in keks_kopf.lower())
pruefe("Ohne HTTPS kein Secure (sonst kaeme niemand im eigenen Netz hinein)",
       "secure" not in keks_kopf.lower())

gefaelscht = TestClient(server.app, follow_redirects=False)
gefaelscht.cookies.set(server.KEKS, "lucy:99999999999:dasistnichtunterschrieben")
pruefe("Gefaelschter Keks gilt nicht",
       gefaelscht.get("/").status_code == 303)
pruefe("Und auch nicht an der Bruecke", ruf(gefaelscht, "baum")[0] == 401)

# --- Die Bruecke -------------------------------------------------------------
print("\nBrücke")
pruefe("Ohne den eigenen Kopf kein Aufruf (gegen fremde Seiten)",
       k.post("/bruecke/baum", json={"args": []}).status_code == 400)
lage, antwort = ruf(k, "baum")
pruefe("Baum kommt", lage == 200 and "notizbuecher" in antwort, antwort)
for gesperrt in ("ordner_setzen", "ordner_waehlen", "update", "update_stand",
                 "anhang_oeffnen", "anhang_speichern_unter", "sperre_einrichten",
                 "entsperren", "sperren", "rettung_speichern", "optionen_setzen",
                 "_dialog_speichern", "__class__"):
    lage, _ = ruf(k, gesperrt)
    pruefe(f"{gesperrt} ist gesperrt", lage == 403)
pruefe("version wird ohne GitHub beantwortet",
       ruf(k, "version")[1].get("installiert") == server.DESKTOP_FASSUNG)
lage, e = ruf(k, "einstellungen")
pruefe("einstellungen sagt: nicht am selben Rechner", e.get("hier") is False, e)
pruefe("und der Ordner wird nicht als Serverpfad verraten",
       "/daten" not in str(e.get("ordner", "")), e)
lage, _ = ruf(k, "seite_lesen", {"boeses": "objekt"}, [1, 2], None)
pruefe("Unsinnige Werte geben einen Fehler, keinen Absturz", lage == 200)
lage, _ = ruf(k, "baum", *range(9))
pruefe("Zu viele Werte werden abgelehnt", lage == 200 and "fehler" in _, _)

# --- Zwei Benutzer -----------------------------------------------------------
print("\nZwei Benutzer sehen einander nicht")
a = k.post("/benutzer/anlegen", data={"name": "gast", "passwort": "gastpasswort"})
pruefe("Verwalter kann einen Benutzer anlegen",
       "gast" in [b["name"] for b in server.nutzer.liste()])
buch = ruf(k, "notizbuch_anlegen", "Privat")[1]["name"]
absch = ruf(k, "abschnitt_anlegen", buch, "Geheim")[1]["name"]
seite = ruf(k, "seite_anlegen", buch, absch, "Meine Seite")[1]["name"]

g = TestClient(server.app, follow_redirects=False)
g.post("/anmelden", data={"name": "gast", "passwort": "gastpasswort"})
lage, gastbaum = ruf(g, "baum")
pruefe("Der Gast sieht die Notizbuecher von lucy nicht",
       all(b["name"] != buch for b in gastbaum.get("notizbuecher", [])), gastbaum)
lage, versuch = ruf(g, "seite_lesen", buch, absch, seite)
pruefe("Und kann die Seite auch nicht gezielt lesen", "fehler" in versuch, versuch)
pruefe("Jeder Benutzer hat einen eigenen Ordner",
       (DATEN / "notizen/lucy").is_dir() and (DATEN / "notizen/gast").is_dir())
pruefe("Die Seite liegt im Ordner von lucy",
       (DATEN / f"notizen/lucy/{buch}/{absch}/{seite}.json").is_file())
pruefe("Der Gast darf keine Benutzer verwalten", g.get("/benutzer").status_code == 403)
pruefe("Und auch keinen anlegen",
       g.post("/benutzer/anlegen", data={"name": "noch1", "passwort": "geheim1234"}).status_code == 303
       and "noch1" not in [b["name"] for b in server.nutzer.liste()])

# --- Anhaenge ----------------------------------------------------------------
print("\nAnhänge")
import base64                                               # noqa: E402
bild = base64.b64encode(bytes.fromhex("89504e470d0a1a0a") + b"\x00" * 40 + b"INHALT").decode()
lage, ab = ruf(k, "anhang_ablegen", buch, absch, seite, "bild.png", bild)
pruefe("Anhang laesst sich ablegen", "fehler" not in ab, ab)
a = k.get("/anhang", params={"notizbuch": buch, "abschnitt": absch, "name": seite,
                             "datei": ab["datei"]})
pruefe("Download kommt mit Dateinamen", a.status_code == 200 and ab["datei"] in a.headers.get("content-disposition", ""))
pruefe("Download wird nicht im Browser angezeigt",
       a.headers["content-type"] == "application/octet-stream"
       and a.headers.get("x-content-type-options") == "nosniff")
pruefe("Der Inhalt stimmt", b"INHALT" in a.content)

# --- Quer in fremde Notizen? -------------------------------------------------
#
# Die Trennung oben prueft den geraden Weg. Hier der krumme: Namen mit "..",
# mit Schraegstrichen, mit absolutem Pfad. Am Desktop waere das egal - dort
# gehoert alles demselben Menschen. Hier liegen die Ordner nebeneinander, und
# ein Name ist das einzige, was zwischen ihnen steht.
print("\nKrumme Wege")
lage, _ = ruf(k, "seite_speichern", {"notizbuch": buch, "abschnitt": absch, "name": seite,
                                     "rev": 1, "titel": seite,
                                     "elemente": [{"id": "x", "typ": "text", "x": 0, "y": 0,
                                                   "b": 100, "html": "PASSWORT=hunter2"}]})
pruefe("lucy legt etwas Geheimes ab", lage == 200, _)
lage, zurueck = ruf(k, "seite_lesen", buch, absch, seite)
pruefe("und liest es selbst wieder", "hunter2" in json.dumps(zurueck))

TRICKS = [
    (f"../lucy/{buch}", absch, seite),
    (f"../../notizen/lucy/{buch}", absch, seite),
    (buch, f"../../../lucy/{buch}/{absch}", seite),
    (buch, absch, f"../../../lucy/{buch}/{absch}/{seite}"),
    (f"/daten/notizen/lucy/{buch}", absch, seite),
    ("..", "..", f"lucy/{buch}/{absch}/{seite}"),
    (f"./../lucy/{buch}", f"./{absch}", f"./{seite}"),
    (f"{buch}\x00", absch, seite),
]
gelesen, geschrieben, geholt = [], [], []
for b_, s_, z_ in TRICKS:
    lage, d = ruf(g, "seite_lesen", b_, s_, z_)
    if "hunter2" in json.dumps(d):
        gelesen.append((b_, s_, z_))
    r = g.get("/anhang", params={"notizbuch": b_, "abschnitt": s_, "name": z_,
                                 "datei": ab["datei"]})
    if r.status_code == 200 and b"INHALT" in r.content:
        geholt.append((b_, s_, z_))
    ruf(g, "seite_speichern", {"notizbuch": b_, "abschnitt": s_, "name": z_,
                               "rev": 2, "titel": "weg", "elemente": []})
lage, danach = ruf(k, "seite_lesen", buch, absch, seite)
pruefe("Kein krummer Name liest fremde Notizen", not gelesen, str(gelesen))
pruefe("Keiner holt einen fremden Anhang", not geholt, str(geholt))
pruefe("Und keiner schreibt in fremde Notizen",
       "hunter2" in json.dumps(danach), danach)

a = g.get("/anhang", params={"notizbuch": buch, "abschnitt": absch, "name": seite,
                             "datei": ab["datei"]})
pruefe("Der Gast bekommt den Anhang nicht", a.status_code == 404)
anonym = TestClient(server.app, follow_redirects=False)
pruefe("Ohne Anmeldung gar nichts", anonym.get("/anhang").status_code == 303)

# --- Unlesbare Benutzerdatei -------------------------------------------------
#
# Der Unterschied zwischen "noch kein Zugang" und "ich komme an die Datei nicht
# heran" entscheidet, ob hier die Ersteinrichtung steht. Steht sie falsch da,
# legt sich der Nächste einen Verwalter an und hat alles. Genau das ist
# passiert, als ein Befehl im Container als root lief.
print("\nUnlesbare Benutzerdatei")
import os as _os                                                    # noqa: E402

datei = server.nutzer.datei()
sicherung = datei.read_bytes()
datei.write_bytes(b"{kaputt")
anonym2 = TestClient(server.app, follow_redirects=False)
a = anonym2.get("/anmelden")
pruefe("Keine Ersteinrichtung bei beschädigter Datei",
       a.status_code == 503 and "einrichten" not in a.text.lower(), a.status_code)
a = anonym2.post("/einrichten", data={"name": "eindringling", "passwort": "uebernahme12",
                                      "passwort2": "uebernahme12"})
pruefe("Und einrichten geht auch nicht", a.headers.get("location") == "/anmelden", a.headers)
pruefe("Es entsteht kein neuer Zugang", b"eindringling" not in datei.read_bytes())
a = anonym2.post("/anmelden", data={"name": "lucy", "passwort": "geheim1234"})
pruefe("Anmelden sagt, was los ist", "fehler=" in a.headers.get("location", ""), a.headers)
datei.write_bytes(sicherung)
pruefe("Nach der Reparatur geht wieder alles",
       anonym2.get("/anmelden").status_code == 200)

# --- Kein Weg zweimal --------------------------------------------------------
#
# Steht eine Route doppelt im Server, gewinnt die erste und die zweite ist
# toter Code - wer daran etwas ändert, wundert sich, warum nichts passiert.
# Genau das war eine Zeitlang so: 152 Zeilen standen zweimal identisch drin.
import re as _re                                                    # noqa: E402

serverquelle = (WURZEL / "web/server.py").read_text(encoding="utf-8")
alle_wege = [f"{a.upper()} {b}" for a, b in
             _re.findall(r'@app\.(get|post)\("([^"]+)"', serverquelle)]
doppelte = sorted({w for w in alle_wege if alle_wege.count(w) > 1})
pruefe("kein Weg steht zweimal im Server", not doppelte, ", ".join(doppelte))
pruefe("es gibt ueberhaupt Wege", len(alle_wege) > 10, f"{len(alle_wege)}")

# --- Unsinn an der Brücke ----------------------------------------------------
print("\nUnsinn über das Netz")
lage, a = ruf(k, "versionen", 1, 2, 3, 4, 5, 6, 7, 8)
pruefe("Zu viele Werte: klare Meldung", "Ungültiger Aufruf" in a.get("fehler", ""), a)
pruefe("Und die Signatur wird nicht verraten", "Bruecke." not in str(a), a)
lage, a = ruf(k, "versionen")
pruefe("Zu wenige Werte: klare Meldung", "Ungültiger Aufruf" in a.get("fehler", ""), a)
schlimm = []
for methode in sorted(server.ERLAUBT):
    for wert in (None, 42, [[[1]]], {"a": 1}, "\x00", "../../etc/passwd", True, 1e308):
        for args in ([wert], [wert] * 3):
            antwort = klient_roh(k, methode, args)
            if antwort.status_code >= 500 or "wo" in (antwort.json() if antwort.headers.get("content-type","").startswith("application/json") else {}):
                schlimm.append(f"{methode} {str(args)[:30]}")
pruefe("Keine Methode fällt bei Unsinn um", not schlimm, ", ".join(schlimm[:5]))

# --- Bremse: der eigene Zugang darf nicht fremdverriegelt werden -------------
print("\nBremse")
server.nutzer.anlegen("bremse", "bremsepasswort")
fremder = TestClient(server.app, follow_redirects=False, client=("203.0.113.9", 1))
for _ in range(10):
    fremder.post("/anmelden", data={"name": "bremse", "passwort": "falsch"})
eigen = TestClient(server.app, follow_redirects=False, client=("192.168.1.5", 2))
a = eigen.post("/anmelden", data={"name": "bremse", "passwort": "bremsepasswort"})
pruefe("Ein Fremder kann niemanden aussperren", a.headers.get("location") == "/", a.headers.get("location"))
a = fremder.post("/anmelden", data={"name": "bremse", "passwort": "bremsepasswort"})
pruefe("Der Fremde selbst bleibt gebremst", "Versuche" in a.headers.get("location", ""))
for i in range(server.MAX_BREMSE + 500):
    server.fehlversuch(f"9.9.9.9|name{i}")
pruefe("Die Bremse wächst nicht unbegrenzt", len(server._fehlversuche) <= server.MAX_BREMSE,
       len(server._fehlversuche))

# --- Passwortwechsel beendet offene Sitzungen --------------------------------
print("\nPasswortwechsel")
server.nutzer.anlegen("wechsel", "erstespasswort")
drin = TestClient(server.app, follow_redirects=False)
drin.post("/anmelden", data={"name": "wechsel", "passwort": "erstespasswort"})
pruefe("Vorher drin", drin.get("/").status_code == 200)
server.nutzer.passwort_setzen("wechsel", "zweitespasswort")
pruefe("Nach dem Wechsel draußen", drin.get("/").status_code == 303)
pruefe("Und auch nicht mehr an der Brücke", ruf(drin, "baum")[0] == 401)
wieder = TestClient(server.app, follow_redirects=False)
wieder.post("/anmelden", data={"name": "wechsel", "passwort": "zweitespasswort"})
pruefe("Mit dem neuen Passwort geht es wieder", wieder.get("/").status_code == 200)

# --- Der Stellvertreter springt nicht weg ------------------------------------
shim = (WURZEL / "web/shim.js").read_text(encoding="utf-8")
ohne_kommentare = "\n".join(z for z in shim.splitlines() if not z.strip().startswith("//"))
pruefe("Downloads springen nicht auf die Fehlerseite",
       "location.assign" not in ohne_kommentare and "fetch('/anhang" in shim)

# --- Verlauf und Papierkorb am Server ----------------------------------------
print("\nVerlauf und Papierkorb")
fehlen = server._fehlende_methoden()
pruefe("Die eingefrorene Fassung kennt alle freigegebenen Methoden", not fehlen,
       f"fehlt in Notizmappe {server.DESKTOP_FASSUNG}: {', '.join(fehlen)}")
lage, v = ruf(k, "versionen", buch, absch, seite)
pruefe("Versionen lassen sich abfragen", lage == 200 and "versionen" in v, v)
lage, korb = ruf(k, "papierkorb")
pruefe("Papierkorb lässt sich abfragen", lage == 200 and "eintraege" in korb, korb)
lage, _ = ruf(k, "onenote_einlesen", {})
pruefe("OneNote-Einlesen bleibt gesperrt (bräuchte einen Dateidialog)", lage == 403)

# Und die Trennung gilt auch hier: der Gast sieht den Papierkorb von lucy nicht.
ruf(k, "loeschen", "seite", [buch, absch, seite])
lage, meiner = ruf(k, "papierkorb")
lage, gastkorb = ruf(g, "papierkorb")
pruefe("Der Gast sieht den Papierkorb von lucy nicht",
       len(gastkorb.get("eintraege", [])) == 0 and len(meiner.get("eintraege", [])) > 0,
       (meiner, gastkorb))
lage, _ = ruf(k, "papierkorb_zurueck", {"eintrag": meiner["eintraege"][0]["eintrag"]})
pruefe("Zurückholen geht am Server", lage == 200 and "fehler" not in _, _)

# --- Was in einer Notiz stehen darf ------------------------------------------
#
# Am Desktop ist das Selbstbeschuss: wer sich ein <script> in die eigene Notiz
# schreibt, hat es sich selbst eingebrockt. In einem geteilten Projekt sitzt
# derjenige, bei dem es losgeht, aber woanders - und die Seite rendert das HTML
# in die Oberflaeche hinein. Gereinigt wird drueben; geprueft wird es hier,
# weil nur hier mehrere Leute dieselbe Seite aufmachen.
print("\nWas in einer Notiz stehen darf")
ANGRIFFE = (
    '<script>alert(1)</script>',
    '<img src=x onerror="alert(1)">',
    '<a href="javascript:alert(1)">klick</a>',
    '<div onclick="alert(1)">x</div>',
    '<iframe src="https://boese.example"></iframe>',
    '<svg><script>alert(1)</script></svg>',
    '<img src="data:text/html;base64,PHNjcmlwdD5hbGVydCgxKTwvc2NyaXB0Pg==">',
    '<form action="/benutzer/entfernen"><input name=name value=lucy></form>',
    '<style>body{display:none}</style>',
    '<object data="x"></object>',
    '<body onload=alert(1)>',
    '<p style="background:url(javascript:alert(1))">x</p>',
    '<math><mtext><script>alert(1)</script></mtext></math>',
    '<math><maction actiontype="toggle"><mi>a</mi></maction></math>',
    '<math display="block" onclick="alert(1)"><mi>a</mi></math>',
    '<math><mglyph src="https://boese.example/x.png"></math>',
    '<base href="https://boese.example/">',
    '<meta http-equiv="refresh" content="0;url=https://boese.example">',
    '<link rel=stylesheet href="https://boese.example/x.css">',
)
# <math> stand hier, solange MathML verboten war. Seit es Formeln gibt, ist
# es erlaubt - aber ohne jedes Attribut, und mglyph (laedt ein Bild) und
# maction (fuehrt beim Klicken etwas aus) bleiben draussen.
BOESE = ("<script", "onerror", "onclick", "onload", "javascript:", "<iframe",
         "<object", "<style", "<base", "http-equiv", "<link", "<form", "<svg",
         "<mglyph", "<maction", "display=", "data:text/html")
durch = []
lage, stand_ = ruf(k, "seite_lesen", buch, absch, seite)
rev = int(stand_.get("rev", 1))
for gift in ANGRIFFE:
    lage, _ = ruf(k, "seite_speichern", {"notizbuch": buch, "abschnitt": absch,
                                         "name": seite, "rev": rev, "titel": seite,
                                         "elemente": [{"id": "x", "typ": "text", "x": 0,
                                                       "y": 0, "b": 100, "html": gift}]})
    rev = int(_.get("rev", rev + 1))
    lage, d = ruf(k, "seite_lesen", buch, absch, seite)
    raus = (d.get("elemente") or [{}])[0].get("html", "").lower()
    if any(w in raus for w in BOESE):
        durch.append(f"{gift[:40]} -> {raus[:60]}")
pruefe("Kein Angriff ueberlebt das Speichern", not durch, " | ".join(durch[:3]))

# Gegenstueck: eine echte Formel muss bleiben. Sonst koennte man MathML
# wieder ganz verbieten und die Zeile darueber bliebe gruen.
formel = ('<math><mrow><mfrac><mi>a</mi><mn>2</mn></mfrac></mrow></math>')
lage, _ = ruf(k, "seite_speichern", {"notizbuch": buch, "abschnitt": absch,
                                     "name": seite, "rev": rev, "titel": seite,
                                     "elemente": [{"id": "x", "typ": "text", "x": 0,
                                                   "y": 0, "b": 100, "html": formel}]})
rev = int(_.get("rev", rev + 1))
lage, d = ruf(k, "seite_lesen", buch, absch, seite)
pruefe("Eine Formel aber schon",
       (d.get("elemente") or [{}])[0].get("html", "") == formel,
       (d.get("elemente") or [{}])[0].get("html", ""))

# --- Rollen und Rechte -------------------------------------------------------
#
# Der Punkt ist nicht, dass die Oberfläche Knöpfe ausgraut, sondern dass der
# Server es durchsetzt. Ein Recht, das man mit einem eigenen Aufruf umgehen
# kann, ist keins.
print("\nRollen und Rechte")
v = k.get("/verwaltung").json()
pruefe("Verwalter sieht die Verwaltung", v.get("darf") is True, v)
pruefe("Es gibt genau drei Rollen",
       [r["name"] for r in v["rollen"]] == ["Verwalter", "Benutzer", "Gast"], v["rollen"])
pruefe("Und jede sagt, wofür sie da ist",
       all(r.get("erklaerung") for r in v["rollen"]), v["rollen"])

def verwalte(klient, weg, rumpf):
    return klient.post(weg, json=rumpf, headers={"X-Notizmappe": "1"})

a = verwalte(k, "/verwaltung/benutzer", {"was": "anlegen", "name": "nurlesen",
                                         "passwort": "gastpasswort1", "rolle": "Gast"})
pruefe("Benutzer mit Rolle anlegen", a.status_code == 200, a.text[:80])
gast2 = TestClient(server.app, follow_redirects=False)
gast2.post("/anmelden", data={"name": "nurlesen", "passwort": "gastpasswort1"})
lage, _ = ruf(gast2, "baum")
pruefe("Gast darf lesen", lage == 200, _)
lage, _ = ruf(gast2, "notizbuch_anlegen", "Heimlich")
pruefe("Gast darf NICHT anlegen", lage == 403, (lage, _))
lage, _ = ruf(gast2, "seite_speichern", {"notizbuch": "x", "abschnitt": "y", "name": "z",
                                         "rev": 1, "titel": "t", "elemente": []})
pruefe("Gast darf NICHT schreiben", lage == 403, (lage, _))
lage, _ = ruf(gast2, "loeschen", "seite", ["a", "b", "c"])
pruefe("Gast darf NICHT löschen", lage == 403, (lage, _))
lage, _ = ruf(gast2, "papierkorb")
pruefe("Gast kommt nicht an den Papierkorb", lage == 403, (lage, _))
pruefe("Gast sieht die Verwaltung nicht", gast2.get("/verwaltung").json().get("darf") is False)
pruefe("Und kann auch keinen anlegen",
       verwalte(gast2, "/verwaltung/benutzer",
                {"was": "anlegen", "name": "schmuggel", "passwort": "egalegal1"}).status_code == 403)

pruefe("Eigene Rollen gibt es nicht mehr",
       verwalte(k, "/verwaltung/rolle", {"name": "Schreiber", "rechte": ["lesen"]}).status_code == 404)
pruefe("Eine erfundene Rolle wird abgelehnt",
       verwalte(k, "/verwaltung/benutzer",
                {"was": "rolle", "name": "nurlesen", "rolle": "Schreiber"}).status_code == 400)
verwalte(k, "/verwaltung/benutzer", {"was": "rolle", "name": "nurlesen", "rolle": "Benutzer"})
lage, _ = ruf(gast2, "notizbuch_anlegen", "Jetzt erlaubt")
pruefe("Als Benutzer darf er schreiben", lage == 200 and "fehler" not in _, (lage, _))

# Den letzten Verwalter darf niemand entmachten
pruefe("Letzten Verwalter nicht entmachten",
       verwalte(k, "/verwaltung/benutzer", {"was": "rolle", "name": "lucy", "rolle": "Gast"}).status_code == 400)
pruefe("Und nicht entfernen",
       verwalte(k, "/verwaltung/benutzer", {"was": "entfernen", "name": "lucy"}).status_code == 400)
pruefe("lucy ist noch Verwalter", "benutzer" in server.nutzer.rechte_von("lucy"))

# --- Aussehen: Designs und eigene Farben -------------------------------------
#
# Eigene Farben landen als CSS-Eigenschaft am <html>. Was hier durchkaeme,
# stuende also im Stil der Seite - deshalb Positivliste fuer die Namen und ein
# festes Muster fuer die Werte, nicht "irgendwie bereinigen".
print("\nAussehen")
pruefe("Ohne Anmeldung keine Auskunft", anonym.get("/aussehen").status_code == 401)
pruefe("Standard ist 'wie das Betriebssystem'",
       k.get("/aussehen").json().get("thema") == "system")
pruefe("ein Design laesst sich waehlen",
       verwalte(k, "/aussehen", {"thema": "flieder"}).json().get("thema") == "flieder")
pruefe("und wird gemerkt", k.get("/aussehen").json().get("thema") == "flieder")
pruefe("ein erfundenes Design nicht",
       verwalte(k, "/aussehen", {"thema": "neonpink"}).status_code == 400)

VOLL = {n: "#102030" for n in server.FARBNAMEN}
pruefe("eigene Farben gehen, wenn alle da sind",
       verwalte(k, "/aussehen", {"thema": "eigene", "farben": VOLL}).status_code == 200)
pruefe("unvollstaendig nicht",
       verwalte(k, "/aussehen", {"thema": "eigene",
                             "farben": {"--papier": "#102030"}}).status_code == 400)
pruefe("ein erfundener Farbname prallt ab",
       verwalte(k, "/aussehen", {"thema": "hell",
                             "farben": {"--boese": "#102030"}}).status_code == 400)
for boese in ("red; background:url(http://x)", "#fff", "url(x)", "var(--a)", ""):
    schlecht = dict(VOLL, **{"--papier": boese})
    pruefe(f"kein Stil ueber den Farbwert: {boese[:24]!r}",
           verwalte(k, "/aussehen", {"thema": "eigene", "farben": schlecht}).status_code == 400)

# --- Fassung: was läuft, und gibt es Neueres ---------------------------------
print("\nFassung")
pruefe("Ohne Anmeldung keine Auskunft", anonym.get("/fassung").status_code == 401)
f = k.get("/fassung").json()
pruefe("Sagt, welche Serverfassung läuft", f.get("laeuft") == server.FASSUNG, f)
pruefe("Und welche Oberfläche darin steckt",
       f.get("oberflaeche") == server.DESKTOP_FASSUNG, f)
pruefe("Und kommt ohne GitHub nicht ins Stolpern",
       "neuer" in f and isinstance(f["neuer"], bool), f)
# Der Knopf heisst "Nach Updates sehen" - also muss er nachsehen. Einmal hat er
# eine Stunde lang "das ist die neueste" gemeldet, waehrend die naechste Fassung
# schon bereitlag: der Zwischenspeicher galt auch fuer den ausdruecklichen Klick.
server._fassung_geholt[0] = time.time() - 30
server._fassung_geholt[1] = {"laeuft": "0.0.1", "neueste": "0.0.1", "neuer": False,
                             "fehler": "", "oberflaeche": "0.0.1"}
frisch = k.get("/fassung?frisch=1").json()
pruefe("frisch=1 geht am Zwischenspeicher vorbei", frisch.get("laeuft") == server.FASSUNG,
       frisch)
server._fassung_geholt[0] = time.time()
server._fassung_geholt[1] = {"laeuft": "0.0.2", "neueste": "0.0.2", "neuer": False,
                             "fehler": "", "oberflaeche": "0.0.2"}
pruefe("aber nicht oefter als alle 10 Sekunden",
       k.get("/fassung?frisch=1").json().get("laeuft") == "0.0.2")
# Ein Aussetzer bei GitHub darf nicht aus "es gibt eine neue Fassung" ein
# "alles aktuell" machen - und das vier Minuten lang.
server._fassung_geholt[0] = 0.0
server._fassung_geholt[1] = {"laeuft": server.FASSUNG, "neueste": "99.9.9",
                             "neuer": True, "fehler": "", "oberflaeche": "x"}
echt = server.urllib.request.urlopen
server.urllib.request.urlopen = lambda *a, **b: (_ for _ in ()).throw(OSError("kein Netz"))
try:
    aus = k.get("/fassung?frisch=1").json()
finally:
    server.urllib.request.urlopen = echt
pruefe("Ohne GitHub bleibt die letzte gute Auskunft stehen",
       aus.get("neueste") == "99.9.9" and aus.get("neuer") is True, aus)
pruefe("Und der Aussetzer steht trotzdem dabei", "GitHub" in aus.get("fehler", ""), aus)

server._fassung_geholt[0], server._fassung_geholt[1] = 0.0, {}
k.get("/fassung")

pruefe("Die Antwort wird wiederverwendet (kein Anklopfen je Aufruf)",
       k.get("/fassung").json() == f)
pruefe("Der Stellvertreter zeigt die Befehle zum Aktualisieren",
       "docker compose pull" in (WURZEL / "web/shim.js").read_text(encoding="utf-8"))

# --- Keine alte Oberfläche aus dem Zwischenspeicher --------------------------
print("\nZwischenspeicher")
a = k.get("/mappe.js")
pruefe("mappe.js wird vor dem Benutzen nachgefragt",
       "no-cache" in a.headers.get("cache-control", ""), a.headers.get("cache-control"))
pruefe("Und bringt eine Kennung mit, damit das billig bleibt",
       bool(a.headers.get("etag") or a.headers.get("last-modified")), dict(a.headers))
b2 = k.get("/mappe.js", headers={"If-None-Match": a.headers.get("etag", "")})
pruefe("Unveraendert kommt nur ein kurzes 'passt schon'",
       b2.status_code in (200, 304), b2.status_code)
pruefe("Die Seite selbst wird nie zwischengespeichert",
       "no-store" in k.get("/").headers.get("cache-control", ""))

# --- Die Einstellungen passen zum Server -------------------------------------
print("\nEinstellungen")
d = gast2.get("/verwaltung").json()
pruefe("Auch wer nichts verwalten darf, erfährt wer er ist",
       d.get("ich") == "nurlesen" and isinstance(d.get("meine_rechte"), list), d)
shimtext = (WURZEL / "web/shim.js").read_text(encoding="utf-8")
# Die Verwaltung steht seit Oberflaeche 1.2.29 in der gemeinsamen Datei -
# das Fenster zeigt sie auch, wenn es mit einem Server verbunden ist. Was
# dort steht, wird dort geprueft; was in shim.js bleibt, hier.
_verwtext = (DESKTOP / "app/oberflaeche/verwaltung.js").read_text(encoding="utf-8")
pruefe("Benutzer, Rollen und Mailversand stehen unter Optionen",
       "optionAnhaengen(abschnitt);" in _verwtext
       and "optionAnhaengen(el('section', { id: 'postteil' }" in _verwtext)
# Jeder Abschnitt dort bekommt einen Reiter. Was dabei schiefgehen kann,
# prueft tests/test_reiter.py in einem nachgebauten DOM.
pruefe("und bekommen oben eine Reiterleiste",
       "['Optionen-Reiter', Verwaltung.reiterBauen]" in shimtext
       and "id: 'optionenreiter'" in _verwtext)
pruefe("Der Reiter Konto heißt System",
       "kopf.textContent = 'System'" in shimtext
       and "reiter.textContent = 'System'" in shimtext)
# Umbenannt wird nur die Beschriftung: an data-punkt haengt die Umschaltung
# der Datei-Ebene, und die kommt aus der gemeinsamen Oberflaeche.
pruefe("Der Schlüssel data-punkt bleibt server",
       'data-punkt="server"' in shimtext)
pruefe("Wo die Notizen liegen, steht unter System statt auf eigenem Reiter",
       "const seite = systemseite();" in _verwtext
       and 'data-punkt="speicher"' not in shimtext
       and 'data-punkt="speicher"' not in _verwtext)
pruefe("Die Desktop-Sachen auf der Systemseite verschwinden dort",
       "kind.hidden = true" in shimtext)
pruefe("Aber sie bleiben im Gerüst stehen",
       "kind.remove()" not in shimtext.split("function einstellungenAnpassen")[1].split("function bereichBauen")[0])
for was in ("Aus OneNote übernehmen", "Sperre", "Version", "Schriften"):
    pruefe("Behandelt: " + was, ("'" + was + "'") in shimtext, was)
# Der Abmeldeknopf steht seit 1.2.4 in der gemeinsamen Oberflaeche - dort
# haengt er am Profil, und in dieser Fassung fuehrt er auf /abmelden.
_mappetext = (DESKTOP / "app/oberflaeche/mappe.js").read_text(encoding="utf-8")
pruefe("Es gibt einen Abmeldeknopf",
       "Abmelden" in _mappetext and "location.href = '/abmelden'" in _mappetext)
# Eigener Klient: ein Abmelden hier würde sonst alle folgenden Prüfungen
# mitreißen - genau das ist beim ersten Versuch passiert.
abmelder = TestClient(server.app, follow_redirects=False)
abmelder.post("/anmelden", data={"name": "lucy", "passwort": "geheim1234"})
pruefe("Vorher drin", abmelder.get("/").status_code == 200)
pruefe("Abmelden funktioniert", abmelder.get("/abmelden").status_code == 303)
pruefe("Und danach draußen", abmelder.get("/").status_code == 303)

# Ein Fehler bei der Ersteinrichtung landet in einer Adresse - und gehoert
# dort adress-kodiert, nicht HTML-kodiert. Sonst stand auf der Anmeldeseite
# &quot; statt eines Anfuehrungszeichens: die escapet selbst noch einmal.
print("\nErsteinrichtung")
import server as _s
_echt_leer, _echt_schon = _s.nutzer.leer, _s.nutzer.war_schon_eingerichtet
_echt_anlegen = _s.nutzer.anlegen
_s.nutzer.leer = lambda: True
_s.nutzer.war_schon_eingerichtet = lambda: False


def _meckern(*a, **b):
    # Eine Meldung mit Zeichen, die HTML- und Adress-Kodierung unterscheiden.
    raise _s.nutzer.BenutzerFehler('Die Rolle "A&B" gibt es nicht')


_s.nutzer.anlegen = _meckern
try:
    a = TestClient(server.app, follow_redirects=False).post(
        "/einrichten", data={"name": "lucy2", "passwort": "langgenug1",
                             "passwort2": "langgenug1"})
finally:
    _s.nutzer.leer, _s.nutzer.war_schon_eingerichtet = _echt_leer, _echt_schon
    _s.nutzer.anlegen = _echt_anlegen
ort = a.headers.get("location", "")
pruefe("Die Meldung steht adress-kodiert in der Umleitung",
       "fehler=" in ort and "&quot;" not in ort and "&amp;B" not in ort, ort)
seite = TestClient(server.app).get(ort).text
pruefe("Und die Anmeldeseite zeigt sie als Text, nicht als Kodierung",
       'Die Rolle &quot;A&amp;B&quot; gibt es nicht' in seite,
       [z for z in seite.splitlines() if "Rolle" in z][:1])

# --- Zwei Schritte beim Anmelden ---------------------------------------------
#
# Worauf es ankommt: der Zwischenzustand oeffnet nichts, die Notfallcodes gelten
# genau einmal, und eingeschaltet wird erst, wenn ein Code aus der App stimmt -
# sonst sperrt sich jemand aus, dessen App das Geheimnis nie bekommen hat.
print("\nZwei Schritte")
server.nutzer.anlegen("zwei", "zweipasswort1", rolle="Benutzer")
Z2 = TestClient(server.app, follow_redirects=False)
Z2.post("/anmelden", data={"name": "zwei", "passwort": "zweipasswort1"})
v = Z2.post("/zwei-schritte", json={"was": "vorbereiten"},
            headers={"X-Notizmappe": "1"}).json()
pruefe("Vorbereiten liefert QR, Geheimnis und Codes",
       v.get("qr", "").startswith("<svg") and len(v.get("codes", [])) == 10 and v.get("geheim"),
       list(v))
pruefe("Die Notfallcodes kommen VOR dem Einschalten",
       Z2.get("/zwei-schritte").json()["an"] is False)
pruefe("Mit falschem Code wird nicht eingeschaltet",
       Z2.post("/zwei-schritte", json={"was": "einschalten", "code": "000000"},
               headers={"X-Notizmappe": "1"}).status_code == 400
       and Z2.get("/zwei-schritte").json()["an"] is False)

echt = server.nutzer._totp(v["geheim"], int(time.time() // 30))
pruefe("Mit echtem Code geht es an",
       Z2.post("/zwei-schritte", json={"was": "einschalten", "code": echt},
               headers={"X-Notizmappe": "1"}).json().get("an") is True)

neu_an = TestClient(server.app, follow_redirects=False)
a = neu_an.post("/anmelden", data={"name": "zwei", "passwort": "zweipasswort1"})
pruefe("Anmelden führt zum zweiten Schritt", a.headers.get("location") == "/zweiter-schritt")
pruefe("Und öffnet noch gar nichts", neu_an.get("/").status_code == 303)
pruefe("Auch die Brücke bleibt zu", ruf(neu_an, "baum")[0] == 401)
a = neu_an.post("/zweiter-schritt", data={"code": "000000"})
pruefe("Falscher Code bringt nichts", "fehler=" in a.headers.get("location", ""))
# Der naechste Code aus der App - der vorige ist mit dem Einschalten
# verbraucht. Im Fenster liegt er trotzdem.
naechster = server.nutzer._totp(v["geheim"], int(time.time() // 30) + 1)
a = neu_an.post("/zweiter-schritt", data={"code": naechster})
pruefe("Richtiger Code lässt hinein",
       a.headers.get("location") == "/" and neu_an.get("/").status_code == 200)
# Und der Code, mit dem eingeschaltet wurde, gilt nicht mehr.
schon = TestClient(server.app, follow_redirects=False)
schon.post("/anmelden", data={"name": "zwei", "passwort": "zweipasswort1"})
a = schon.post("/zweiter-schritt", data={"code": echt})
pruefe("Der Code vom Einschalten ist verbraucht",
       "schon+benutzt" in a.headers.get("location", ""), a.headers.get("location"))

mit_code = TestClient(server.app, follow_redirects=False)
mit_code.post("/anmelden", data={"name": "zwei", "passwort": "zweipasswort1"})
a = mit_code.post("/zweiter-schritt", data={"code": v["codes"][0]})
pruefe("Ein Notfallcode geht auch", a.headers.get("location") == "/")
pruefe("Und ist danach verbraucht",
       Z2.get("/zwei-schritte").json()["codes_uebrig"] == 9)
nochmal = TestClient(server.app, follow_redirects=False)
nochmal.post("/anmelden", data={"name": "zwei", "passwort": "zweipasswort1"})
pruefe("Derselbe Notfallcode kein zweites Mal",
       "fehler=" in nochmal.post("/zweiter-schritt",
                                 data={"code": v["codes"][0]}).headers.get("location", ""))

# Abmelden muss auch die halbe Anmeldung beenden. Sonst reicht der Halbkeks
# plus ein gueltiger Code, um daraus eine volle Sitzung zu machen - abgemeldet
# hin oder her.
halb = TestClient(server.app, follow_redirects=False)
halb.post("/anmelden", data={"name": "zwei", "passwort": "zweipasswort1"})
pruefe("Nach dem Passwort steht die halbe Anmeldung",
       halb.post("/zweiter-schritt", data={"code": "000000"}
                 ).headers.get("location", "").startswith("/zweiter-schritt"))
halb.get("/abmelden")
a = halb.post("/zweiter-schritt", data={"code": v["codes"][1]})
pruefe("Nach dem Abmelden ist auch die halbe Anmeldung weg",
       a.headers.get("location") == "/anmelden?fehler=Bitte+neu+anmelden.",
       a.headers.get("location"))
pruefe("Und der Notfallcode ist dabei nicht verbraucht worden",
       Z2.get("/zwei-schritte").json()["codes_uebrig"] == 9)

# Ein Code aus der App gilt genau einmal. Ohne das laesst er sich im Fenster
# von anderthalb Minuten mehrfach einloesen - wer ihn einmal mitliest, kommt
# damit hinterher noch hinein.
# Die Uhr laesst sich hier nicht vorstellen, und im Fenster liegen nur drei
# Schritte - die sind oben schon verbraucht. Also den Zaehler zuruecksetzen,
# so als waere eine Minute vergangen.
_d = server.nutzer._lesen()
_d["benutzer"]["zwei"]["zwei"].pop("zuletzt", None)
server.nutzer._schreiben(_d)

zweimal = TestClient(server.app, follow_redirects=False)
zweimal.post("/anmelden", data={"name": "zwei", "passwort": "zweipasswort1"})
derselbe = server.nutzer._totp(v["geheim"], int(time.time() // 30))
a = zweimal.post("/zweiter-schritt", data={"code": derselbe})
pruefe("Ein frischer Code aus der App geht", a.headers.get("location") == "/", a.headers)
nochmal2 = TestClient(server.app, follow_redirects=False)
nochmal2.post("/anmelden", data={"name": "zwei", "passwort": "zweipasswort1"})
a = nochmal2.post("/zweiter-schritt", data={"code": derselbe})
pruefe("Derselbe Code ein zweites Mal nicht",
       "fehler=" in a.headers.get("location", ""), a.headers.get("location"))
pruefe("und die Meldung sagt, warum - nicht 'stimmt nicht'",
       "schon+benutzt" in a.headers.get("location", ""), a.headers.get("location"))

pruefe("Ohne Zwischenschritt kommt man nicht an die Seite",
       TestClient(server.app, follow_redirects=False).get("/zweiter-schritt").status_code == 303)
pruefe("Einrichten für jemand anderen geht nicht - auch nicht als Verwalter",
       k.post("/zwei-schritte", json={"was": "vorbereiten", "benutzer": "zwei"},
              headers={"X-Notizmappe": "1"}).status_code == 403)
pruefe("Abschalten für jemand anderen darf ein Verwalter",
       k.post("/zwei-schritte", json={"was": "aus", "benutzer": "zwei"},
              headers={"X-Notizmappe": "1"}).status_code == 200)
pruefe("Danach genügt wieder das Passwort",
       TestClient(server.app, follow_redirects=False).post(
           "/anmelden", data={"name": "zwei", "passwort": "zweipasswort1"}
       ).headers.get("location") == "/")
pruefe("Ein Benutzer darf das nicht bei anderen",
       gast2.post("/zwei-schritte", json={"was": "aus", "benutzer": "lucy"},
                  headers={"X-Notizmappe": "1"}).status_code == 403)

# --- Zweiter Schritt per Mail ------------------------------------------------
#
# Zweiter Weg neben der App, unabhaengig an- und abschaltbar. Die gefaehrliche
# Stelle ist die Pruefung: sie liess frueher jeden durch, bei dem die App aus
# war ("gar nicht eingeschaltet"). Ist nur der Mailweg an, waere das die offene
# Tuer - Passwort genuegt, Code egal.
print("\nZweiter Schritt per Mail")
server.nutzer.anlegen("mailzwei", "mailpasswort1", rolle="Benutzer")
MZ = TestClient(server.app, follow_redirects=False)
MZ.post("/anmelden", data={"name": "mailzwei", "passwort": "mailpasswort1"})

pruefe("Ohne Adresse im Profil gibt es den Mailweg nicht",
       MZ.get("/zwei-schritte").json()["mail_moeglich"] is False)
a = MZ.post("/zwei-schritte", json={"was": "mail", "an": True},
            headers={"X-Notizmappe": "1"})
pruefe("und er lässt sich auch nicht einschalten",
       a.status_code == 400 and "Mailadresse" in a.json().get("fehler", ""), a.text)

server.nutzer.email_setzen("mailzwei", "mailzwei@example.de")
a = MZ.post("/zwei-schritte", json={"was": "mail", "an": True},
            headers={"X-Notizmappe": "1"})
pruefe("Mit Adresse geht er an", a.status_code == 200 and a.json().get("mail") is True, a.text)
pruefe("Die App bleibt davon unberührt", MZ.get("/zwei-schritte").json()["an"] is False)

nur_mail = TestClient(server.app, follow_redirects=False)
a = nur_mail.post("/anmelden", data={"name": "mailzwei", "passwort": "mailpasswort1"})
pruefe("Nur der Mailweg führt trotzdem zum zweiten Schritt",
       a.headers.get("location") == "/zweiter-schritt", a.headers.get("location"))
pruefe("Und das Passwort allein öffnet nichts", nur_mail.get("/").status_code == 303)
a = nur_mail.post("/zweiter-schritt", data={"code": "123456"})
pruefe("Ein geratener Code kommt nicht durch",
       "fehler=" in a.headers.get("location", ""), a.headers.get("location"))

code = server.nutzer.mailcode_erzeugen("mailzwei")
pruefe("Der Code aus der Mail hat sechs Ziffern", len(code) == 6 and code.isdigit(), code)
a = nur_mail.post("/zweiter-schritt", data={"code": code})
pruefe("und lässt hinein", a.headers.get("location") == "/" and nur_mail.get("/").status_code == 200,
       a.headers.get("location"))

wieder = TestClient(server.app, follow_redirects=False)
wieder.post("/anmelden", data={"name": "mailzwei", "passwort": "mailpasswort1"})
pruefe("Derselbe Code gilt kein zweites Mal",
       "fehler=" in wieder.post("/zweiter-schritt",
                                data={"code": code}).headers.get("location", ""))

# Abgelaufen: die Uhr laesst sich nicht vorstellen, also das Ablaufdatum
# zurueckdatieren - so als waeren elf Minuten vergangen.
alt = server.nutzer.mailcode_erzeugen("mailzwei")
_d = server.nutzer._lesen()
_d["benutzer"]["mailzwei"]["zweimail"]["bis"] = time.time() - 1
server.nutzer._schreiben(_d)
pruefe("Ein abgelaufener Code gilt nicht",
       server.nutzer.mailcode_pruefen("mailzwei", alt) is False)

viele = server.nutzer.mailcode_erzeugen("mailzwei")
for _ in range(server.nutzer.MAILCODE_VERSUCHE):
    server.nutzer.mailcode_pruefen("mailzwei", "000000")
pruefe("Nach zu vielen Fehlgriffen ist der Code tot - auch der richtige",
       server.nutzer.mailcode_pruefen("mailzwei", viele) is False)

# Beide Wege an: jeder gilt fuer sich.
vm = MZ.post("/zwei-schritte", json={"was": "vorbereiten"},
             headers={"X-Notizmappe": "1"}).json()
MZ.post("/zwei-schritte", json={"was": "einschalten",
                                "code": server.nutzer._totp(vm["geheim"],
                                                            int(time.time() // 30))},
        headers={"X-Notizmappe": "1"})
stand = MZ.get("/zwei-schritte").json()
pruefe("Beide zusammen gehen", stand["an"] is True and stand["mail"] is True, stand)
beide = TestClient(server.app, follow_redirects=False)
beide.post("/anmelden", data={"name": "mailzwei", "passwort": "mailpasswort1"})
mcode = server.nutzer.mailcode_erzeugen("mailzwei")
pruefe("Mit beiden an geht der Mailcode weiterhin",
       beide.post("/zweiter-schritt", data={"code": mcode}).headers.get("location") == "/")
beide2 = TestClient(server.app, follow_redirects=False)
beide2.post("/anmelden", data={"name": "mailzwei", "passwort": "mailpasswort1"})
pruefe("und der Code aus der App auch",
       beide2.post("/zweiter-schritt",
                   data={"code": server.nutzer._totp(vm["geheim"],
                                                     int(time.time() // 30) + 1)}
                   ).headers.get("location") == "/")

# Der Knopf auf der Codeseite: ohne halbe Anmeldung ist er nichts wert.
pruefe("Code anfordern geht nur mit halber Anmeldung",
       TestClient(server.app, follow_redirects=False).post(
           "/zweiter-schritt/mail").headers.get("location")
       == "/anmelden?fehler=Bitte+neu+anmelden.")

verschickt = []
_echt_senden = server.post.senden
server.post.senden = lambda ziel, betreff, text: verschickt.append((ziel, betreff, text))
knopf = TestClient(server.app, follow_redirects=False)
knopf.post("/anmelden", data={"name": "mailzwei", "passwort": "mailpasswort1"})
a = knopf.post("/zweiter-schritt/mail")
pruefe("Mit halber Anmeldung geht eine Mail raus",
       len(verschickt) == 1 and verschickt[0][0] == "mailzwei@example.de", verschickt)
pruefe("und die Seite sagt es", "hinweis=" in a.headers.get("location", ""))
_ziffern = [w for w in verschickt[0][2].split() if w.isdigit() and len(w) == 6]
pruefe("Der Code steht in der Nachricht", len(_ziffern) == 1, verschickt[0][2][:80])
nach_knopf = TestClient(server.app, follow_redirects=False)
nach_knopf.post("/anmelden", data={"name": "mailzwei", "passwort": "mailpasswort1"})
pruefe("und er lässt hinein",
       nach_knopf.post("/zweiter-schritt",
                       data={"code": _ziffern[0]}).headers.get("location") == "/")
server.post.senden = _echt_senden

# Die Adresse ist der zweite Schritt. Sie im Profil wegzunehmen, waehrend der
# Mailweg an ist, hiesse: beim naechsten Anmelden fragt der Server nach einem
# Code, den er an niemanden schicken kann. Wer die App nicht auch eingerichtet
# hat, kommt dann nie wieder hinein - ausgesperrt vom eigenen Zugang.
print("\nAdresse weg, Mailweg an: niemand sperrt sich damit aus")
MZ.post("/zwei-schritte", json={"was": "aus"}, headers={"X-Notizmappe": "1"})
a = MZ.post("/profil/email", json={"email": ""}, headers={"X-Notizmappe": "1"})
pruefe("Die Adresse lässt sich nicht einfach entfernen",
       a.status_code == 400 and "abschalten" in a.json().get("fehler", ""), a.text)
pruefe("und sie steht noch da", server.nutzer.email_von("mailzwei") == "mailzwei@example.de")
pruefe("Eine andere Adresse geht dagegen",
       MZ.post("/profil/email", json={"email": "neu@example.de"},
               headers={"X-Notizmappe": "1"}).status_code == 200)
# Und wer schon in der Falle sitzt (Adresse von Hand aus der Datei), kommt
# wieder hinein: ohne Adresse zaehlt der Mailweg nicht als zweiter Schritt.
_d = server.nutzer._lesen()
_d["benutzer"]["mailzwei"]["email"] = ""
_d["benutzer"]["mailzwei"]["zweimail"] = {"an": True}
server.nutzer._schreiben(_d)
pruefe("Ein Zugang ohne Adresse zählt den Mailweg nicht",
       server.nutzer.zwei_schritte_stand("mailzwei")["mail"] is False
       and server.nutzer.zweiter_schritt_noetig("mailzwei") is False,
       server.nutzer.zwei_schritte_stand("mailzwei"))
pruefe("und kommt mit dem Passwort wieder hinein",
       TestClient(server.app, follow_redirects=False).post(
           "/anmelden", data={"name": "mailzwei", "passwort": "mailpasswort1"}
       ).headers.get("location") == "/")
server.nutzer.email_setzen("mailzwei", "mailzwei@example.de")
MZ.post("/zwei-schritte", json={"was": "mail", "an": True}, headers={"X-Notizmappe": "1"})

# Abschalten: der Mailweg geht eigens aus, und dann genuegt wieder das Passwort.
MZ.post("/zwei-schritte", json={"was": "aus"}, headers={"X-Notizmappe": "1"})
MZ.post("/zwei-schritte", json={"was": "mail", "an": False}, headers={"X-Notizmappe": "1"})
pruefe("Beides aus - und das Passwort genügt wieder",
       TestClient(server.app, follow_redirects=False).post(
           "/anmelden", data={"name": "mailzwei", "passwort": "mailpasswort1"}
       ).headers.get("location") == "/")
pruefe("Einschalten für jemand anderen geht auch hier nicht",
       k.post("/zwei-schritte", json={"was": "mail", "an": True, "benutzer": "mailzwei"},
              headers={"X-Notizmappe": "1"}).status_code == 403)

# Ein eigener Kopf laesst sich von einer fremden Seite nicht mitschicken. Die
# Bruecke prueft das laengst - die Routen, an denen die Zugangsdaten fuer Mail
# und NAS haengen, taten es nicht.
print("\nEigener Aufruf")
for weg, rumpf in (("/post", {"an": False}),
                   ("/ablage", {"art": "lokal"}),
                   ("/ablage/pruefen", {"pfad": "/tmp"}),
                   ("/post/probe", {}),
                   ("/aussehen", {"thema": "hell"}),
                   ("/profil/email", {"email": ""}),
                   ("/profil/meldung", {"art": "aus"}),
                   ("/profil/passwort", {"alt": "x", "neu": "y"}),
                   ("/aktualisieren", {}),
                   ("/aktualisieren/zurueck", {})):
    a = k.post(weg, json=rumpf)
    pruefe(f"{weg} will den eigenen Kopf sehen", a.status_code == 400, a.status_code)

# Was eingesetzt wird, darf nicht noch einmal durchsucht werden: sonst fuellt
# sich ein Wert, der wie ein Platzhalter aussieht, mit dem naechsten Wert.
print("\nVorlagen")
a = TestClient(server.app, follow_redirects=False).get(
    "/anmelden?fehler=" + urllib.parse.quote("{{fassung}} und {{fehler}}"))
pruefe("Ein Wert, der wie ein Platzhalter aussieht, bleibt stehen",
       "{{fassung}} und {{fehler}}" in a.text, a.text[-400:])
# Der Platzhalter in der Vorlage selbst ist gefuellt - nur der aus dem Wert
# steht noch da, als Text.
pruefe("Die echten Platzhalter sind trotzdem gefüllt",
       "Notizmappe {{fassung}}" not in a.text
       and a.text.count("{{fassung}}") == 1,
       [z for z in a.text.splitlines() if "{{" in z])

# --- Woher eine Anfrage kommt ------------------------------------------------
#
# Die Bremse zaehlt je Herkunft und Name. Laesst sich die Herkunft mit einer
# Kopfzeile faelschen, zaehlt sie nichts: jeder Versuch sieht nach einem
# anderen Rechner aus. Geprueft wird gegen uvicorns eigene Vertrauensliste -
# die entscheidet das im Betrieb.
print("\nWoher die Anfrage kommt")
import start as _start                                           # noqa: E402
from uvicorn.middleware.proxy_headers import _TrustedHosts       # noqa: E402

pruefe("Vertraut wird nicht mehr jedem", "*" not in _start.proxy_liste())
vertrauen = _TrustedHosts(_start.proxy_liste())
pruefe("Der eigene Proxy im privaten Netz zaehlt als Proxy",
       "172.18.0.1" in vertrauen and "127.0.0.1" in vertrauen)
pruefe("Ein Rechner aus dem Netz nicht", "203.0.113.7" not in vertrauen)
# So sieht der Kopf aus, wenn jemand eine Adresse erfindet und der eigene
# Proxy seine echte dahinterhaengt.
echt, _ = vertrauen.get_trusted_client_address("1.2.3.4, 203.0.113.7")
pruefe("Hinter dem Proxy gilt die echte Adresse, nicht die erfundene",
       echt == "203.0.113.7", echt)
offen = _TrustedHosts("*")
pruefe("Mit '*' galt dagegen die erfundene - genau das war der Fehler",
       offen.get_trusted_client_address("1.2.3.4, 203.0.113.7")[0] == "1.2.3.4")
import os as _os                                                 # noqa: E402
_os.environ["NOTIZMAPPE_PROXY"] = "10.1.2.3"
pruefe("Wer seinen Proxy woanders stehen hat, kann es sagen",
       _start.proxy_liste() == "10.1.2.3")
_os.environ.pop("NOTIZMAPPE_PROXY")

# --- Einladungen -------------------------------------------------------------
#
# Der Link ist das Geheimnis. Also: jedes Mal ein anderer, nur kurz gueltig,
# genau einmal einloesbar - und was danach noch damit versucht wird, darf
# nichts bewirken.
print("\nEinladungen")
a = verwalte(k, "/verwaltung/einladung", {"rolle": "Benutzer", "minuten": 5})
pruefe("Verwalter bekommt einen Link", a.status_code == 200 and "/einladung/" in a.json().get("link", ""),
       a.text[:120])
erste = a.json()
zweite = verwalte(k, "/verwaltung/einladung", {"rolle": "Benutzer"}).json()
pruefe("Jeder Link ist ein anderer", erste["marke"] != zweite["marke"])
pruefe("Und lang genug, um nicht geraten zu werden", len(erste["marke"]) >= 30, len(erste["marke"]))
pruefe("Wer nichts verwalten darf, bekommt keinen",
       verwalte(gast2, "/verwaltung/einladung", {"rolle": "Verwalter"}).status_code == 403)

# Die Adresse im Link kommt aus den Einstellungen, nicht aus dem Host-Kopf:
# sonst laesst sich ein Einladungslink auf einen fremden Rechner zeigen, und
# wer ihn oeffnet, legt dort Name und Passwort an.
server.post.setzen(an=True, server="mail.example.de", port=587, sicherheit="starttls",
                   benutzer="u", passwort="p", absender="n@example.de",
                   stelle="https://notizen.example.de")
mit_stelle = verwalte(k, "/verwaltung/einladung", {"rolle": "Benutzer"}).json()
pruefe("Der Link nimmt die eingestellte Adresse",
       mit_stelle.get("link", "").startswith("https://notizen.example.de/einladung/"),
       mit_stelle.get("link"))
gefaelscht = k.post("/verwaltung/einladung", json={"rolle": "Benutzer"},
                    headers={"X-Notizmappe": "1", "Host": "boeser-rechner.example"})
pruefe("Auch wenn der Host-Kopf etwas anderes behauptet",
       gefaelscht.json().get("link", "").startswith("https://notizen.example.de/"),
       gefaelscht.json().get("link"))
server.post.setzen(an=False, server="", port=587, sicherheit="starttls", benutzer="",
                   passwort="", absender="", stelle="")

anonym3 = TestClient(server.app, follow_redirects=False)
seite = anonym3.get(f"/einladung/{erste['marke']}")
pruefe("Die Seite kommt ohne Anmeldung", seite.status_code == 200 and "Zugang anlegen" in seite.text)
pruefe("Ein erfundener Link bringt nichts",
       anonym3.get("/einladung/ausgedacht").status_code == 410)

a = anonym3.post(f"/einladung/{erste['marke']}",
                 data={"name": "neuling", "passwort": "kurz", "passwort2": "kurz"})
pruefe("Zu kurzes Passwort wird abgelehnt",
       "fehler=" in a.headers.get("location", "")
       and all(b["name"] != "neuling" for b in server.nutzer.liste()))
pruefe("Und die Einladung ist dabei NICHT verbraucht",
       server.nutzer.einladung_lesen(erste["marke"]) is not None)

a = anonym3.post(f"/einladung/{erste['marke']}",
                 data={"name": "neuling", "passwort": "neulingpw1", "passwort2": "neulingpw1"})
pruefe("Mit richtigen Angaben entsteht der Zugang",
       a.headers.get("location") == "/" and any(b["name"] == "neuling" for b in server.nutzer.liste()))
pruefe("Mit der vorgesehenen Rolle",
       [b["rolle"] for b in server.nutzer.liste() if b["name"] == "neuling"] == ["Benutzer"])
pruefe("Und man ist gleich angemeldet", anonym3.get("/").status_code == 200)
pruefe("Derselbe Link geht kein zweites Mal",
       anonym3.get(f"/einladung/{erste['marke']}").status_code == 410)

# Ablauf: die Zeit vorstellen statt zu warten
server.nutzer.einladung_anlegen("lucy", "Benutzer", minuten=5)
alle = server.nutzer.einladungen()
abgelaufen = alle[-1]["marke"]
daten = server.nutzer._lesen()
daten["einladungen"][abgelaufen]["bis"] = time.time() - 1
server.nutzer._schreiben(daten)
pruefe("Nach Ablauf gilt der Link nicht mehr",
       anonym3.get(f"/einladung/{abgelaufen}").status_code == 410)
pruefe("Und er verschwindet aus der Liste",
       all(e["marke"] != abgelaufen for e in server.nutzer.einladungen()))

# Einladung in ein Projekt
verwalte(k, "/verwaltung/projekt", {"was": "anlegen", "name": "Einladungsprojekt"})
ein = verwalte(k, "/verwaltung/einladung",
               {"rolle": "Benutzer", "projekt": "Einladungsprojekt", "recht": "lesen"}).json()
anonym4 = TestClient(server.app, follow_redirects=False)
anonym4.post(f"/einladung/{ein['marke']}",
             data={"name": "gastimprojekt", "passwort": "projektpw12", "passwort2": "projektpw12"})
pruefe("Eingeladene landen gleich im Projekt",
       server.nutzer.projekt_recht("gastimprojekt", "Einladungsprojekt") == "lesen",
       server.nutzer.projekte_von("gastimprojekt"))

# --- Projekte: geteilte Bereiche ---------------------------------------------
#
# Rollen sagen, *was* jemand darf - Projekte, *wo*. Beides muss zusammen
# greifen, und zwar immer das Schwaechere von beidem.
print("\nProjekte")
server.nutzer.anlegen("mod", "modpasswort1", rolle="Verwalter")
server.nutzer.anlegen("anna", "annapasswort1", rolle="Benutzer")
server.nutzer.anlegen("zuschauer", "zuschauerpw1", rolle="Gast")
M = TestClient(server.app, follow_redirects=False)
M.post("/anmelden", data={"name": "mod", "passwort": "modpasswort1"})
A = TestClient(server.app, follow_redirects=False)
A.post("/anmelden", data={"name": "anna", "passwort": "annapasswort1"})
Z = TestClient(server.app, follow_redirects=False)
Z.post("/anmelden", data={"name": "zuschauer", "passwort": "zuschauerpw1"})


def verw(klient, weg, rumpf):
    return klient.post(weg, json=rumpf, headers={"X-Notizmappe": "1"})


pruefe("Ein Verwalter darf Projekte anlegen",
       verw(M, "/verwaltung/projekt", {"was": "anlegen", "name": "Hausbau"}).status_code == 200)
pruefe("Ein Benutzer darf das nicht",
       verw(A, "/verwaltung/projekt", {"was": "anlegen", "name": "Heimlich"}).status_code == 403)
verw(M, "/verwaltung/projekt", {"was": "mitglied", "projekt": "Hausbau",
                                "benutzer": "anna", "recht": "schreiben"})
verw(M, "/verwaltung/projekt", {"was": "mitglied", "projekt": "Hausbau",
                                "benutzer": "zuschauer", "recht": "verwalten"})
pruefe("Anna sieht ihr Projekt",
       A.get("/bereiche").json()["projekte"] == [{"name": "Hausbau", "recht": "schreiben"}],
       A.get("/bereiche").json())

ruf(A, "notizbuch_anlegen", "Ganz privat")
A.post("/bereich", json={"bereich": "Hausbau"}, headers={"X-Notizmappe": "1"})
lage, _ = ruf(A, "notizbuch_anlegen", "Grundriss")
pruefe("Im Projekt darf sie schreiben", lage == 200 and "fehler" not in _, _)
pruefe("Aber nicht loeschen - ihr Projektrecht ist nur schreiben",
       ruf(A, "loeschen", "notizbuch", ["Grundriss"])[0] == 403)
pruefe("Der Serverpfad steht nicht in der Antwort",
       "/daten" not in str(ruf(A, "baum")[1]) and "tmp" not in str(ruf(A, "baum")[1].get("ordner", "")),
       ruf(A, "baum")[1])

Z.post("/bereich", json={"bereich": "Hausbau"}, headers={"X-Notizmappe": "1"})
pruefe("Der Gast sieht das Projekt",
       any(b["name"] == "Grundriss" for b in ruf(Z, "baum")[1].get("notizbuecher", [])))
pruefe("Darf dort nichts schreiben, obwohl er im Projekt verwalten hat - "
       "seine Rolle ist schwächer", ruf(Z, "notizbuch_anlegen", "Vom Gast")[0] == 403)

pruefe("In ein fremdes Projekt kommt auch der Verwalter nicht",
       k.post("/bereich", json={"bereich": "Hausbau"},
              headers={"X-Notizmappe": "1"}).status_code == 400)
pruefe("Und Annas private Notizen sieht er auch nicht",
       all(b["name"] != "Ganz privat" for b in ruf(k, "baum")[1].get("notizbuecher", [])))

A.post("/bereich", json={"bereich": ""}, headers={"X-Notizmappe": "1"})
pruefe("Anna kommt zu ihren eigenen Notizen zurück",
       any(b["name"] == "Ganz privat" for b in ruf(A, "baum")[1].get("notizbuecher", [])))
pruefe("Ein erfundenes Projekt lässt sich nicht wählen",
       A.post("/bereich", json={"bereich": "Gibtsnicht"},
              headers={"X-Notizmappe": "1"}).status_code == 400)
# Der Zuschauer hat im Projekt auch "verwalten" - also erst herunterstufen,
# sonst ist "mod" gar nicht der letzte.
pruefe("Solange es zwei Projektverwalter gibt, darf einer gehen",
       verw(M, "/verwaltung/projekt", {"was": "mitglied-raus", "projekt": "Hausbau",
                                       "benutzer": "mod"}).status_code == 200)
pruefe("Den letzten aber nicht",
       verw(Z, "/verwaltung/projekt", {"was": "mitglied-raus", "projekt": "Hausbau",
                                       "benutzer": "zuschauer"}).status_code == 400)
pruefe("Ein Projektverwalter darf Mitglieder setzen, auch ohne das Recht „Projekte\"",
       verw(Z, "/verwaltung/projekt", {"was": "mitglied", "projekt": "Hausbau",
                                       "benutzer": "anna", "recht": "verwalten"}).status_code == 200)

# --- Eine verschluesselte Mappe ---------------------------------------------
print("\nVerschlüsselte Mappe (Sperre vom Desktop)")
sys.path.insert(0, str(DESKTOP / "app"))
import tresor                                               # noqa: E402

tresor.einrichten(DATEN / "notizen/gast", "nurfuerdiesentest")
tresor.sperren()
lage, antwort = ruf(g, "baum")
pruefe("Der Server sagt, dass die Mappe verschlüsselt ist",
       lage == 200 and "verschlüsselt" in antwort.get("fehler", ""), antwort)
pruefe("Und schickt kein \"art\": \"zu\" - das liesse die Seite endlos neu laden",
       antwort.get("art") is None, antwort)
(DATEN / "notizen/gast/.tresor.json").unlink()

# --- Die Seite selbst --------------------------------------------------------
print("\nOberfläche")
a = k.get("/")
pruefe("Die Mappe kommt", a.status_code == 200)
pruefe("shim.js wird vor mappe.js geladen",
       a.text.index("shim.js") < a.text.index('src="mappe.js"'))
roh = (DESKTOP / "app/oberflaeche/index.html").read_text(encoding="utf-8")
pruefe("Sonst ist es dieselbe index.html",
       a.text.replace('<script src="shim.js"></script>\n', "") == roh)

# --- Passwort vergessen: keine Auskunft ueber Zugaenge -----------------------
#
# Das ist der einzige Weg in einen Zugang hinein, der ohne Passwort auskommt.
# Was er auf keinen Fall sein darf: eine Auskunft darueber, welche Namen es
# gibt. Deshalb muss die Antwort fuer einen echten und einen erfundenen Namen
# ununterscheidbar sein - gleicher Status, gleiches Ziel.
anon = TestClient(server.app)
a = anon.get("/passwort-vergessen")
pruefe("die Seite 'Passwort vergessen' kommt", a.status_code == 200)
pruefe("ohne eingerichteten Versand sagt sie das",
       "kein Mailversand" in a.text, a.text[-400:])

server.post.setzen(an=True, server="mail.example.de", port=587, sicherheit="starttls",
                   benutzer="", passwort="geheim", absender="notiz@example.de",
                   stelle="https://notizen.example.de")
verschickt = []
server.post.senden = lambda an_, betreff, text: verschickt.append(an_)
server.nutzer.email_setzen("lucy", "lucy@example.de")

echt = anon.post("/passwort-vergessen", data={"wer": "lucy"}, follow_redirects=False)
erfunden = anon.post("/passwort-vergessen", data={"wer": "gibtsnicht"}, follow_redirects=False)
pruefe("echter und erfundener Name sehen gleich aus",
       echt.status_code == erfunden.status_code
       and echt.headers.get("location") == erfunden.headers.get("location"),
       f"{echt.status_code} {echt.headers.get('location')} / "
       f"{erfunden.status_code} {erfunden.headers.get('location')}")
pruefe("nur fuer den echten Zugang geht etwas raus",
       verschickt == ["lucy@example.de"], str(verschickt))

# Gleiche Antwort reicht nicht - sie muss auch gleich schnell kommen. Vorher
# wartete die Antwort auf das Gespraech mit dem Mailserver: ein Name mit
# hinterlegter Adresse dauerte Sekunden, ein erfundener kam sofort zurueck.
# Damit war die Seite ueber die Uhr doch eine Auskunft.
#
# Der Testklient laesst Nachlaeufe vor der Antwort durchlaufen, die Uhr sagt
# hier also nichts. Darum direkt an der Route: kommt die Antwort mit einem
# Nachlauf heraus, und ist zu diesem Zeitpunkt noch nichts verschickt?
import asyncio                                                   # noqa: E402
from starlette.requests import Request                           # noqa: E402

verschickt.clear()
lage = {"type": "http", "method": "POST", "path": "/passwort-vergessen",
        "headers": [], "query_string": b"", "client": ("203.0.113.9", 4711)}
antwort = asyncio.run(server.vergessen(Request(lage), wer="lucy"))
pruefe("die Antwort bringt einen Nachlauf mit", antwort.background is not None)
pruefe("und bis dahin ist noch nichts verschickt", verschickt == [], str(verschickt))
if antwort.background is not None:
    asyncio.run(antwort.background())
pruefe("erst der Nachlauf schickt die Mail",
       verschickt == ["lucy@example.de"], str(verschickt))
# Und fuer einen erfundenen Namen gibt es gar keinen Nachlauf - sonst waere
# allein dessen Dasein die Auskunft.
ohne = asyncio.run(server.vergessen(Request({**lage, "client": ("203.0.113.10", 1)}),
                                    wer="gibtsnicht"))
pruefe("fuer einen erfundenen Namen gibt es nichts zu schicken",
       ohne.background is None and ohne.status_code == antwort.status_code)

a = anon.get("/neues-passwort?marke=" + "x" * 40)
pruefe("eine erfundene Marke fuehrt zu keinem Formular",
       a.status_code == 200 and "gilt nicht mehr" in a.text)
a = anon.post("/neues-passwort", data={"marke": "zu-kurz", "passwort": "neues1234",
                                       "passwort2": "neues1234"},
              follow_redirects=False)
pruefe("eine unsinnige Marke landet wieder bei der Anmeldung",
       a.status_code == 303 and a.headers.get("location", "").startswith("/anmelden"))

# Die Mail-Einstellungen gehoeren dem Server, nicht dem einzelnen Zugang.
pruefe("ohne Anmeldung keine Mail-Einstellungen", anon.get("/post").status_code == 403)
pruefe("ein Gast sieht die Mail-Einstellungen nicht", g.get("/post").status_code == 403)
pruefe("ein Gast kann sie auch nicht setzen",
       g.post("/post", json={"an": False}, headers={"X-Notizmappe": "1"}).status_code == 403)
pruefe("der Verwalter sieht sie", k.get("/post").status_code == 200)
pruefe("das Passwort steht nicht in der Antwort", "passwort\"" not in k.get("/post").text,
       k.get("/post").text)

# Die eigene Adresse darf jeder selbst setzen - und nur die eigene.
a = g.post("/profil/email", json={"email": "gast@example.de"}, headers={"X-Notizmappe": "1"})
pruefe("jeder darf seine eigene Adresse eintragen", a.status_code == 200)
pruefe("und sie steht danach im Profil",
       g.get("/profil").json().get("email") == "gast@example.de")

# --- Nachricht bei Anmeldeversuchen -----------------------------------------
#
# Verschickt wird als Nachlauf, erst wenn die Antwort draussen ist. Sonst
# dauert ein Fehlversuch an einem echten Zugang laenger als an einem
# erfundenen Namen - und die Anmeldeseite waere ueber die Zeit wieder eine
# Auskunft darueber, welche Zugaenge es gibt.
verschickt.clear()
anon.post("/anmelden", data={"name": "lucy", "passwort": "ganzfalsch123"},
          follow_redirects=False)
pruefe("ein Fehlversuch meldet sich beim Zugang",
       verschickt == ["lucy@example.de"], str(verschickt))

verschickt.clear()
anon.post("/anmelden", data={"name": "lucy", "passwort": "nochmalfalsch"},
          follow_redirects=False)
pruefe("der naechste Versuch gleich danach meldet sich nicht noch einmal",
       verschickt == [], str(verschickt))

verschickt.clear()
anon.post("/anmelden", data={"name": "gibtsnichtmehr", "passwort": "egal12345"},
          follow_redirects=False)
pruefe("ein erfundener Name schickt nichts", verschickt == [], str(verschickt))

# --- Nummerierte Listen behalten ihre Art ------------------------------------
#
# Der Reiniger kennt an <ol> und <ul> genau ein Attribut: data-art, mit
# fester Werteliste. Frueher brachte web/listen.py ihm das zur Laufzeit bei;
# seit die Fensterfassung die Listen selbst kann, steht es dort. Geprueft
# wird am echten Reiniger - wird er einmal umgebaut, faellt das hier auf.
print("\nNummerierte Listen")
import reinigen as _rein                                           # noqa: E402

pruefe("die Art der Nummer bleibt stehen",
       _rein.html('<ol data-art="1)"><li>eins</li></ol>')
       == '<ol data-art="1)"><li>eins</li></ol>',
       _rein.html('<ol data-art="1)"><li>eins</li></ol>'))
pruefe("ein erfundener Wert faellt heraus",
       _rein.html('<ol data-art="boese"><li>eins</li></ol>')
       == '<ol><li>eins</li></ol>',
       _rein.html('<ol data-art="boese"><li>eins</li></ol>'))
pruefe("und ein Anfuehrungszeichen darin erst recht",
       '"' not in _rein.html('<ol data-art=\'1." onmouseover="x\'><li>a</li></ol>'),
       _rein.html('<ol data-art=\'1." onmouseover="x\'><li>a</li></ol>'))
pruefe("bei der Aufzaehlung ist der Wert das Zeichen",
       _rein.html('<ul data-art="\u25cf"><li>eins</li></ul>')
       == '<ul data-art="\u25cf"><li>eins</li></ul>',
       _rein.html('<ul data-art="\u25cf"><li>eins</li></ul>'))
pruefe("ein erfundenes Zeichen faellt heraus",
       _rein.html('<ul data-art="X"><li>eins</li></ul>') == '<ul><li>eins</li></ul>',
       _rein.html('<ul data-art="X"><li>eins</li></ul>'))
pruefe("und eine Nummernart gilt an der Aufzaehlung nicht",
       _rein.html('<ul data-art="1)"><li>eins</li></ul>') == '<ul><li>eins</li></ul>',
       _rein.html('<ul data-art="1)"><li>eins</li></ul>'))
pruefe("an anderen Elementen gilt es nicht",
       _rein.html('<p data-art="1)">text</p>') == '<p>text</p>',
       _rein.html('<p data-art="1)">text</p>'))
pruefe("style und class bleiben draussen",
       _rein.html('<ol style="x" class="y"><li>a</li></ol>') == '<ol><li>a</li></ol>',
       _rein.html('<ol style="x" class="y"><li>a</li></ol>'))
# Dieselbe Liste steht in der Oberflaeche - stehen dort Arten, die der
# Reiniger nicht kennt, waeren sie nach dem ersten Speichern weg. Beides
# liegt jetzt im Desktop-Repo; geprueft wird gegen die geholte Fassung.
_mappe = (DESKTOP / "app/oberflaeche/mappe.js").read_text(encoding="utf-8")
_rein = (DESKTOP / "app/reinigen.py").read_text(encoding="utf-8")


def _menge(text, muster):
    t = _re.search(muster, text, _re.S)
    return set(_re.findall(r"'([^']+)'", t.group(1))) if t else set()


_arten = _menge(_mappe, r"const FL_NUMMERN = \[(.*?)\];")
_erlaubt = _menge(_rein, r"LISTENARTEN = \{(.*?)\}")
pruefe("Oberflaeche und Reiniger kennen dieselben Arten",
       _arten and _arten == _erlaubt, (sorted(_arten), sorted(_erlaubt)))
_zeichen = _menge(_mappe, r"const FL_ZEICHEN = \[(.*?)\];")
_erlaubt2 = _menge(_rein, r"LISTENZEICHEN = \{(.*?)\}")
pruefe("und dieselben Aufzaehlungszeichen",
       _zeichen and _zeichen == _erlaubt2, (sorted(_zeichen), sorted(_erlaubt2)))

# --- Wie diese Mappe heisst --------------------------------------------------
#
# Wer zwei Installationen hat, sieht im Fenster sonst nur "Server:
# http://192.168.178.27:8112". Das sagt nichts.
print("\nDer Name der Mappe")
# Ohne Eintrag steht trotzdem etwas da: NOTIZMAPPE_NAME, sonst der Name des
# Rechners, sonst "Notizmappe". Leer waere die schlechteste Auskunft.
os.environ.pop("NOTIZMAPPE_NAME", None)
pruefe("ohne Eintrag steht trotzdem ein Name da",
       bool(k.get("/bereiche").json().get("mappe")), k.get("/bereiche").json())
pruefe("eingetragen ist aber nichts",
       k.get("/verwaltung").json().get("mappe") == "", k.get("/verwaltung").json().get("mappe"))
os.environ["NOTIZMAPPE_NAME"] = "Aus der Umgebung"
pruefe("NOTIZMAPPE_NAME sticht den Rechnernamen",
       k.get("/bereiche").json()["mappe"] == "Aus der Umgebung")
pruefe("und steht auch in der Leiste",
       ruf(k, "einstellungen")[1].get("ordner", "").startswith("Aus der Umgebung:"),
       ruf(k, "einstellungen")[1].get("ordner"))

_a = k.post("/verwaltung/mappe", json={"name": "  Keller   oben  "},
            headers={"X-Notizmappe": "1"})
pruefe("der Verwalter darf einen Namen setzen",
       _a.status_code == 200 and _a.json().get("mappe") == "Keller oben", _a.text)
pruefe("er steht in /bereiche", k.get("/bereiche").json().get("mappe") == "Keller oben")
pruefe("und in der Verwaltung", k.get("/verwaltung").json().get("mappe") == "Keller oben")
pruefe("in der Leiste steht jetzt der Name",
       ruf(k, "einstellungen")[1].get("ordner", "").startswith("Keller oben:"),
       ruf(k, "einstellungen")[1].get("ordner"))

_a = A.post("/verwaltung/mappe", json={"name": "Von Anna"},
            headers={"X-Notizmappe": "1"})
pruefe("eine Benutzerin darf das nicht",
       _a.status_code == 403 and k.get("/bereiche").json()["mappe"] == "Keller oben", _a.status_code)
pruefe("ohne den eigenen Kopf geht es auch nicht",
       k.post("/verwaltung/mappe", json={"name": "x"}).status_code == 400)

_a = k.post("/verwaltung/mappe", json={"name": "x" * 90}, headers={"X-Notizmappe": "1"})
pruefe("ein langer Name wird gekuerzt statt abgelehnt",
       _a.status_code == 200 and len(_a.json()["mappe"]) == 40, _a.text)
k.post("/verwaltung/mappe", json={"name": ""}, headers={"X-Notizmappe": "1"})
pruefe("und wegnehmen faellt auf den Standard zurueck, nicht auf nichts",
       k.get("/verwaltung").json()["mappe"] == ""
       and k.get("/bereiche").json()["mappe"] == "Aus der Umgebung",
       (k.get("/verwaltung").json()["mappe"], k.get("/bereiche").json()["mappe"]))
pruefe("die Verwaltung sagt auch, was gerade gilt",
       k.get("/verwaltung").json().get("mappe_jetzt") == "Aus der Umgebung",
       k.get("/verwaltung").json().get("mappe_jetzt"))
os.environ.pop("NOTIZMAPPE_NAME", None)

# --- Kopfzeilen fuer das offene Netz -----------------------------------------
#
# Am eigenen Netz faellt nichts davon auf. Steht die Mappe im Netz, ist das
# die zweite Reihe hinter dem Reiniger - und der Hash im script-src ist die
# Stelle, die still kaputtgehen kann: stimmt er nicht, laedt der Browser das
# Skript in index.html nicht mehr, und niemand sieht warum.
print("\nSchutzkopfzeilen")
import base64 as _b64, hashlib as _hash                     # noqa: E402

_antwort = k.get("/anmelden")
_csp = _antwort.headers.get("content-security-policy", "")
pruefe("Jede Antwort bekommt eine CSP", bool(_csp), dict(_antwort.headers))
pruefe("Niemand darf die Mappe in einen Rahmen setzen",
       "frame-ancestors 'none'" in _csp and _antwort.headers.get("x-frame-options") == "DENY", _csp)
pruefe("Kein Raten am Dateityp, kein Verweis nach draussen",
       _antwort.headers.get("x-content-type-options") == "nosniff"
       and _antwort.headers.get("referrer-policy") == "no-referrer",
       dict(_antwort.headers))
pruefe("Skripte nur von hier - kein unsafe-inline",
       "unsafe-inline" not in _csp.split("script-src")[1].split(";")[0], _csp)

_index = (DESKTOP / "app/oberflaeche/index.html").read_text(encoding="utf-8")
_drin = _re.findall(r"<script(?![^>]*\ssrc=)[^>]*>(.*?)</script>", _index, _re.S)
pruefe("In index.html steht ein Inline-Skript", len(_drin) == 1, len(_drin))
for _stueck in _drin:
    _wert = _b64.b64encode(_hash.sha256(_stueck.encode("utf-8")).digest()).decode()
    pruefe("und sein Hash steht in der CSP", f"'sha256-{_wert}'" in _csp, _csp)

# Die Seite selbst muss es auch bekommen, nicht nur die Anmeldung.
_seite = k.get("/")
pruefe("Die Mappe selbst auch",
       "frame-ancestors 'none'" in _seite.headers.get("content-security-policy", ""),
       _seite.status_code)
pruefe("Stile duerfen zur Laufzeit gesetzt werden - sonst ist die Oberflaeche leer",
       "'unsafe-inline'" in _csp.split("style-src")[1].split(";")[0], _csp)
pruefe("Bilder aus der Notiz (data:, blob:) gehen durch",
       "data:" in _csp.split("img-src")[1].split(";")[0]
       and "blob:" in _csp.split("img-src")[1].split(";")[0], _csp)

print()
print("alles gruen" if not fehler else f"{len(fehler)} FEHLER:\n - " + "\n - ".join(fehler))
shutil.rmtree(DATEN, ignore_errors=True)
sys.exit(1 if fehler else 0)
