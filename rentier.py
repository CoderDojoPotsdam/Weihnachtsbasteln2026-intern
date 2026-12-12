import json
import time
import asyncio
from machine import Pin, PWM

VERSION = 7

PIN_SERVO = 28
PIN_NASE = 22
PIN_PIEZO = 2
PIN_KNOPF = 14   # Modus-Knopf: naechster Modus
PIN_STEUER = 15  # Steuerknopf: kurz = stumm, lang = aus

LANG_MS = 1000   # so lange halten zum Ausschalten
LOS_MS = 60      # so lange muss ein Knopf offen sein, bis er als losgelassen gilt

# Letzte Servo-Stellung im Flash, damit der Stab nach dem Einschalten sanft
# von dort zur Mitte faehrt statt zu springen. Gespeichert wird, sobald der
# Stab RUHE_MS stillsteht, damit der Flash nicht bei jeder Bewegung schreibt.
STAND_DATEI = "stand.txt"  # Pulsbreite in Mikrosekunden
RUHE_MS = 500
ANLAUF_GRAD_S = 20         # mittlere Geschwindigkeit beim Anlauf, Grad pro Sekunde
ANLAUF_MAX_MS = 4000

# Vorgaben. "mech" aus programm.json ueberschreibt sie, danach kalibrierung.json.
# tempo: hoechstens so viele Grad pro Sekunde, beschl: Grad pro Sekunde^2 beim
# Anfahren und Bremsen. Beides schuetzt das Rentier vor ruckartigen Bewegungen.
MECH = {"min": -20, "max": 20, "mitte_us": 1500, "us_pro_grad": 10.5, "richtung": 1,
        "tempo": 60, "beschl": 240}

_servo = None
_nase = None
_piezo = None
_knopf = None
_steuer = None
_stumm = False
_summer = False  # True: aktiver Summer, bekommt nur kurze Pulse im Takt der Note
_puls_us = 150   # Pulslaenge fuer den Summer: laenger = lauter, kuerzer = sauberere Tonhoehe
_modus = -1  # laufender Modus ab 0, -1 bedeutet Aus
_winkel = 0.0  # wo der Stab gerade ist
_ziel = 0.0    # wohin er faehrt (setzen die Bloecke)
_v = 0.0       # aktuelle Geschwindigkeit in Grad pro Sekunde
_hell = 0.0
_us = 0.0          # aktuelle Pulsbreite am Servo, 0 = unbekannt
_us_seit = 0       # ticks_ms der letzten Aenderung
_us_gemerkt = 0.0  # was in STAND_DATEI steht


def _init():
    global _servo, _nase, _piezo, _knopf, _steuer
    _servo = PWM(Pin(PIN_SERVO))
    _servo.freq(50)
    _nase = PWM(Pin(PIN_NASE))
    _nase.freq(1000)
    _nase.duty_u16(0)
    _piezo = PWM(Pin(PIN_PIEZO))
    _piezo.freq(440)
    _piezo.duty_u16(0)
    _knopf = Pin(PIN_KNOPF, Pin.IN, Pin.PULL_UP)
    _steuer = Pin(PIN_STEUER, Pin.IN, Pin.PULL_UP)


def _grenze(w):
    return max(MECH["min"], min(MECH["max"], w))


def stelle(w):
    # Ziel fuer den Stab setzen. 0 = senkrecht, Minus = links. _stab() faehrt
    # dann mit begrenzter Geschwindigkeit hin, das Skript wartet nicht darauf.
    global _ziel
    _ziel = _grenze(w)


def _halte(w):
    # Stab sofort auf w festhalten, ohne Fahrt.
    global _winkel, _ziel, _v
    _winkel = _ziel = w
    _v = 0.0
    _puls(_us_von(w))


def _us_von(w):
    return MECH["mitte_us"] + MECH["richtung"] * w * MECH["us_pro_grad"]


async def _stab():
    # Faehrt den Stab alle 20 ms ein Stueck zum Ziel: sanft anfahren, hoechstens
    # MECH["tempo"], rechtzeitig bremsen.
    global _winkel, _v
    t = time.ticks_ms()
    while True:
        await asyncio.sleep_ms(20)
        jetzt = time.ticks_ms()
        dt = min(0.1, time.ticks_diff(jetzt, t) / 1000)
        t = jetzt
        d = _ziel - _winkel
        if d == 0 and _v == 0:
            continue
        a = MECH["beschl"] * dt
        # Hoechstes Tempo, aus dem der Stab mit Schritten von a bis zum Ziel
        # noch zum Stehen kommt.
        soll = min(MECH["tempo"], a * ((0.25 + 2 * abs(d) / (a * dt)) ** 0.5 - 0.5)) if a > 0 else 0
        if d < 0:
            soll = -soll
        _v += max(-a, min(a, soll - _v))
        schritt = _v * dt
        if (schritt > 0) == (d > 0) and abs(schritt) >= abs(d) or abs(d) < 0.05 and abs(_v) <= a:
            _winkel = _ziel
            _v = 0.0
        else:
            _winkel += schritt
        _puls(_us_von(_winkel))


def _puls(us):
    global _us, _us_seit
    if us != _us:
        _us = us
        _us_seit = time.ticks_ms()
    _servo.duty_ns(int(us * 1000))


def _lies_stand():
    try:
        with open(STAND_DATEI) as f:
            us = float(f.read())
        if 500 <= us <= 2500:
            return us
    except (OSError, ValueError):
        pass
    return None


def merke():
    # Aktuelle Stellung sofort in den Flash schreiben. Die Werkstatt ruft das vor
    # dem Uebertragen auf. Ein Stromausfall mitten im Schreiben laesst die alte
    # Datei stehen, das Dateisystem des Pico ist dagegen geschuetzt.
    global _us_gemerkt
    if _us <= 0 or abs(_us - _us_gemerkt) < 1:
        return
    try:
        with open(STAND_DATEI, "w") as f:
            f.write(str(int(_us)))
        _us_gemerkt = _us
    except OSError:
        pass


async def _merker():
    while True:
        await asyncio.sleep_ms(250)
        if abs(_us - _us_gemerkt) >= 10 and time.ticks_diff(time.ticks_ms(), _us_seit) >= RUHE_MS:
            merke()


async def _anlauf():
    # Beim Einschalten weich von der gemerkten Stellung zur Mitte fahren,
    # langsam anfahren und abbremsen, damit das Rentier nicht abfaellt.
    global _us_gemerkt
    start = _lies_stand()
    ziel = MECH["mitte_us"]
    if start is not None:
        _us_gemerkt = start
        ms = min(ANLAUF_MAX_MS, abs(ziel - start) / (ANLAUF_GRAD_S * MECH["us_pro_grad"]) * 1000)
        t0 = time.ticks_ms()
        while True:
            d = time.ticks_diff(time.ticks_ms(), t0)
            if d >= ms:
                break
            p = d / ms
            _puls(start + (ziel - start) * p * p * (3 - 2 * p))
            await asyncio.sleep_ms(20)
    _halte(0)


def nase(p):
    # Helligkeit 0..1, quadratisch, damit das Blenden gleichmaessig aussieht.
    global _hell
    _hell = max(0, min(1, p))
    _nase.duty_u16(int(_hell * _hell * 65535))


def ton(hz):
    if _stumm:
        return
    _piezo.freq(int(hz))
    if _summer:
        # Ein aktiver Summer hat seinen eigenen festen Ton. Kurze Pulse lassen ihn
        # nur knacken, und das Knacken im Takt der Note ergibt die Tonhoehe.
        _piezo.duty_ns(int(min(_puls_us * 1000, 5e8 / hz)))
    else:
        _piezo.duty_u16(32768)


def still():
    _piezo.duty_u16(0)


def stumm(an):
    # Stumm: Das Programm laeuft weiter, nur der Piezo bleibt still.
    global _stumm
    _stumm = an
    if an:
        still()


async def _bis(t0, ms):
    rest = int(ms) - time.ticks_diff(time.ticks_ms(), t0)
    if rest > 0:
        await asyncio.sleep_ms(rest)


async def _fahre(lese, setze, ziel, sek):
    start = lese()
    ms = int(sek * 1000)
    t0 = time.ticks_ms()
    while True:
        d = time.ticks_diff(time.ticks_ms(), t0)
        if d >= ms:
            break
        setze(start + (ziel - start) * d / ms)
        await asyncio.sleep_ms(20)
    setze(ziel)


async def _melodie(m):
    if not m:
        return
    noten = m["notes"]
    ms = 60000 / m["bpm"] / 4
    t0 = time.ticks_ms()
    for i in range(0, len(noten), 3):
        s = noten[i]
        l = noten[i + 1]
        await _bis(t0, s * ms)
        ton(440 * 2 ** ((noten[i + 2] - 69) / 12))
        try:
            await _bis(t0, (s + l) * ms - min(30, l * ms * 0.2))
        finally:
            still()
    await _bis(t0, m["len"] * ms)


async def _liste(bloecke, prog):
    for b in bloecke:
        await _block(b, prog)


async def _block(b, prog):
    t = b["t"]
    a = b.get("a", {})
    if t == "goto":
        stelle(a["w"])
    elif t == "move":
        stelle(_ziel + a["w"])
    elif t == "glide":
        await _fahre(lambda: _ziel, stelle, _grenze(a["w"]), a["s"])
    elif t == "led_on":
        nase(1)
    elif t == "led_off":
        nase(0)
    elif t == "led_set":
        nase(a["p"] / 100)
    elif t == "led_fade":
        await _fahre(lambda: _hell, nase, a["p"] / 100, a["s"])
    elif t == "play":
        await _melodie(prog["melodies"].get(a["m"]))
    elif t == "wait":
        await asyncio.sleep_ms(int(a["s"] * 1000))
    elif t == "repeat":
        for _ in range(int(a["n"])):
            await _liste(b["body"], prog)
            await asyncio.sleep_ms(20)
    elif t == "forever":
        while True:
            await _liste(b["body"], prog)
            await asyncio.sleep_ms(20)


async def _skript(bloecke, prog):
    try:
        await _liste(bloecke, prog)
    except Exception as e:
        print("Fehler im Skript:", e)


def _lade():
    global _summer, _puls_us
    try:
        with open("programm.json") as f:
            prog = json.load(f)
    except (OSError, ValueError):
        prog = {}
    prog.setdefault("modes", [])
    prog.setdefault("melodies", {})
    MECH.update(prog.get("mech", {}))
    _summer = bool(prog.get("summer", False))
    _puls_us = max(10, min(1000, prog.get("puls_us", 150)))
    try:
        with open("kalibrierung.json") as f:
            MECH.update(json.load(f))
    except (OSError, ValueError):
        pass
    return prog


def _starte(prog, nr):
    if nr < 0:
        return []
    return [asyncio.create_task(_skript(s, prog)) for s in prog["modes"][nr]]


class _Taste:
    # Entprellter Knopf nach Masse. lies() alle 10 ms aufrufen. Es meldet
    # "runter" beim Druecken, "lang" nach LANG_MS Halten, "kurz" beim Loslassen
    # eines kurzen Drucks. Prellen und Wackelkontakte bis LOS_MS zaehlen als
    # ein einziger Druck.
    def __init__(self, pin):
        self.pin = pin
        self.unten = False
        self.n = 0
        self.seit = 0
        self.los = 0
        self.lang = False

    def lies(self):
        tief = self.pin.value() == 0
        if not self.unten:
            self.n = self.n + 1 if tief else 0
            if self.n >= 2:
                self.unten = True
                self.n = 0
                self.seit = time.ticks_ms()
                self.lang = False
                return "runter"
        elif tief:
            self.n = 0
            if not self.lang and time.ticks_diff(time.ticks_ms(), self.seit) >= LANG_MS:
                self.lang = True
                return "lang"
        elif self.n == 0:
            self.n = 1
            self.los = time.ticks_ms()
        elif time.ticks_diff(time.ticks_ms(), self.los) >= LOS_MS:
            self.unten = False
            self.n = 0
            if not self.lang:
                return "kurz"
        return None


async def _haupt():
    global _modus
    _init()
    prog = _lade()
    nase(0)
    await _anlauf()
    asyncio.create_task(_stab())
    asyncio.create_task(_merker())
    anzahl = len(prog["modes"])
    if not anzahl:
        # Kein Programm: dreimal blinken.
        for _ in range(3):
            nase(1)
            await asyncio.sleep_ms(150)
            nase(0)
            await asyncio.sleep_ms(150)
    _modus = 0 if anzahl else -1
    laufend = _starte(prog, _modus)
    print("rentier", VERSION, "bereit")
    knopf = _Taste(_knopf)
    steuer = _Taste(_steuer)
    while True:
        await asyncio.sleep_ms(10)
        ziel = None
        # Modus-Knopf: naechster Modus, nach dem letzten Aus.
        if knopf.lies() == "runter":
            ziel = _modus + 1
            if ziel >= anzahl:
                ziel = -1
        # Steuerknopf: kurz druecken = stumm an/aus, lange halten = Aus.
        # Im Aus schaltet kurzes Druecken wieder ein (Modus 1).
        was = steuer.lies()
        if was == "lang" and _modus >= 0:
            ziel = -1
        elif was == "kurz":
            if _modus >= 0:
                stumm(not _stumm)
                print("stumm" if _stumm else "laut")
            elif anzahl:
                ziel = 0
        if ziel is not None and ziel != _modus:
            for t in laufend:
                t.cancel()
            await asyncio.sleep_ms(20)
            still()
            nase(0)
            if _modus < 0:
                stumm(False)  # Einschalten: Ton ist wieder an
            _modus = ziel
            _halte(_winkel)  # Fahrt beenden, Stab bleibt wo er war
            if _modus < 0:
                _servo.duty_u16(0)  # Aus: Servo loslassen
            print("aus" if _modus < 0 else "modus %d" % (_modus + 1))
            laufend = _starte(prog, _modus)


def start():
    try:
        asyncio.run(_haupt())
    finally:
        if _piezo:
            still()
        asyncio.new_event_loop()
