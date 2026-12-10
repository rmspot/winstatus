#!/usr/bin/env python3
"""winstatus-agent: espone via HTTP sulla LAN lo stato del laptop Windows.

Riporta: coperchio aperto/chiuso, schermo acceso/spento, tasti premuti di
recente, attivita' di mouse/tastiera, sessione bloccata. Non registra MAI
il contenuto dei tasti, solo il fatto che siano stati premuti.

Avvio:  python winstatus_agent.py [--port 8450] [--token SEGRETO]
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
from ctypes import wintypes
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import winstatus_history as winhist

LID_GUID = "{BA3E0F4D-B817-4094-A2D1-D56379E6A0F3}"          # GUID_LIDSWITCH_STATE_CHANGE
DISPLAY_GUID = "{6FE69556-704A-47A0-8F24-C28D936FDA47}"       # GUID_CONSOLE_DISPLAY_STATE

WM_POWERBROADCAST = 0x0218
PBT_POWERSETTINGCHANGE = 0x8013
PBT_APMSUSPEND = 0x0004          # sistema in sospensione
PBT_APMRESUMESUSPEND = 0x0007    # ripresa automatica
PBT_APMRESUMEAUTOMATIC = 0x0012  # ripresa effettiva

WH_KEYBOARD_LL = 13
WM_KEYDOWN = 0x0100
WM_SYSKEYDOWN = 0x0104
DESKTOP_SWITCHDESKTOP = 0x0080

DISCOVERY_PORT = 8451
DISCOVERY_PING = b"WINSTATUS_DISCOVER_V1"
KEY_WINDOW_S = 5.0
ACTIVE_WINDOW_S = 5.0
RESUME_SETTLE_S = 10.0  # finestra di assestamento post-riprendi per eventi stale

VERSION = "2.9"  # visibile in JSON e HTML: serve a verificare la versione deployata

# Una sola porta 8451 per la macchina, ma un agente per sessione utente:
# serve solo l'agente della sessione attiva sulla console (cambio utente rapido).
CONSOLE_ACTIVE = threading.Event()
OWN_SESSION = None


def utcnow():
    return datetime.now(timezone.utc).isoformat()


class State:
    def __init__(self):
        self.lock = threading.Lock()
        self.lid_closed = None
        self.lid_updated = None
        self.display_state = None  # "on" | "off" | "dim"
        self.display_updated = None
        self.last_key_ms = None
        self.last_mouse_ms = None
        self.settle = None        # eventi trattenuti durante l'assestamento post-riprendi
        self.settle_until = 0.0   # scadenza (time.monotonic) della finestra di assestamento
        # cronologia applicazioni del giorno (grafico timeline)
        self.history = winhist.History()
        self.history_dirty = False
        base = os.environ.get("LOCALAPPDATA", os.path.expanduser("~"))
        self.history_path = os.path.join(base, "winstatus-agent", "history.json")
        self.history.load(self.history_path)
        self._load()

    @property
    def path(self):
        base = os.environ.get("LOCALAPPDATA", os.path.expanduser("~"))
        return os.path.join(base, "winstatus-agent", "state.json")

    def _load(self):
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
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
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            with self.lock:
                data = {
                    "lid_closed": self.lid_closed,
                    "lid_updated": self.lid_updated,
                    "display_state": self.display_state,
                    "display_updated": self.display_updated,
                }
            with open(self.path, "w", encoding="utf-8") as fh:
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
                agent_log(f"assestamento: eventi coperchio in conflitto {lid_vals} "
                          f"senza ri-sospensione -> coperchio 'aperto'")
            else:
                lid = None
                agent_log(f"assestamento: eventi coperchio in conflitto {lid_vals} "
                          f"con ri-sospensione -> 'sconosciuto'")
            with self.lock:
                self.lid_closed = lid
                self.lid_updated = utcnow()
        if disp_vals:
            if len(set(disp_vals)) == 1:
                disp = disp_vals[0]
            elif not s["suspended"]:
                disp = "on"
                agent_log(f"assestamento: eventi schermo in conflitto {disp_vals} "
                          f"senza ri-sospensione -> schermo 'acceso'")
            else:
                disp = None
                agent_log(f"assestamento: eventi schermo in conflitto {disp_vals} "
                          f"con ri-sospensione -> 'sconosciuto'")
            with self.lock:
                self.display_state = disp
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
            self.display_state = value
            self.display_updated = utcnow()
        self._save()

    def note_key(self, now_ms):
        with self.lock:
            self.last_key_ms = now_ms

    def note_mouse(self, now_ms):
        with self.lock:
            self.last_mouse_ms = now_ms

    def tick64(self):
        return ctypes.windll.kernel32.GetTickCount64()


def last_input_age_s():
    """Secondi dall'ultimo input (mouse o tastiera) via GetLastInputInfo."""
    class LASTINPUTINFO(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]

    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    lii = LASTINPUTINFO()
    lii.cbSize = ctypes.sizeof(lii)
    if not user32.GetLastInputInfo(ctypes.byref(lii)):
        return None
    now32 = kernel32.GetTickCount() & 0xFFFFFFFF
    return ((now32 - lii.dwTime) & 0xFFFFFFFF) / 1000.0


def session_locked():
    user32 = ctypes.windll.user32
    handle = user32.OpenInputDesktop(0, False, DESKTOP_SWITCHDESKTOP)
    if handle:
        user32.CloseDesktop(handle)
        return False
    return True


def own_session_id():
    """ID della sessione Windows in cui gira questo agente."""
    kernel32 = ctypes.windll.kernel32
    kernel32.ProcessIdToSessionId.restype = wintypes.DWORD
    kernel32.ProcessIdToSessionId.argtypes = [wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    sid = wintypes.DWORD(0)
    if kernel32.ProcessIdToSessionId(kernel32.GetCurrentProcessId(), ctypes.byref(sid)):
        return sid.value
    return None


def active_console_session_id():
    """ID della sessione attualmente attiva sulla console fisica (None se nessuna)."""
    kernel32 = ctypes.windll.kernel32
    kernel32.WTSGetActiveConsoleSessionId.restype = wintypes.DWORD
    sid = kernel32.WTSGetActiveConsoleSessionId()
    return None if sid == 0xFFFFFFFF else sid


def is_console_session():
    """True se la sessione di questo agente è quella attiva sulla console.
    In caso di dubbio (API non disponibili, sessione ignota) risponde True:
    è meglio servire i dati che lasciare la pagina morta."""
    try:
        if OWN_SESSION is None:
            return True
        sid = active_console_session_id()
        if sid is None:
            return True
        return sid == OWN_SESSION
    except Exception:
        return True


def console_watcher_thread(state):
    """Aggiorna CONSOLE_ACTIVE quando l'utente attivo cambia (cambio utente rapido)."""
    last = None
    while True:
        try:
            active = is_console_session()
            if active != last:
                if last is not None:
                    agent_log(f"sessione {OWN_SESSION}: console {'ATTIVA' if active else 'non attiva'} "
                              f"(sessione console = {active_console_session_id()})")
                if active:
                    CONSOLE_ACTIVE.set()
                else:
                    CONSOLE_ACTIVE.clear()
                last = active
        except Exception:
            agent_log(f"ECCEZIONE in console_watcher:\n{traceback.format_exc()}")
            CONSOLE_ACTIVE.set()
        time.sleep(2)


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


# ------------------------------------------------------------------ finestre
GWL_EXSTYLE = -20
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_APPWINDOW = 0x00040000
DWMWA_CLOAKED = 14
MONITOR_DEFAULTTONEAREST = 2
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
SKIP_CLASSES = {
    "Shell_TrayWnd", "Shell_SecondaryTrayWnd", "Progman", "WorkerW",
    "NotifyIconOverflowWindow", "Windows.UI.Core.CoreWindow",
    "SysListView32", "ShellDLL_DefView", "XamlExplorerHostIslandWindow",
}
HIDE_TITLES = False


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


class MONITORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", wintypes.RECT),
        ("rcWork", wintypes.RECT),
        ("dwFlags", wintypes.DWORD),
    ]


AGENT_LOG_MAX = 300


def agent_log(message):
    """Log diagnostico dell'agente di sessione."""
    try:
        base = os.environ.get("LOCALAPPDATA", os.path.expanduser("~"))
        directory = os.path.join(base, "winstatus-agent")
        os.makedirs(directory, exist_ok=True)
        path = os.path.join(directory, "agent.log")
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                lines = fh.readlines()[-AGENT_LOG_MAX:]
        except OSError:
            lines = []
        lines.append(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {message}\n")
        with open(path, "w", encoding="utf-8") as fh:
            fh.writelines(lines[-AGENT_LOG_MAX:])
    except OSError:
        pass


def _setup_window_api():
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    dwmapi = ctypes.windll.dwmapi
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsIconic.argtypes = [wintypes.HWND]
    user32.IsZoomed.argtypes = [wintypes.HWND]
    user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    user32.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
    user32.MonitorFromWindow.restype = wintypes.HMONITOR
    user32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.POINTER(MONITORINFO)]
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    dwmapi.DwmGetWindowAttribute.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)
    ]


def _window_exe(kernel32, hwnd):
    user32 = ctypes.windll.user32
    pid = wintypes.DWORD(0)
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    if not pid.value:
        return pid.value, None
    exe = None
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
    if handle:
        buf = ctypes.create_unicode_buffer(1024)
        size = wintypes.DWORD(1024)
        if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            exe = os.path.basename(buf.value)
        kernel32.CloseHandle(handle)
    return pid.value, exe


def get_username():
    advapi32 = ctypes.windll.advapi32
    buf = ctypes.create_unicode_buffer(257)
    size = wintypes.DWORD(257)
    if advapi32.GetUserNameW(buf, ctypes.byref(size)):
        return buf.value
    return None


def enumerate_windows(hide_titles=False):
    """Finestre utente visibili: applicazione, titolo, stato (fullscreen/maximized/normal/minimized), focus."""
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    dwmapi = ctypes.windll.dwmapi
    _setup_window_api()
    foreground = user32.GetForegroundWindow()
    rows = []

    def classify(hwnd, rect):
        if hwnd == foreground:
            return "fullscreen" if _is_fullscreen(hwnd, rect) else "focused"
        if user32.IsIconic(hwnd):
            return "minimized"
        if _is_fullscreen(hwnd, rect):
            return "fullscreen"
        if user32.IsZoomed(hwnd):
            return "maximized"
        return "normal"

    def _is_fullscreen(hwnd, rect):
        monitor = user32.MonitorFromWindow(hwnd, MONITOR_DEFAULTTONEAREST)
        mi = MONITORINFO()
        mi.cbSize = ctypes.sizeof(mi)
        if monitor and user32.GetMonitorInfoW(monitor, ctypes.byref(mi)):
            m = mi.rcMonitor
            return (rect.left, rect.top, rect.right, rect.bottom) == (m.left, m.top, m.right, m.bottom)
        return False

    WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def on_window(hwnd, lparam):
        try:
            if not user32.IsWindowVisible(hwnd):
                return True
            cloaked = wintypes.DWORD(0)
            dwmapi.DwmGetWindowAttribute(hwnd, DWMWA_CLOAKED,
                                         ctypes.byref(cloaked), ctypes.sizeof(cloaked))
            if cloaked.value:
                return True
            cls = ctypes.create_unicode_buffer(256)
            user32.GetClassNameW(hwnd, cls, 256)
            if cls.value in SKIP_CLASSES:
                return True
            exstyle = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
            if (exstyle & WS_EX_TOOLWINDOW) and not (exstyle & WS_EX_APPWINDOW):
                return True
            length = user32.GetWindowTextLengthW(hwnd)
            title = ""
            if length > 0:
                buf = ctypes.create_unicode_buffer(length + 1)
                user32.GetWindowTextW(hwnd, buf, length + 1)
                title = buf.value
            if not title and not (exstyle & WS_EX_APPWINDOW):
                return True
            rect = wintypes.RECT()
            if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                return True
            if rect.right - rect.left <= 0 or rect.bottom - rect.top <= 0:
                return True
            pid, exe = _window_exe(kernel32, hwnd)
            if exe is None and not title:
                return True
            rows.append({
                "title": "" if hide_titles else title,
                "exe": exe or "?",
                "pid": pid,
                "state": classify(hwnd, rect),
                "focused": hwnd == foreground,
            })
        except Exception:
            pass
        return True

    cb = WNDENUMPROC(on_window)
    user32.EnumWindows(cb, 0)
    rows.sort(key=lambda r: (not r["focused"], r["exe"].lower()))
    return rows


def history_thread(state):
    """Campiona le finestre ogni SAMPLE_S e registra la cronologia del giorno.
    Gira sempre, indipendentemente dalle pagine visualizzate; si ferma quando
    la sessione è bloccata o non è quella attiva (buchi onesti nel grafico).
    Salvataggio su disco ogni 30 s se ci sono novità."""
    last_save = 0.0
    while True:
        time.sleep(winhist.SAMPLE_S)
        try:
            if not CONSOLE_ACTIVE.is_set() or session_locked():
                continue
            windows = enumerate_windows(HIDE_TITLES)
            app_states = winhist.best_states(windows)
            idle = last_input_age_s()
            if idle is not None and idle <= ACTIVE_WINDOW_S:
                # attività di mouse/tastiera negli ultimi 5 s: riga rossa nel grafico
                app_states[winhist.INPUT_ROW_LABEL] = "active"
            with state.lock:
                state.history.record(time.time(), app_states)
                state.history_dirty = True
            if time.time() - last_save >= 30.0:
                with state.lock:
                    state.history.save(state.history_path)
                    state.history_dirty = False
                last_save = time.time()
        except Exception:
            agent_log(f"ECCEZIONE in history_thread:\n{traceback.format_exc()}")


def settle_watcher_thread(state):
    """Chiude la finestra di assestamento post-riprendi e applica la decisione."""
    while True:
        time.sleep(1.0)
        with state.lock:
            pending = state.settle is not None and time.monotonic() >= state.settle_until
        if pending:
            agent_log("assestamento post-riprendi concluso: applico la decisione")
            state.finish_settle()


def http_lifecycle_thread(port):
    """Tiene il server HTTP aperto solo mentre la sessione è quella attiva:
    al cambio utente l'agente in background rilascia la porta e quello della
    sessione attiva la occupa. Così 8451 riflette sempre l'utente attivo."""
    server = None
    while True:
        if CONSOLE_ACTIVE.is_set() and server is None:
            try:
                server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
            except OSError:
                agent_log(f"porta {port} occupata: riprovo tra 2 s")
                time.sleep(2)
                continue
            threading.Thread(target=server.serve_forever, daemon=True).start()
            agent_log(f"HTTP in ascolto su 0.0.0.0:{port} (sessione console attiva)")
        elif not CONSOLE_ACTIVE.is_set() and server is not None:
            agent_log(f"rilascio porta {port} (sessione console non più attiva)")
            server.shutdown()
            server.server_close()
            server = None
        time.sleep(2)


def idle_wait_thread():
    """Il main non deve uscire: tutti i thread sono daemon."""
    while True:
        time.sleep(60)


def safe_thread(fn, name):
    """Esegue fn catturando qualsiasi eccezione nel log (stderr è perso con pythonw)."""
    def runner(*args, **kwargs):
        try:
            fn(*args, **kwargs)
        except Exception:
            agent_log(f"ECCEZIONE nel thread {name}:\n{traceback.format_exc()}")
    return runner


def power_window_thread(state):
    """Finestra nascosta che riceve WM_POWERBROADCAST (coperchio + schermo)."""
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

    GUID_NAMES = {LID_GUID: "LID", DISPLAY_GUID: "CONSOLE_DISPLAY"}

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
            agent_log(f"sospensione sistema (coperchio/schermo: stati congelati)")
            state.note_suspend()
        elif msg == WM_POWERBROADCAST and wparam in (PBT_APMRESUMEAUTOMATIC, PBT_APMRESUMESUSPEND):
            agent_log(f"ripresa dal sospendi: assestamento {RESUME_SETTLE_S:.0f} s "
                      f"(eventi stale raccolti, decisione a fine finestra)")
            state.begin_resume_settle()
        if msg == WM_POWERBROADCAST and wparam == PBT_POWERSETTINGCHANGE:
            setting = ctypes.cast(lparam, ctypes.POINTER(POWERBROADCAST_SETTING)).contents
            guid = guid_text(setting.PowerSetting)
            value = setting.Data[0]
            agent_log(f"evento {GUID_NAMES.get(guid, guid)} = {value}")
            if guid == LID_GUID:
                state.set_lid(bool(value))
            elif guid == DISPLAY_GUID:
                state.set_display({0: "off", 1: "on", 2: "dim"}.get(value))
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    proc_ref = WNDPROC(wndproc)
    hinstance = kernel32.GetModuleHandleW(None)
    wc = WNDCLASSW()
    wc.lpfnWndProc = proc_ref
    wc.hInstance = hinstance
    wc.lpszClassName = "WinStatusAgentWnd"
    if not user32.RegisterClassW(ctypes.byref(wc)):
        agent_log(f"ERRORE: RegisterClassW fallita (err={ctypes.get_last_error()})")
        return
    hwnd = user32.CreateWindowExW(
        0, wc.lpszClassName, "WinStatusAgent", 0,
        0, 0, 0, 0, None, None, hinstance, None,
    )
    if not hwnd:
        agent_log(f"ERRORE: CreateWindowExW fallita (err={ctypes.get_last_error()})")
        return
    agent_log("finestra di notifica creata")
    for guid_str in (LID_GUID, DISPLAY_GUID):
        handle = user32.RegisterPowerSettingNotification(
            hwnd, ctypes.byref(make_guid(guid_str)), 0
        )
        name = GUID_NAMES.get(guid_str, guid_str)
        if handle:
            agent_log(f"registrazione {name} OK")
        else:
            agent_log(f"ERRORE: registrazione {name} fallita (err={ctypes.get_last_error()})")
    msg = wintypes.MSG()
    while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
        user32.TranslateMessage(ctypes.byref(msg))
        user32.DispatchMessageW(ctypes.byref(msg))


def keyboard_hook_thread(state):
    """Hook tastiera a basso livello: registra solo il timestamp dell'ultimo tasto."""
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32

    HOOKPROC = ctypes.WINFUNCTYPE(
        ctypes.c_ssize_t, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM
    )
    user32.SetWindowsHookExW.restype = ctypes.c_void_p
    user32.SetWindowsHookExW.argtypes = [
        ctypes.c_int, HOOKPROC, wintypes.HINSTANCE, wintypes.DWORD
    ]
    user32.CallNextHookEx.restype = ctypes.c_ssize_t
    user32.CallNextHookEx.argtypes = [
        ctypes.c_void_p, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM
    ]

    def proc(code, wparam, lparam):
        if code >= 0 and wparam in (WM_KEYDOWN, WM_SYSKEYDOWN):
            state.note_key(kernel32.GetTickCount64())
        return user32.CallNextHookEx(None, code, wparam, lparam)

    proc_ref = HOOKPROC(proc)
    hook = user32.SetWindowsHookExW(WH_KEYBOARD_LL, proc_ref, None, 0)
    if not hook:
        return
    msg = wintypes.MSG()
    while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
        user32.TranslateMessage(ctypes.byref(msg))
        user32.DispatchMessageW(ctypes.byref(msg))


def mouse_poller_thread(state, interval=0.2):
    user32 = ctypes.windll.user32
    prev = None
    while True:
        pt = wintypes.POINT()
        if user32.GetCursorPos(ctypes.byref(pt)):
            if prev is not None and (pt.x, pt.y) != prev:
                state.note_mouse(state.tick64())
            prev = (pt.x, pt.y)
        time.sleep(interval)


def discovery_thread(http_port):
    """Risponde al ping di scoperta, ma solo se la sessione è quella attiva:
    la porta UDP 8451 segue la stessa regola della TCP (un solo possessore)."""
    sock = None
    while True:
        if CONSOLE_ACTIVE.is_set() and sock is None:
            try:
                sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                sock.bind(("", DISCOVERY_PORT))
                sock.settimeout(2.0)
                agent_log(f"discovery UDP {DISCOVERY_PORT} attiva")
            except OSError:
                sock = None  # occupata da un'altra sessione: riprova
        elif not CONSOLE_ACTIVE.is_set() and sock is not None:
            sock.close()
            sock = None
            agent_log(f"discovery UDP {DISCOVERY_PORT} rilasciata (sessione non attiva)")
        if sock is not None:
            try:
                data, addr = sock.recvfrom(1024)
                if data == DISCOVERY_PING:
                    reply = json.dumps({"hostname": socket.gethostname(), "port": http_port})
                    sock.sendto(reply.encode("utf-8"), addr)
            except socket.timeout:
                pass
            except OSError:
                pass
        else:
            time.sleep(2)


def build_status(state):
    now_ms = state.tick64()
    with state.lock:
        key_age = None if state.last_key_ms is None else max(0.0, (now_ms - state.last_key_ms) / 1000.0)
        mouse_age = None if state.last_mouse_ms is None else max(0.0, (now_ms - state.last_mouse_ms) / 1000.0)
        lid_closed = state.lid_closed
        lid_updated = state.lid_updated
        display_state = state.display_state
        display_updated = state.display_updated

    idle = last_input_age_s()

    def recent(age, window):
        return age is not None and age <= window

    windows = enumerate_windows(HIDE_TITLES)
    focused = next((w for w in windows if w["focused"]), None)
    return {
        "hostname": socket.gethostname(),
        "timestamp": utcnow(),
        "role": "session",
        "version": VERSION,
        "username": get_username(),
        "console_session": CONSOLE_ACTIVE.is_set(),
        "lid": {"closed": lid_closed, "updated": lid_updated},
        "display": {"state": display_state, "updated": display_updated},
        "session_locked": session_locked(),
        "input": {
            "idle_s": idle,
            "last_key_age_s": key_age,
            "last_mouse_age_s": mouse_age,
            "keys_recent": recent(key_age, KEY_WINDOW_S),
            "mouse_recent": recent(mouse_age, ACTIVE_WINDOW_S) or (idle is not None and idle <= ACTIVE_WINDOW_S and not recent(key_age, ACTIVE_WINDOW_S)),
            "any_recent": idle is not None and idle <= ACTIVE_WINDOW_S,
        },
        "power": battery_info(),
        "focused": focused,
        "windows": windows,
    }


HTML_PAGE = """<!DOCTYPE html>
<html lang="it"><head><meta charset="utf-8">
<meta http-equiv="refresh" content="2">
<title>Stato laptop</title>
<style>
body{{font-family:Segoe UI,sans-serif;background:#111;color:#eee;max-width:940px;margin:40px auto}}
h1{{font-size:1.2em}} h2{{font-size:1em;margin-top:24px}} td{{padding:6px 14px}} tr:nth-child(odd){{background:#1c1c1c}}
.ok{{color:#7C6}} .bad{{color:#e66}} .mid{{color:#ec6}} .focus{{color:#7C6;font-weight:bold}}
title{{}}
</style></head><body>
<h1>Stato di {hostname} <small style="color:#777">utente: {username}</small></h1>
<table><tr><td>Coperchio</td><td class="{lid_cls}">{lid}</td></tr>
<tr><td>Schermo</td><td class="{disp_cls}">{display}</td></tr>
<tr><td>Sessione bloccata</td><td class="{lock_cls}">{locked}</td></tr>
<tr><td>Tasti premuti</td><td class="{key_cls}">{keys}</td></tr>
<tr><td>Mouse/input attivo</td><td class="{act_cls}">{active}</td></tr>
<tr><td>Inattivo da</td><td>{idle}</td></tr>
<tr><td>Alimentazione</td><td>{power}</td></tr>
<tr><td>In primo piano</td><td class="focus">{focused}</td></tr></table>
<h2>Finestre aperte ({n_windows})</h2>
<table>{windows_rows}</table>
<h2>Attività (dalla mezzanotte del giorno scelto)</h2>
{chart}
<p style="color:#777">Aggiornamento automatico ogni 2 s &middot; {ts} &middot; versione agente: {version}</p>
</body></html>"""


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


STATE_IT = {
    "focused": "FOCUS",
    "fullscreen": "fullscreen",
    "maximized": "ingrandita",
    "normal": "finestra",
    "minimized": "ridotta a icona",
}


def render_html(status, day=None):
    lid = status["lid"]["closed"]
    display = status["display"]["state"]
    locked = status["session_locked"]
    inp = status["input"]
    power = status["power"] or {}
    windows = status.get("windows") or []
    focused = status.get("focused")
    rows = []
    for w in windows:
        title = html.escape(w["title"] or "—")
        exe = html.escape(w["exe"])
        cls = " class=\"focus\"" if w["focused"] else ""
        rows.append(f"<tr{cls}><td>{STATE_IT.get(w['state'], w['state'])}</td>"
                    f"<td>{exe}</td><td>{title}</td></tr>")
    focused_txt = f"{html.escape(focused['exe'])} — {html.escape(focused['title'] or '')}" if focused else "—"
    return HTML_PAGE.format(
        hostname=status["hostname"],
        lid="chiuso" if lid else ("aperto" if lid is not None else "sconosciuto"),
        lid_cls="bad" if lid else ("ok" if lid is not None else "mid"),
        display={"on": "acceso", "off": "spento", "dim": "dimmed"}.get(display, "sconosciuto"),
        disp_cls={"on": "ok", "off": "bad"}.get(display, "mid"),
        locked="sì" if locked else "no",
        lock_cls="bad" if locked else "ok",
        keys="sì" if inp["keys_recent"] else f"no (ultimo: {fmt_age(inp['last_key_age_s'])})",
        key_cls="bad" if inp["keys_recent"] else "ok",
        active="sì" if inp["any_recent"] else f"no (idle {fmt_age(inp['idle_s'])})",
        act_cls="bad" if inp["any_recent"] else "ok",
        idle=fmt_age(inp["idle_s"]),
        power=("rete" if power.get("ac_plugged") else "batteria") if power else "n/d",
        username=status.get("username") or "?",
        focused=focused_txt,
        n_windows=len(windows),
        windows_rows="".join(rows) or "<tr><td colspan=3>nessuna finestra</td></tr>",
        chart=history_chart_html(day),
        ts=status["timestamp"],
        version=status.get("version", "?"),
    )


def history_chart_html(day=None):
    """Grafico SVG della cronologia (barre per applicazione) + scelta giorno."""
    try:
        with STATE.lock:
            data = STATE.history.day_dict(time.time(), day)
        return winhist.chart_section_html(data, day)
    except Exception:
        return '<p style="color:#777">grafico non disponibile</p>'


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

        path = self.path.split("?")[0]
        self.query_day = None
        if "?" in self.path:
            from urllib.parse import parse_qs, urlparse
            self.query_day = winhist.valid_day(
                parse_qs(urlparse(self.path).query).get("day", [None])[0])
        if path == "/history":
            with STATE.lock:
                data = STATE.history.day_dict(time.time(), self.query_day)
            body = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        status = build_status(STATE)
        body = json.dumps(status, ensure_ascii=False).encode("utf-8")
        if path == "/status" or self.headers.get("Accept", "").startswith("application/json"):
            ctype = "application/json; charset=utf-8"
        else:
            body = render_html(status, day=self.query_day).encode("utf-8")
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
    global STATE
    parser = argparse.ArgumentParser(description="Agente stato laptop per LAN")
    parser.add_argument("--port", type=int, default=8450)
    parser.add_argument("--token", default=None, help="richiede token in query o header X-Token")
    parser.add_argument("--hide-titles", action="store_true",
                        help="non pubblica i titoli delle finestre (privacy)")
    args = parser.parse_args()
    global HIDE_TITLES
    HIDE_TITLES = args.hide_titles

    if os.name != "nt":
        print("Questo agente funziona solo su Windows.", file=sys.stderr)
        raise SystemExit(1)

    global OWN_SESSION
    OWN_SESSION = own_session_id()

    STATE = State()
    agent_log(f"avvio agente v{VERSION} (sessione {OWN_SESSION}, porta {args.port})")
    threading.Thread(target=safe_thread(power_window_thread, "power_window"), args=(STATE,), daemon=True).start()
    threading.Thread(target=safe_thread(keyboard_hook_thread, "keyboard_hook"), args=(STATE,), daemon=True).start()
    threading.Thread(target=safe_thread(mouse_poller_thread, "mouse_poller"), args=(STATE,), daemon=True).start()
    threading.Thread(target=safe_thread(console_watcher_thread, "console_watcher"), args=(STATE,), daemon=True).start()
    threading.Thread(target=safe_thread(discovery_thread, "discovery"), args=(args.port,), daemon=True).start()
    threading.Thread(target=safe_thread(settle_watcher_thread, "settle"), args=(STATE,), daemon=True).start()
    threading.Thread(target=safe_thread(history_thread, "history"), args=(STATE,), daemon=True).start()

    Handler.token = args.token
    threading.Thread(target=safe_thread(http_lifecycle_thread, "http_lifecycle"), args=(args.port,), daemon=True).start()
    safe_thread(idle_wait_thread, "idle")()


if __name__ == "__main__":
    main()
