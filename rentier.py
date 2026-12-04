import json
import time
import asyncio
from machine import Pin, PWM

VERSION = 3

PIN_SERVO = 28
PIN_NASE = 22
PIN_PIEZO = 2
PIN_KNOPF = 14   # Modus-Knopf: naechster Modus
PIN_STEUER = 15  # Steuerknopf: kurz = stumm, lang = aus

LANG_MS = 1000   # so lange halten zum Ausschalten
LOS_MS = 60      # so lange muss ein Knopf offen sein, bis er als losgelassen gilt

# Vorgaben. "mech" aus programm.json ueberschreibt sie, danach kalibrierung.json.
MECH = {"min": -20, "max": 20, "mitte_us": 1500, "us_pro_grad": 10.5, "richtung": 1}

_servo = None
_nase = None
_piezo = None
_knopf = None
_steuer = None
_stumm = False
_modus = -1  # laufender Modus ab 0, -1 bedeutet Aus
_winkel = 0.0
_hell = 0.0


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
    # Stab auf einen Winkel stellen. 0 = senkrecht, Minus = links.
    global _winkel
    _winkel = _grenze(w)
    us = MECH["mitte_us"] + MECH["richtung"] * _winkel * MECH["us_pro_grad"]
    _servo.duty_ns(int(us * 1000))


def nase(p):
    # Helligkeit 0..1, quadratisch, damit das Blenden gleichmaessig aussieht.
    global _hell
    _hell = max(0, min(1, p))
    _nase.duty_u16(int(_hell * _hell * 65535))


def ton(hz):
    if _stumm:
        return
    _piezo.freq(int(hz))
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
        stelle(_winkel + a["w"])
    elif t == "glide":
        await _fahre(lambda: _winkel, stelle, _grenze(a["w"]), a["s"])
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
    try:
        with open("programm.json") as f:
            prog = json.load(f)
    except (OSError, ValueError):
        prog = {}
    prog.setdefault("modes", [])
    prog.setdefault("melodies", {})
    MECH.update(prog.get("mech", {}))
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
    stelle(0)
    nase(0)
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
            if _modus < 0:
                _servo.duty_u16(0)  # Aus: Servo loslassen
            else:
                stelle(_winkel)  # Servo wieder halten, Stab bleibt wo er war
            print("aus" if _modus < 0 else "modus %d" % (_modus + 1))
            laufend = _starte(prog, _modus)


def start():
    try:
        asyncio.run(_haupt())
    finally:
        if _piezo:
            still()
        asyncio.new_event_loop()
