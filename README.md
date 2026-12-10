# winstatus — stato di un laptop Windows via LAN

Sai in tempo reale se un altro laptop sulla stessa rete ha:

1. **il coperchio chiuso** (evento `GUID_LIDSWITCH_STATE_CHANGE` di Windows)
2. **lo schermo spento** (evento `GUID_CONSOLE_DISPLAY_STATE`: acceso / spento / attenuato)
3. **tasti premuti** di recente (hook tastiera a basso livello, solo il *tempo* dell'ultimo tasto — mai il contenuto)
4. **mouse mosso o tasti premuti** (polling cursore + `GetLastInputInfo`)
5. **tabella delle applicazioni utente attive** con stato (ridotta a icona / finestra /
   ingrandita / fullscreen) e **applicazione con il focus** (EnumWindows + DWM)
6. **utente corrente** connesso (nome utente Windows)

In più: sessione bloccata (Win+L), utente connesso sì/no, alimentazione rete/batteria,
inattività. Il client unisce automaticamente le due componenti qui sotto.

## Com'è fatto

| Componente | Dove gira | Porta | A cosa serve |
|---|---|---|---|
| `winstatus_service.py` | laptop **monitorato**, attività SYSTEM al **boot** (sessione 0) | TCP 8450 | coperchio, schermo, alimentazione, utente connesso — **attivo anche alla schermata di login** |
| `winstatus_agent.py` | laptop monitorato, all'**accesso di qualsiasi utente** | TCP 8451 | tasti, mouse, blocco sessione (richiede la sessione interattiva) |
| `watchdog.py` | laptop monitorato | — | riavvia l'agente di sessione se crasha (backoff 2→60 s) |
| `install_task.py` | laptop monitorato | — | registra entrambe le attività + riavvio automatico |
| `check_status.py` | qualsiasi laptop (solo Python stdlib) | — | client: interroga 8450+8451 e unisce i risultati |
| `setup_firewall.bat` | laptop monitorato | — | apre le porte 8450-8451/TCP e 8451/UDP (rete privata) |

Perché due componenti: la lettura di tasti e mouse è possibile solo nella
sessione interattiva di un utente; coperchio e schermo si possono leggere
anche da servizio di sistema, prima che qualcuno faccia l'accesso.

## Installazione sul laptop monitorato (Windows)

1. Installa **Python 3.9+** da [python.org](https://www.python.org/downloads/) spuntando *"Add python.exe to PATH"*.
2. Copia i file in una cartella, ad esempio `C:\winstatus`.
3. Esegui **`setup_firewall.bat`** come amministratore.
4. In un terminale **come amministratore**:

   ```bat
   cd C:\winstatus
   python install_task.py
   ```

   Crea due attività pianificate:
   - **WinStatusAgentCore** — parte al boot come SYSTEM, 20 s dopo l'avvio;
   - **WinStatusAgent** — parte all'accesso di qualsiasi utente;
   - entrambe vengono riavviate entro 1 minuto se crashano (il watchdog
     interno usa inoltre backoff 2 s → 60 s); le istanze doppie escono subito.

   Il **servizio (8450) parte subito** dopo l'installazione; l'**agente di
   sessione (8451) parte al prossimo accesso**: per attivarlo subito
   **disconnettiti e riaccedi** (oppure riavvia il PC). Un avvio manuale
   dell'attività girerebbe fuori dalla sessione interattiva e non potrebbe
   leggere tastiera/mouse/finestre.

   Parametri opzionali passati a entrambe: `python install_task.py --token "frase segreta"`.
   Rimozione: `python install_task.py --uninstall`.

5. Aggiornamento di una vecchia installazione: `git pull` poi
   `python install_task.py` di nuovo (sovrascrive le attività).

## Uso dall'altro laptop

```bash
python check_status.py --discover               # trova automaticamente i laptop con winstatus
python check_status.py 192.168.1.50             # stato completo (unisce servizio + sessione)
python check_status.py 192.168.1.50 --watch 2   # aggiorna ogni 2 s
python check_status.py 192.168.1.50 --window 10 # "premuti/attivo" = ultimi 10 s
python check_status.py 192.168.1.50 --token "frase segreta"
```

La tabella delle finestre mostra (per l'agente di sessione, porta 8451):
stato, eseguibile e titolo; per privacy puoi avviare l'agente con `--hide-titles`
(es. `python install_task.py --hide-titles`) per pubblicare solo app e stato.

Esempio di output:

```
Host                : DESKTOP-ABC123
1) Coperchio        : aperto
2) Schermo          : acceso
   Utente connesso  : sì
   Sessione bloccata: no
3) Tasti            : non premuti da 2 min fa
4) Mouse o tastiera : inattivo da 2 min fa
   Ultimo tasto     : 2 min fa
   Ultimo mouse     : 35 s fa
Alimentazione       : rete (100%)
```

Pagine web (aggiornamento ogni 2 s):
- `http://IP:8450/` — coperchio/schermo/alimentazione (sempre disponibile) +,
  dopo l'accesso utente, anche sessione (utente corrente, tasti, mouse),
  tabella delle **applicazioni attive** con app in primo piano e **grafico
  timeline del giorno**: la pagina del servizio interroga da sola l'agente di
  sessione in locale (porta configurabile con `--agent-port`, default 8451).
  Se l'agente di sessione non è attivo compare una nota al posto della tabella.
- `http://IP:8451/` — pagina dell'agente di sessione: stessi dati (input,
  utente, applicazioni, grafico); esiste solo dopo l'accesso utente.

## Grafico "Attività" (ultimi 30 giorni)

L'agente di sessione **campiona le finestre ogni 2 s**, indipendentemente dal
fatto che qualcuno stia guardando la pagina, e mantiene la cronologia degli
**ultimi 30 giorni**: una riga per applicazione (ordinate per uso totale del
giorno), barre colorate per stato (focus = verde, fullscreen = teal,
ingrandita = blu, finestra = grigio-blu, ridotta a icona = grigio scuro,
**attività di mouse/tastiera = rosso**: riga "Mouse/Tastiera" con segmenti
rossi negli istanti con input recente, cioè idle ≤ 5 s). A **destra di ogni
riga** i totali del giorno per stato (colorati), e **sotto il grafico** la
tabella dei **totali complessivi** per stato con il fuso orario del PC
monitorato (tutti gli orari del grafico sono nel fuso del PC monitorato).
Ascisse dalla mezzanotte (a "ora" per il giorno corrente, a mezzanotte per i
giorni passati). Sopra il grafico i **link dei giorni disponibili**
(`?day=AAAA-MM-GG` — la scelta resta attiva anche con l'auto-refresh ogni 2 s).
Passando il mouse su una barra compare l'intervallo esatto. I dati sono
salvati in `%LOCALAPPDATA%\winstatus-agent\history.json` (ogni ~30 s) e
sopravvivono ai riavvii dell'agente; oltre 30 giorni i più vecchi vengono
eliminati al salvataggio. Non viene registrato nulla mentre la sessione è
bloccata o non è quella attiva (cambio utente): nel grafico compaiono solo
buchi. Il JSON completo è su `http://IP:8451/history` (giorno corrente) o
`http://IP:8451/history?day=AAAA-MM-GG`.

## Note importanti

- **Coperchio chiuso + sospensione**: se Windows va in sospensione alla
  chiusura del coperchio, il laptop smette di rispondere alla rete. Per
  monitorarlo a coperchio chiuso imposta *Impostazioni → Sistema →
  Alimentazione → "Alla chiusura del coperchio: Non eseguire alcuna azione"*,
  oppure da un terminale **amministratore** sul laptop monitorato:

  ```bat
  powercfg /setacvalueindex SCHEME_CURRENT SUB_BUTTONS LIDACTION 0
  powercfg /setdcvalueindex SCHEME_CURRENT SUB_BUTTONS LIDACTION 0
  powercfg /setactive SCHEME_CURRENT
  ```

  Verifica con `powercfg /query SCHEME_CURRENT SUB_BUTTONS LIDACTION`:
  l'indice attivo deve essere `0x00000000` sia su AC che su DC.
  Se resta attiva anche la sospensione per inattività, il laptop si spegne
  comunque dalla rete dopo il timeout configurato in Impostazioni → Alimentazione.
- **Verifica versione deployata**: in fondo a entrambe le pagine web è
  indicata la versione (`versione servizio` / `versione agente`), e il JSON
  contiene il campo `version`. Dopo un aggiornamento confrontala con
  `VERSION` nel codice: se differisce, il `git pull` + reinstallazione delle
  attività non è stato applicato.
- **Prima dell'accesso utente**: coperchio, schermo e alimentazione sono
  comunque visibili (servizio di sistema sulla 8450); tasti/mouse risultano
  "n/d" finché un utente non accede (limite di Windows, non del tool).
- **Ripresa dal sospendi**: alla riapertura del coperchio Windows riconsegna
  gli eventi in disordine (spesso "chiuso" stale *dopo* la riapertura vera).
  A ogni ripresa l'agente apre una **finestra di assestamento di 10 s**:
  gli eventi di quel periodo vengono raccolti senza applicarli, poi si decide
  una sola volta. Se concordano si applica quel valore; se sono in conflitto e
  nel frattempo il PC non si è risospeso, vince il valore coerente con una
  macchina sveglia (coperchio **aperto**, schermo **acceso**). Con la
  sospensione alla chiusura del coperchio attiva, quindi, dopo la riapertura
  il browser mostra "coperchio: aperto" entro ~10 s.
- **Stato iniziale**: coperchio e schermo si aggiornano per evento; l'ultimo
  stato noto resta salvato (`%PROGRAMDATA%\winstatus-agent\service_state.json`
  per il servizio, `%LOCALAPPDATA%\winstatus-agent\state.json` per l'agente).
- **Permessi**: l'agente di sessione gira come utente normale; l'hook tastiera
  non legge *cosa* digiti, solo *quando* viene premuto un tasto.
- **Sicurezza**: pensato per la rete di casa; usa `--token` se sulla LAN ci
  sono altri dispositivi. Le porte sono aperte solo per il profilo di rete
  *privata*.
- **Log e diagnostica**: `%LOCALAPPDATA%\winstatus-agent\watchdog.log`
  (agente di sessione, ultime 200 righe). Verifica attività:
  `schtasks /Query /TN WinStatusAgentCore /V` e `schtasks /Query /TN WinStatusAgent /V`.
- **Cambio utente rapido**: ogni sessione ha il suo agente, ma la porta 8451
  è una sola: la tiene **l'agente della sessione attiva sulla console**. Quando
  l'utente attivo cambia (cambio utente rapido o blocco/sblocco con altro
  account), l'agente in background rilascia la porta e quello della sessione
  appena attivata la occupa (entro ~2-4 s). Così la pagina mostra sempre i
  dati dell'utente realmente al PC. Limite: con una sessione **RDP** l'agente
  non è mai "console attiva", quindi input/finestre non sono pubblicati via
  RDP (coperchio/schermo restano disponibili sulla 8450).
