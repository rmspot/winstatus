#!/usr/bin/env python3
"""winstatus-service: agente di SISTEMA (sessione 0) sempre attivo.

Riporta coperchio, schermo e alimentazione dall'avvio di Windows, anche
quando nessun utente ha ancora fatto l'accesso. Completa winstatus_agent.py
(l'agente di sessione, porta 8451) che rileva input solo nella sessione
interattiva. Il client check_status.py unisce le due fonti.

Installato da install_task.py come attività SYSTEM con trigger al boot.
"""

import argparse
import ctypes
import html
import json
import os
import socket
import sys
import threading
import time
import traceback
import urllib.parse
import urllib.request

import winstatus_history as winhist
from ctypes import wintypes
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LID_GUID = "{BA3E0F4D-B817-4094-A2D1-D56379E6A0F3}"          # GUID_LIDSWITCH_STATE_CHANGE
DISPLAY_GUID = "{6FE69556-704A-47A0-8F24-C28D936FDA47}"       # GUID_CONSOLE_DISPLAY_STATE
MONITOR_GUID = "{02731015-4510-4526-99E6-E5A17EBD1AEA}"       # GUID_MONITOR_POWER_ON (globale, sessione 0)

RESUME_SETTLE_S = 10.0  # finestra di assestamento post-riprendi per eventi stale
AGENT_PORT = 8451       # porta dell'agente di sessione (query locale per HTML/JSON completi)

VERSION = "2.8"  # visibile in JSON e HTML: serve a verificare la versione deployata

LAST_SESSION_USER = None  # per loggare i cambi utente

LOG_MAX_LINES = 300


def log(message):
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        path = os.path.join(STATE_DIR, "service.log")
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                lines = fh.readlines()[-LOG_MAX_LINES:]
        except OSError:
            lines = []
        lines.append(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {message}\n")
        with open(path, "w", encoding="utf-8") as fh:
            fh.writelines(lines[-LOG_MAX_LINES:])
    except OSError:
        pass

WM_POWERBROADCAST = 0x0218
PBT_POWERSETTINGCHANGE = 0x8013
PBT_APMSUSPEND = 0x0004          # sistema in sospensione
PBT_APMRESUMESUSPEND = 0x0007    # ripresa automatica
PBT_APMRESUMEAUTOMATIC = 0x0012  # ripresa effettiva


DISCOVERY_PORT = 8451
DISCOVERY_PING = b"WINSTATUS_DISCOVER_V1"
HTTP_PORT = 8450
STATE_DIR = os.path.join(os.environ.get("PROGRAMDATA", r"C:\ProgramData"), "winstatus-agent")


def utcnow():
    return datetime.now(timezone.utc).isoformat()


class State:
    def __init__(self):
        self.lock = threading.Lock()
        self.lid_closed = None
        self.lid_updated = None
        self.display_state = None  # "on" | "off" | "dim"
        self.display_updated = None
        self.console_state = None  # da GUID_CONSOLE_DISPLAY_STATE (sessione interattiva)
        self.monitor_state = None  # da GUID_MONITOR_POWER_ON (globale, sessione 0)
        self.settle = None        # eventi trattenuti durante l'assestamento post-riprendi
        self.settle_until = 0.0   # scadenza (time.monotonic) della finestra di assestamento
        self._load()

    def _load(self):
        path = os.path.join(STATE_DIR, "service_state.json")
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            with self.lock:
                self.lid_closed = data.get("lid_closed")
                self.lid_updated = data.get("lid_updated")
                self.display_state = data.get("display_state")
                self.display_updated = data.get("display_updated")
        except (OSError, ValueError):
            pass

    def _save(self):
        try:
            os.makedirs(STATE_DIR, exist_ok=True)
            with self.lock:
                data = {
                    "lid_closed": self.lid_closed,
                    "lid_updated": self.lid_updated,
                    "display_state": self.display_state,
                    "display_updated": self.display_updated,
                }
            with open(os.path.join(STATE_DIR, "service_state.json"), "w", encoding="utf-8") as fh:
                json.dump(data, fh)
        except OSError:
            pass

    def begin_resume_settle(self):
        """Ripresa dal sospendi: invalida coperchio/schermo e apre una finestra
        di assestamento (RESUME_SETTLE_S). Gli eventi che arrivano in questa
        finestra sono spesso stale e in disordine (es. 'chiuso' dopo la
        riapertura): vengono solo raccolti e la decisione avviene in
        finish_settle(), cos\u00ec il coperchio appena riaperto mostra 'aperto'."""
        with self.lock:
            self.lid_closed = None
            self.lid_updated = utcnow()
            self.display_state = None
            self.display_updated = utcnow()
            self.settle_until = time.monotonic() + RESUME_SETTLE_S
            self.settle = {"lid": [], "display": [], "suspended": False}
        self._save()

    def note_suspend(self):
        """Ri-sospensione durante l'assestamento: gli eventi trattenuti erano
        probabilmente genuini (il coperchio \u00e8 stato richiuso davvero)."""
        with self.lock:
            if self.settle is not None:
                self.settle["suspended"] = True

    def finish_settle(self):
        """Fine finestra di assestamento: decide coperchio/schermo dagli eventi
        raccolti. Se tutti gli eventi concordano, applica quel valore. Se sono
        in conflitto (stale): se nel frattempo non ci \u00e8 stata una nuova
        sospensione la macchina \u00e8 sveglia e usabile, quindi vince il valore
        coerente con la ripresa (coperchio aperto, schermo acceso); altrimenti
        resta sconosciuto."""
        with self.lock:
            s = self.settle
            self.settle = None
            self.settle_until = 0.0
        if not s:
            return
        lid_vals = s["lid"]
        disp_vals = s["display"]
        if lid_vals:
            if len(set(lid_vals)) == 1:
                lid = lid_vals[0]
            elif not s["suspended"]:
                lid = False  # aperto
                log(f"assestamento: eventi coperchio in conflitto {lid_vals} "
                    f"senza ri-sospensione -> coperchio 'aperto'")
            else:
                lid = None
                log(f"assestamento: eventi coperchio in conflitto {lid_vals} "
                    f"con ri-sospensione -> 'sconosciuto'")
            with self.lock:
                self.lid_closed = lid
                self.lid_updated = utcnow()
        if disp_vals:
            if len(set(disp_vals)) == 1:
                disp = disp_vals[0]
            elif not s["suspended"]:
                disp = "on"
                log(f"assestamento: eventi schermo in conflitto {disp_vals} "
                    f"senza ri-sospensione -> schermo 'acceso'")
            else:
                disp = None
                log(f"assestamento: eventi schermo in conflitto {disp_vals} "
                    f"con ri-sospensione -> 'sconosciuto'")
            with self.lock:
                self.console_state = disp
                self.display_state = disp or self.monitor_state
                self.display_updated = utcnow()
        self._save()

    def set_lid(self, closed):
        with self.lock:
            if self.settle is not None and time.monotonic() < self.settle_until:
                self.settle["lid"].append(bool(closed))
                return
            self.lid_closed = bool(closed)
            self.lid_updated = utcnow()
        self._save()

    def set_display(self, value):
        with self.lock:
            if self.settle is not None and time.monotonic() < self.settle_until:
                if value is not None:
                    self.settle["display"].append(value)
                return
            self.console_state = value
            self.display_state = value or self.monitor_state
            self.display_updated = utcnow()
        self._save()

    def set_monitor(self, value):
        """Fallback globale: value = "on" | "off"; usato solo se la console non parla."""
        with self.lock:
            self.monitor_state = value
            self.display_state = self.console_state or value
            self.display_updated = utcnow()
        self._save()


def user_logged_in():
    """True se c'è una sessione utente attiva sulla console."""
    kernel32 = ctypes.windll.kernel32
    kernel32.WTSGetActiveConsoleSessionId.restype = wintypes.DWORD
    return kernel32.WTSGetActiveConsoleSessionId() != 0xFFFFFFFF


def battery_info():
    class SYSTEM_POWER_STATUS(ctypes.Structure):
        _fields_ = [
            ("ACLineStatus", ctypes.c_byte),
            ("BatteryFlag", ctypes.c_byte),
            ("BatteryLifePercent", ctypes.c_byte),
            ("Reserved0", ctypes.c_byte),
            ("BatteryLifeTime", ctypes.c_uint32),
            ("BatteryFullLifeTime", ctypes.c_uint32),
        ]

    sps = SYSTEM_POWER_STATUS()
    if not ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(sps)):
        return None
    return {"ac_plugged": bool(sps.ACLineStatus), "battery_percent": sps.BatteryLifePercent}


class GUID(ctypes.Structure):
    """GUID Windows: ctypes.GUID non esiste nel ctypes standard."""
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]


def make_guid(text):
    text = text.strip("{}").replace("-", "")
    g = GUID()
    g.Data1 = int(text[0:8], 16)
    g.Data2 = int(text[8:12], 16)
    g.Data3 = int(text[12:16], 16)
    for i in range(8):
        g.Data4[i] = int(text[16 + 2 * i:18 + 2 * i], 16)
    return g


def guid_text(g):
    d4 = bytes(g.Data4)
    return "{%08X-%04X-%04X-%02X%02X-%02X%02X%02X%02X%02X%02X}" % (
        g.Data1, g.Data2, g.Data3,
        d4[0], d4[1], d4[2], d4[3], d4[4], d4[5], d4[6], d4[7],
    )


def settle_watcher_thread(state):
    """Chiude la finestra di assestamento post-riprendi e applica la decisione."""
    while True:
        time.sleep(1.0)
        with state.lock:
            pending = state.settle is not None and time.monotonic() >= state.settle_until
        if pending:
            log("assestamento post-riprendi concluso: applico la decisione")
            state.finish_settle()


def safe_thread(fn, name, logger):
    """Esegue fn catturando qualsiasi eccezione nel log (stderr è perso con pythonw)."""
    def runner(*args, **kwargs):
        try:
            fn(*args, **kwargs)
        except Exception:
            logger(f"ECCEZIONE nel thread {name}:\n{traceback.format_exc()}")
    return runner


def power_window_thread(state):
    # use_last_error=True: essenziale per catturare l'errore reale via ctypes.get_last_error()
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    WNDPROC = ctypes.WINFUNCTYPE(
        ctypes.c_ssize_t, wintypes.HWND, ctypes.c_uint, wintypes.WPARAM, wintypes.LPARAM
    )

    class POWERBROADCAST_SETTING(ctypes.Structure):
        _fields_ = [
            ("PowerSetting", GUID),
            ("DataLength", wintypes.DWORD),
            ("Data", ctypes.c_ubyte * 1),
        ]

    class WNDCLASSW(ctypes.Structure):
        _fields_ = [
            ("style", wintypes.UINT),
            ("lpfnWndProc", WNDPROC),
            ("cbClsExtra", ctypes.c_int),
            ("cbWndExtra", ctypes.c_int),
            ("hInstance", wintypes.HINSTANCE),
            ("hIcon", wintypes.HICON),
            ("hCursor", ctypes.c_void_p),
            ("hbrBackground", wintypes.HBRUSH),
            ("lpszMenuName", wintypes.LPCWSTR),
            ("lpszClassName", wintypes.LPCWSTR),
        ]

    GUID_NAMES = {
        LID_GUID: "LID",
        DISPLAY_GUID: "CONSOLE_DISPLAY",
        MONITOR_GUID: "MONITOR_POWER",
    }

    # firme esplicite: su Windows 64-bit, senza argtypes/restype i puntatori
    # (HMODULE/HWND) verrebbero troncati a 32 bit e CreateWindowExW fallirebbe
    kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
    kernel32.GetModuleHandleW.restype = wintypes.HMODULE
    user32.RegisterClassW.argtypes = [ctypes.POINTER(WNDCLASSW)]
    user32.RegisterClassW.restype = wintypes.ATOM
    user32.CreateWindowExW.restype = wintypes.HWND
    user32.CreateWindowExW.argtypes = [
        wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
        wintypes.INT, wintypes.INT, wintypes.INT, wintypes.INT,
        wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
    ]
    user32.DefWindowProcW.restype = ctypes.c_ssize_t
    user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.GetMessageW.restype = ctypes.c_int
    user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
    user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
    user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
    user32.RegisterPowerSettingNotification.argtypes = [wintypes.HWND, ctypes.c_void_p, wintypes.DWORD]

    def wndproc(hwnd, msg, wparam, lparam):
        if msg == WM_POWERBROADCAST and wparam == PBT_APMSUSPEND:
            log(f"sospensione sistema (coperchio/schermo: stati congelati)")
            state.note_suspend()
        elif msg == WM_POWERBROADCAST and wparam in (PBT_APMRESUMEAUTOMATIC, PBT_APMRESUMESUSPEND):
            log(f"ripresa dal sospendi: assestamento {RESUME_SETTLE_S:.0f} s "
                f"(eventi stale raccolti, decisione a fine finestra)")
            state.begin_resume_settle()
        if msg == WM_POWERBROADCAST and wparam == PBT_POWERSETTINGCHANGE:
            setting = ctypes.cast(lparam, ctypes.POINTER(POWERBROADCAST_SETTING)).contents
            guid = guid_text(setting.PowerSetting)
            value = setting.Data[0]
            name = GUID_NAMES.get(guid, guid)
            log(f"evento {name} = {value}")
            if guid == LID_GUID:
                state.set_lid(bool(value))
            elif guid == DISPLAY_GUID:
                state.set_display({0: "off", 1: "on", 2: "dim"}.get(value))
            elif guid == MONITOR_GUID:
                state.set_monitor("on" if value else "off")
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    proc_ref = WNDPROC(wndproc)
    hinstance = kernel32.GetModuleHandleW(None)
    wc = WNDCLASSW()
    wc.lpfnWndProc = proc_ref
    wc.hInstance = hinstance
    wc.lpszClassName = "WinStatusServiceWnd"
    if not user32.RegisterClassW(ctypes.byref(wc)):
        log(f"ERRORE: RegisterClassW fallita (err={ctypes.get_last_error()})")
        return
    hwnd = user32.CreateWindowExW(
        0, wc.lpszClassName, "WinStatusService", 0,
        0, 0, 0, 0, None, None, hinstance, None,
    )
    if not hwnd:
        log(f"ERRORE: CreateWindowExW fallita (err={ctypes.get_last_error()})")
        return
    log("finestra di notifica creata")
    for guid_str in (LID_GUID, DISPLAY_GUID, MONITOR_GUID):
        handle = user32.RegisterPowerSettingNotification(
            hwnd, ctypes.byref(make_guid(guid_str)), 0
        )
        name = GUID_NAMES.get(guid_str, guid_str)
        if handle:
            log(f"registrazione {name} OK (handle={handle})")
        else:
            log(f"ERRORE: registrazione {name} fallita (err={ctypes.get_last_error()})")
    msg = wintypes.MSG()
    while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
        user32.TranslateMessage(ctypes.byref(msg))
        user32.DispatchMessageW(ctypes.byref(msg))


def discovery_thread():
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    try:
        sock.bind(("", DISCOVERY_PORT))
    except OSError:
        return
    while True:
        try:
            data, addr = sock.recvfrom(1024)
            if data == DISCOVERY_PING:
                reply = json.dumps({"hostname": socket.gethostname(), "port": HTTP_PORT})
                sock.sendto(reply.encode("utf-8"), addr)
        except OSError:
            continue


def build_status(state):
    with state.lock:
        return {
            "hostname": socket.gethostname(),
            "timestamp": utcnow(),
            "role": "service",
            "version": VERSION,
            "lid": {"closed": state.lid_closed, "updated": state.lid_updated},
            "display": {"state": state.display_state, "updated": state.display_updated},
            "user_logged_in": user_logged_in(),
            "session_locked": None,
            "input": None,
            "power": battery_info(),
        }


HTML_PAGE = """<!DOCTYPE html>
<html lang="it"><head><meta charset="utf-8">
<meta http-equiv="refresh" content="2">
<title>Stato laptop (servizio di sistema)</title>
<style>
body{{font-family:Segoe UI,sans-serif;background:#111;color:#eee;max-width:480px;margin:40px auto}}
h1{{font-size:1.2em}} td{{padding:6px 14px}} tr:nth-child(odd){{background:#1c1c1c}}
.ok{{color:#7C6}} .bad{{color:#e66}} .mid{{color:#ec6}}
</style></head><body>
<h1>Stato di {hostname} <small style="color:#777">(servizio di sistema)</small></h1>
<table>
<tr><td>Coperchio</td><td class="{lid_cls}">{lid}</td></tr>
<tr><td>Schermo</td><td class="{disp_cls}">{display}</td></tr>
<tr><td>Utente connesso</td><td>{user}</td></tr>
<tr><td>Alimentazione</td><td>{power}</td></tr></table>
{session_section}
<p style="color:#777">Aggiornamento ogni 2 s &middot; {ts} &middot; versione servizio: {version}</p>
</body></html>"""

SESSION_SECTION = """
<h2>Sessione utente</h2>
<table>
<tr><td>Utente corrente</td><td>{username}</td></tr>
<tr><td>Sessione bloccata</td><td class="{lock_cls}">{locked}</td></tr>
<tr><td>Tasti premuti</td><td class="{key_cls}">{keys}</td></tr>
<tr><td>Mouse/input attivo</td><td class="{act_cls}">{active}</td></tr>
</table>
<h2>Applicazioni attive ({n_windows})</h2>
<table>{windows_rows}</table>
<h2>Attività di oggi (dalla mezzanotte)</h2>
{legend}
{chart}"""

SESSION_NOTE = ("\n<p style=\"color:#777\">Input e applicazioni non disponibili: agente di sessione "
                "non attivo o non raggiungibile sulla porta {agent_port} "
                "(compare dopo l'accesso utente).</p>")

STATE_IT = {
    "focused": "FOCUS",
    "fullscreen": "fullscreen",
    "maximized": "ingrandita",
    "normal": "finestra",
    "minimized": "ridotta a icona",
}


def fetch_session_agent(token, agent_port=AGENT_PORT, timeout=0.8):
    """Interroga l'agente di sessione in locale (input/utente/finestre).
    Scarta le risposte di un agente la cui sessione non è quella attiva
    sulla console (cambio utente rapido: la porta segue l'utente attivo)."""
    global LAST_SESSION_USER
    url = f"http://127.0.0.1:{agent_port}/status"
    if token:
        url += "?token=" + urllib.parse.quote(token)
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except (OSError, ValueError):
        return None
    if data.get("role") != "session" or data.get("console_session") is False:
        return None
    user = data.get("username")
    if user and user != LAST_SESSION_USER:
        log(f"agente di sessione: utente attivo '{user}'")
        LAST_SESSION_USER = user
    return data


def fetch_session_history(token, agent_port=AGENT_PORT, day=None, timeout=0.8):
    """Cronologia di un giorno dall'agente di sessione (per il grafico)."""
    url = f"http://127.0.0.1:{agent_port}/history"
    params = []
    if token:
        params.append("token=" + urllib.parse.quote(token))
    if day:
        params.append("day=" + urllib.parse.quote(day))
    if params:
        url += "?" + "&".join(params)
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        if isinstance(data.get("apps"), list):
            return data
    except (OSError, ValueError):
        pass
    return None


def fmt_age(seconds):
    if seconds is None:
        return "sconosciuto"
    if seconds < 1:
        return "ora"
    if seconds < 60:
        return f"{seconds:.0f} s"
    if seconds < 3600:
        return f"{seconds / 60:.0f} min"
    return f"{seconds / 3600:.1f} h"


def history_chart_html(token, agent_port, day=None):
    """Grafico SVG della cronologia (dati dall'agente di sessione) + scelta giorno."""
    hist = fetch_session_history(token, agent_port, day)
    if hist is None:
        return '<p style="color:#777">grafico non disponibile (agente di sessione non attivo)</p>'
    return winhist.chart_section_html(hist, day)


def render_html(status, token=None, agent_port=AGENT_PORT, day=None):
    lid = status["lid"]["closed"]
    display = status["display"]["state"]
    session = fetch_session_agent(token, agent_port)
    if session:
        inp = session.get("input") or {}
        windows = session.get("windows") or []
        rows = []
        for w in windows:
            title = html.escape(w["title"] or "—")
            exe = html.escape(w["exe"])
            cls = " class=\"focus\"" if w["focused"] else ""
            rows.append(f"<tr{cls}><td>{STATE_IT.get(w['state'], w['state'])}</td>"
                        f"<td>{exe}</td><td>{title}</td></tr>")
        keys_txt = "sì" if inp.get("keys_recent") else f"no (ultimo: {fmt_age(inp.get('last_key_age_s'))})"
        act_txt = "sì" if inp.get("any_recent") else f"no (idle {fmt_age(inp.get('idle_s'))})"
        locked = session.get("session_locked")
        section = SESSION_SECTION.format(
            username=html.escape(session.get("username") or "?"),
            locked="sì" if locked else "no",
            lock_cls="bad" if locked else "ok",
            keys=keys_txt,
            key_cls="bad" if inp.get("keys_recent") else "ok",
            active=act_txt,
            act_cls="bad" if inp.get("any_recent") else "ok",
            n_windows=len(windows),
            windows_rows="".join(rows) or "<tr><td colspan=3>nessuna finestra visibile</td></tr>",
            legend=winhist.LEGEND_HTML,
            chart=history_chart_html(token, agent_port, day),
        )
    else:
        section = SESSION_NOTE.format(agent_port=agent_port)
    return HTML_PAGE.format(
        hostname=status["hostname"],
        lid="chiuso" if lid else ("aperto" if lid is not None else "sconosciuto"),
        lid_cls="bad" if lid else ("ok" if lid is not None else "mid"),
        display={"on": "acceso", "off": "spento", "dim": "attenuato"}.get(display, "sconosciuto"),
        disp_cls={"on": "ok", "off": "bad"}.get(display, "mid"),
        user="sì" if status["user_logged_in"] else "no",
        power=("rete" if status["power"] and status["power"]["ac_plugged"] else "batteria") if status["power"] else "n/d",
        session_section=section,
        ts=status["timestamp"],
        version=status.get("version", "?"),
    )


class Handler(BaseHTTPRequestHandler):
    token = None

    def do_GET(self):
        if self.token:
            supplied = None
            if "X-Token" in self.headers:
                supplied = self.headers["X-Token"]
            elif "?" in self.path:
                from urllib.parse import parse_qs, urlparse
                supplied = parse_qs(urlparse(self.path).query).get("token", [None])[0]
            if supplied != self.token:
                self.send_error(403)
                return

        status = build_status(STATE)
        body = json.dumps(status, ensure_ascii=False).encode("utf-8")
        path = self.path.split("?")[0]
        if path == "/status" or self.headers.get("Accept", "").startswith("application/json"):
            ctype = "application/json; charset=utf-8"
        else:
            day = None
            if "?" in self.path:
                from urllib.parse import parse_qs, urlparse
                day = parse_qs(urlparse(self.path).query).get("day", [None])[0]
            body = render_html(status, token=self.token, day=day).encode("utf-8")
            ctype = "text/html; charset=utf-8"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        pass


STATE = None


def main():
    global STATE, AGENT_PORT
    parser = argparse.ArgumentParser(description="Servizio stato laptop (sessione 0)")
    parser.add_argument("--port", type=int, default=HTTP_PORT)
    parser.add_argument("--agent-port", type=int, default=AGENT_PORT,
                        help="porta dell'agente di sessione da interrogare per input/finestre (default 8451)")
    parser.add_argument("--token", default=None)
    args = parser.parse_args()
    AGENT_PORT = args.agent_port

    if os.name != "nt":
        print("Questo servizio funziona solo su Windows.", file=sys.stderr)
        raise SystemExit(1)

    log(f"winstatus-service avviato (porta {args.port})")
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        probe.bind(("0.0.0.0", args.port))
    except OSError:
        print(f"winstatus-service è già in esecuzione sulla porta {args.port}, esco.")
        return 0
    finally:
        probe.close()

    STATE = State()
    log(f"stato caricato: lid={STATE.lid_closed!r} display={STATE.display_state!r}")
    threading.Thread(target=safe_thread(power_window_thread, "power_window", log), args=(STATE,), daemon=True).start()
    threading.Thread(target=safe_thread(discovery_thread, "discovery", log), daemon=True).start()
    threading.Thread(target=safe_thread(settle_watcher_thread, "settle", log), args=(STATE,), daemon=True).start()

    Handler.token = args.token
    server = ThreadingHTTPServer(("0.0.0.0", args.port), Handler)
    print(f"winstatus-service in ascolto su 0.0.0.0:{args.port} ({socket.gethostname()})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.shutdown()


if __name__ == "__main__":
    main()
