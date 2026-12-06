#!/usr/bin/env python3
"""Client per winstatus: interroga un laptop Windows sulla stessa LAN.

Interroga entrambe le componenti e unisce i risultati:
  - porta 8450: servizio di sistema (coperchio, schermo, alimentazione) — attivo dal boot
  - porta 8451: agente di sessione (tasti, mouse, blocco sessione) — attivo dopo l'accesso

Uso:
    python check_status.py --discover          # trova i laptop sulla rete
    python check_status.py 192.168.1.50        # interroga un host specifico
    python check_status.py 192.168.1.50 --window 10 --json --watch 2
"""

import argparse
import json
import socket
import sys
import time
import urllib.request

DISCOVERY_PORT = 8451
DISCOVERY_PING = b"WINSTATUS_DISCOVER_V1"
DEFAULT_PORTS = (8450, 8451)


def discover(timeout=1.5):
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    sock.settimeout(0.2)
    found = {}
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            sock.sendto(DISCOVERY_PING, ("255.255.255.255", DISCOVERY_PORT))
        except OSError:
            pass
        try:
            while True:
                data, addr = sock.recvfrom(1024)
                reply = json.loads(data.decode("utf-8"))
                found.setdefault(addr[0], reply)
        except socket.timeout:
            pass
        except (OSError, ValueError):
            pass
    sock.close()
    return found


def fetch(host, port, token, timeout=4.0):
    url = f"http://{host}:{port}/status"
    if token:
        url += f"?token={token}"
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def fetch_merged(host, ports, token, timeout=4.0):
    """Interroga le porte e unisce servizio (sessione 0) e agente di sessione."""
    responses = []
    for port in ports:
        try:
            responses.append(fetch(host, port, token, timeout))
        except Exception:
            pass
    if not responses:
        return None
    service = next((s for s in responses if s.get("role") == "service"), None)
    session = next((s for s in responses if s.get("role") == "session"), None)
    if service is None and session is None:
        session = responses[0]  # versione precedente, senza campo role

    base = session or service
    merged = dict(base)

    # coperchio/schermo/alimentazione: il servizio di sistema è più affidabile,
    # ma solo quando il suo valore è noto (altrimenti vince il dato dell'agente)
    def known_display(d):
        return bool(d) and d.get("state") is not None

    def known_lid(d):
        return bool(d) and d.get("closed") is not None

    for key, known in (("lid", known_lid), ("display", known_display)):
        svc_val = service.get(key) if service else None
        ses_val = session.get(key) if session else None
        if svc_val is not None:
            merged[key] = svc_val
        if known(ses_val) and not known(merged.get(key)):
            merged[key] = ses_val
    if service and service.get("power"):
        merged["power"] = service["power"]

    # input e blocco sessione: solo dall'agente di sessione
    merged["input"] = session.get("input") if session else None
    merged["session_locked"] = session.get("session_locked") if session else None
    merged["user_logged_in"] = service.get("user_logged_in") if service else None
    merged["username"] = session.get("username") if session else None
    merged["focused"] = session.get("focused") if session else None
    merged["windows"] = session.get("windows") if session else None
    merged["hostname"] = (service or session or {}).get("hostname", "?")
    versions = [f"{s['role']}: v{s['version']}" for s in (service, session) if s and s.get("version")]
    merged["versions"] = versions
    return merged


def fmt_age(seconds):
    if seconds is None:
        return "sconosciuto"
    if seconds < 1:
        return "adesso"
    if seconds < 60:
        return f"{seconds:.0f} s fa"
    if seconds < 3600:
        return f"{seconds / 60:.0f} min fa"
    return f"{seconds / 3600:.1f} h fa"


STATE_IT = {
    "focused": "FOCUS",
    "fullscreen": "fullscreen",
    "maximized": "ingrandita",
    "normal": "finestra",
    "minimized": "ridotta a icona",
}


def print_windows(status, max_rows=15):
    windows = status.get("windows") or []
    focused = status.get("focused")
    if focused:
        print(f"In primo piano     : {focused['exe']} — {focused['title'] or '(senza titolo)'}")
    if not windows:
        print("Finestre           : n/d (nessun utente connesso o agente di sessione non attivo)")
        return
    print(f"Finestre aperte ({len(windows)}):")
    for w in windows[:max_rows]:
        mark = ">" if w["focused"] else " "
        print(f" {mark} {STATE_IT.get(w['state'], w['state']):16} {w['exe']:24} {w['title'] or '(senza titolo)'}")
    if len(windows) > max_rows:
        print(f"   ... e altre {len(windows) - max_rows} finestre")


def print_status(status, window):
    lid = status["lid"]["closed"]
    display = status["display"]["state"]
    inp = status["input"]
    locked = status["session_locked"]
    power = status.get("power") or {}
    user = status.get("user_logged_in")

    lid_txt = "CHIUSO" if lid else ("aperto" if lid is not None else "sconosciuto (nessun evento dall'avvio)")
    disp_txt = {"on": "acceso", "off": "SPENTO", "dim": "attenuato"}.get(display, "sconosciuto")

    print(f"Host                : {status['hostname']}")
    versions = status.get("versions") or ([f"v{status['version']}"] if status.get("version") else [])
    if versions:
        print(f"Versione agenti     : {', '.join(versions)}")
    print(f"1) Coperchio        : {lid_txt}")
    print(f"2) Schermo          : {disp_txt}")
    if user is not None:
        print(f"   Utente connesso  : {'sì' if user else 'no (schermata di login)'}")
    if status.get("username"):
        print(f"   Utente corrente  : {status['username']}")
    if locked is not None:
        print(f"   Sessione bloccata: {'sì' if locked else 'no'}")
    if inp:
        if inp.get("last_key_age_s") is not None and inp["last_key_age_s"] <= window:
            keys_txt = f"premuti negli ultimi {window:.0f} s"
        else:
            keys_txt = f"non premuti da {fmt_age(inp.get('last_key_age_s'))}"
        idle = inp.get("idle_s")
        active_txt = "attivo" if idle is not None and idle <= window else f"inattivo da {fmt_age(idle)}"
        print(f"3) Tasti            : {keys_txt}")
        print(f"4) Mouse o tastiera : {active_txt}")
        print(f"   Ultimo tasto     : {fmt_age(inp.get('last_key_age_s'))}")
        print(f"   Ultimo mouse     : {fmt_age(inp.get('last_mouse_age_s'))}")
    else:
        print("3) Tasti            : n/d (nessun utente connesso o agente di sessione non attivo)")
        print("4) Mouse o tastiera : n/d (nessun utente connesso o agente di sessione non attivo)")
    if power:
        src = "rete" if power.get("ac_plugged") else "batteria"
        print(f"Alimentazione       : {src} ({power.get('battery_percent', '?')}%)")
    print_windows(status)


def main():
    parser = argparse.ArgumentParser(description="Interroga winstatus sulla LAN")
    parser.add_argument("host", nargs="?", help="IP del laptop da monitorare")
    parser.add_argument("--discover", action="store_true", help="cerca agenti sulla rete")
    parser.add_argument("--port", type=int, default=None,
                        help="interroga una sola porta (default: 8450 e 8451)")
    parser.add_argument("--token", default=None)
    parser.add_argument("--window", type=float, default=5.0,
                        help="finestra in secondi per 'premuti/attivo' (default 5)")
    parser.add_argument("--json", action="store_true", help="output JSON grezzo")
    parser.add_argument("--watch", type=float, default=None,
                        help="aggiorna ogni N secondi finché interrotto")
    args = parser.parse_args()

    ports = (args.port,) if args.port else DEFAULT_PORTS

    if args.discover or not args.host:
        print("Ricerca agenti sulla rete...")
        found = discover()
        if not found:
            print("Nessun agente trovato. Assicurati che le attività siano installate "
                  "(python install_task.py) e che il firewall consenta le porte 8450/8451.")
            sys.exit(1)
        for ip, info in found.items():
            print(f"  {ip}  ->  {info.get('hostname', '?')} (porta {info.get('port', '?')})")
        if not args.host:
            args.host = next(iter(found))
            print(f"Uso automaticamente {args.host}\n")

    try:
        while True:
            try:
                status = fetch_merged(args.host, ports, args.token)
            except Exception:
                status = None
            if status is None:
                print(f"Errore: nessuna risposta da {args.host} sulle porte {', '.join(map(str, ports))}.\n"
                      "Il laptop è spento, in sospensione, o le attività non sono installate.")
                sys.exit(2)
            if args.json:
                print(json.dumps(status, indent=2, ensure_ascii=False))
            else:
                print_status(status, args.window)
            if not args.watch:
                break
            time.sleep(args.watch)
            print("\n" + "-" * 50)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
