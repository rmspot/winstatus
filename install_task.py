#!/usr/bin/env python3
"""Registra due attività pianificate Windows che tengono vivo winstatus.

1. WinStatusAgentCore   — SYSTEM, al BOOT: servizio di sistema (coperchio,
   schermo, alimentazione) sulla porta 8450, attivo anche prima dell'accesso.
2. WinStatusAgent       — all'ACCESSO di QUALSIASI utente: watchdog + agente
   di sessione (tasti/mouse/blocco) sulla porta 8451.

Riavvio automatico: se un watchdog crasha, Utilità di pianificazione lo
riavvia entro 1 minuto (fino a 999 volte); il watchdog riavvia l'agente
con backoff (2 s → 60 s).

Uso (da un terminale ESEGUIRO COME AMMINISTRATORE):
    python install_task.py               # installa e avvia subito
    python install_task.py --uninstall   # rimuove attività e processi
    python install_task.py --token "frase segreta"
"""

import ctypes
import os
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
WATCHDOG = os.path.join(HERE, "watchdog.py")
SERVICE = os.path.join(HERE, "winstatus_service.py")
USERS_GROUP_SID = "S-1-5-32-545"
SYSTEM_SID = "S-1-5-18"

SETTINGS = """    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <StartWhenAvailable>true</StartWhenAvailable>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <RestartOnFailure>
      <Interval>PT1M</Interval>
      <Count>999</Count>
    </RestartOnFailure>"""

CORE_XML = """<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <Triggers>
    <BootTrigger>
      <Enabled>true</Enabled>
      <Delay>PT20S</Delay>
    </BootTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      <UserId>{system_sid}</UserId>
      <RunLevel>HighestAvailable</RunLevel>
    </Principal>
  </Principals>
  <Settings>
{settings}
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>{pythonw}</Command>
      <Arguments>"{service}"{extra}</Arguments>
      <WorkingDirectory>{here}</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
"""

SESSION_XML = """<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <Triggers>
    <LogonTrigger>
      <Enabled>true</Enabled>
    </LogonTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      <GroupId>{group_sid}</GroupId>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
{settings}
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>{pythonw}</Command>
      <Arguments>"{watchdog}" --port 8451{extra}</Arguments>
      <WorkingDirectory>{here}</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
"""


def is_admin():
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def elevate():
    params = " ".join(f'"{a}"' for a in sys.argv[1:] if a != "--elevated")
    script = os.path.abspath(sys.argv[0])
    ret = ctypes.windll.shell32.ShellExecuteW(
        None, "runas", sys.executable, f'"{script}" {params}', None, 1
    )
    if ret <= 32:
        print("Impossibile ottenere i permessi di amministratore (annullato?).")
        sys.exit(1)
    sys.exit(0)


def pythonw_exe():
    exe = sys.executable
    candidate = os.path.join(os.path.dirname(exe), "pythonw.exe")
    return candidate if os.path.exists(candidate) else exe


def schtasks(*args):
    result = subprocess.run(["schtasks", *args], capture_output=True, text=True, errors="replace")
    if result.returncode != 0:
        print(f"schtasks {' '.join(args)} fallito:")
        print(result.stdout.strip())
        print(result.stderr.strip())
    return result.returncode == 0


def kill_agent_processes():
    script = (
        "Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -like '*winstatus_agent.py*' "
        "-or $_.CommandLine -like '*winstatus_service.py*' -or $_.CommandLine -like '*watchdog.py*' } | "
        "ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
    )
    subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script],
        capture_output=True, text=True, errors="replace",
    )


def create_task(name, xml):
    fd, xml_path = tempfile.mkstemp(suffix=".xml")
    with os.fdopen(fd, "w", encoding="utf-16") as fh:
        fh.write(xml)
    try:
        return schtasks("/Create", "/TN", name, "/XML", xml_path, "/F")
    finally:
        os.unlink(xml_path)


def uninstall():
    ok_core = schtasks("/Delete", "/TN", "WinStatusAgentCore", "/F")
    ok_sess = schtasks("/Delete", "/TN", "WinStatusAgent", "/F")
    kill_agent_processes()
    if ok_core or ok_sess:
        print("Attività rimosse e processi terminati.")
    else:
        print("Attività non trovate (forse già rimosse); processi terminati comunque.")


def install(extra_args):
    pythonw = pythonw_exe()
    if not os.path.exists(WATCHDOG) or not os.path.exists(SERVICE):
        print(f"watchdog.py o winstatus_service.py non trovati in {HERE}")
        sys.exit(1)
    extra = (" " + " ".join(extra_args)) if extra_args else ""

    ok_core = create_task("WinStatusAgentCore", CORE_XML.format(
        system_sid=SYSTEM_SID, settings=SETTINGS,
        pythonw=pythonw, service=SERVICE, extra=extra, here=HERE,
    ))
    ok_sess = create_task("WinStatusAgent", SESSION_XML.format(
        group_sid=USERS_GROUP_SID, settings=SETTINGS,
        pythonw=pythonw, watchdog=WATCHDOG, extra=extra, here=HERE,
    ))
    if not (ok_core or ok_sess):
        sys.exit(1)

    print("Attività pianificate create:")
    if ok_core:
        print("  WinStatusAgentCore : al BOOT (SYSTEM) → servizio di sistema, porta 8450")
    if ok_sess:
        print("  WinStatusAgent     : all'ACCESSO di qualsiasi utente → watchdog + agente di sessione, porta 8451")
    print("  Riavvio automatico: Utilità di pianificazione entro 1 min + watchdog con backoff")
    if ok_core and schtasks("/Run", "/TN", "WinStatusAgentCore"):
        print("Servizio di sistema avviato subito.")
    if ok_sess and schtasks("/Run", "/TN", "WinStatusAgent"):
        print("Agente di sessione avviato subito.")
    print("Log del watchdog (agente di sessione): %LOCALAPPDATA%\\winstatus-agent\\watchdog.log")


def main():
    args = sys.argv[1:]
    if "--uninstall" in args:
        if not is_admin():
            elevate()
        uninstall()
        return
    extra = [a for a in args if a != "--elevated"]
    if not is_admin():
        elevate()
    install(extra)


if __name__ == "__main__":
    main()
