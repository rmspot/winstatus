"""Cronologia per-applicazione multiplo-giorni + grafico SVG timeline.

Usato da winstatus_agent.py (registrazione campioni + endpoint /history +
grafico nella pagina 8451) e da winstatus_service.py (grafico nella pagina
8450). Solo stdlib, senza dipendenze da Windows: la registrazione avviene
nell'agente, il modulo si limita a fondere i campioni in segmenti e a
disegnare il grafico.

Modello in memoria:
    days["YYYY-MM-DD"][exe] = [[inizio_epoch, fine_epoch, stato], ...]
stato: "focused" | "fullscreen" | "maximized" | "normal" | "minimized"
"""

import html
import json
import re
import time

SAMPLE_S = 2.0        # cadenza di campionamento delle finestre
GAP_S = 6.0           # gap massimo per fondere due campioni consecutivi
MAX_APPS = 40         # applicazioni tenute per giorno
MAX_SEGMENTS = 4000   # segmenti massimi per applicazione
MAX_DAYS = 30         # giorni di cronologia conservati
MAX_ROWS = 25         # righe mostrate nel grafico (le più usate)
DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

STATE_RANK = {"focused": 4, "fullscreen": 3, "maximized": 2, "normal": 1, "minimized": 0,
              "active": 5}
STATE_COLORS = {
    "focused": "#7C6",      # verde
    "fullscreen": "#4bc",   # teal
    "maximized": "#68f",    # blu
    "normal": "#89b",       # grigio-blu
    "minimized": "#555",    # grigio scuro
    "active": "#e55",       # rosso: attività di mouse/tastiera
}
STATE_IT = {
    "focused": "con focus",
    "fullscreen": "fullscreen",
    "maximized": "ingrandita",
    "normal": "finestra",
    "minimized": "ridotta a icona",
    "active": "mouse/tastiera",
}
INPUT_ROW_LABEL = "Mouse/Tastiera"


def midnight_epoch(now=None):
    """Epoch della mezzanotte locale del giorno di `now`."""
    now = time.time() if now is None else now
    lt = time.localtime(now)
    return time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))


def day_midnight(day):
    """Epoch della mezzanotte locale del giorno 'YYYY-MM-DD' (None se invalido)."""
    if not DAY_RE.match(day or ""):
        return None
    try:
        return time.mktime(time.strptime(day + " 00:00", "%Y-%m-%d %H:%M"))
    except ValueError:
        return None


def valid_day(day):
    return day if (day and DAY_RE.match(day)) else None


def best_states(windows):
    """Da una lista di finestre ({exe, state, ...}) al miglior stato per exe."""
    best = {}
    for w in windows:
        exe = w.get("exe") or "?"
        rank = STATE_RANK.get(w.get("state"), 0)
        cur = best.get(exe)
        if cur is None or rank > STATE_RANK.get(cur, 0):
            best[exe] = w.get("state", "normal")
    return best


class History:
    """Cronologia degli ultimi MAX_DAYS giorni; registra nel giorno corrente."""

    def __init__(self):
        self.days = {}  # "YYYY-MM-DD" -> {exe: [[s, e, stato], ...]}
        self._today = time.strftime("%Y-%m-%d")

    @property
    def today(self):
        return self._today

    def available_days(self):
        return sorted(self.days.keys())

    def record(self, now, app_states):
        """Registra i campioni {exe: stato} osservati all'istante `now`."""
        today = time.strftime("%Y-%m-%d", time.localtime(now))
        if today != self._today:
            self._today = today
            self._prune()
        day = self.days.setdefault(today, {})
        for exe, state in app_states.items():
            segs = day.setdefault(exe, [])
            if segs and segs[-1][2] == state and now - segs[-1][1] <= GAP_S:
                segs[-1][1] = now
            else:
                segs.append([now, now, state])
                if len(segs) > MAX_SEGMENTS:
                    del segs[0]
        # ricentra: le app con più tempo restano, il surplus esce gradualmente
        if len(day) > MAX_APPS:
            ranked = sorted(day.items(),
                            key=lambda kv: -sum(s[1] - s[0] for s in kv[1]))
            self.days[today] = dict(ranked[:MAX_APPS])

    def _prune(self):
        """Tiene gli ultimi MAX_DAYS giorni (e scarta i giorni vuoti)."""
        days = self.available_days()
        for d in days:
            if not self.days[d] and d != self._today:
                del self.days[d]
        days = self.available_days()
        for d in days[:-MAX_DAYS] if len(days) > MAX_DAYS else []:
            del self.days[d]

    def day_dict(self, now, day=None):
        """Snapshot del giorno richiesto (default: oggi) per /history e il grafico.

        Oggi: asse temporale da mezzanotte a ora. Giorni passati: giornata intera.
        """
        day = valid_day(day) or self._today
        m0 = midnight_epoch(now) if day == self._today else (day_midnight(day) or midnight_epoch(now))
        end = now if day == self._today else m0 + 86400
        apps = []
        for exe, segs in self.days.get(day, {}).items():
            visible = [s for s in segs if s[1] >= m0 and s[0] <= end]
            if not visible:
                continue
            total = sum(s[1] - s[0] for s in visible)
            apps.append({
                "exe": exe,
                "segments": [[round(s[0], 1), round(s[1], 1), s[2]] for s in visible],
                "total_s": round(total, 1),
            })
        apps.sort(key=lambda a: -a["total_s"])
        return {"date": day, "available_days": self.available_days(),
                "from": round(m0, 1), "to": round(end, 1), "apps": apps}

    # compatibilità col nome usato nelle prime versioni
    def to_dict(self, now):
        return self.day_dict(now)

    def save(self, path):
        self._prune()
        try:
            with open(path, "w", encoding="utf-8") as fh:
                json.dump({"version": 2, "days": self.days}, fh)
            return True
        except OSError:
            return False

    def load(self, path):
        """Carica la cronologia (nuovo formato multi-giorno; accetta anche il
        vecchio formato a giorno singolo)."""
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            return False
        days = data.get("days") if isinstance(data, dict) else None
        if days is None and isinstance(data, dict) and isinstance(data.get("apps"), dict):
            # vecchio formato: {"date": ..., "apps": {exe: {"segments": [...]}}}
            apps = {}
            for exe, entry in data["apps"].items():
                segs = (entry or {}).get("segments") if isinstance(entry, dict) else None
                if segs:
                    apps[exe] = [list(s) for s in segs]
            days = {data.get("date", self._today): apps} if apps else {}
        if not isinstance(days, dict):
            return False
        clean = {}
        for d, day_apps in days.items():
            if not DAY_RE.match(str(d)) or not isinstance(day_apps, dict):
                continue
            clean[d] = {str(exe): [list(s) for s in segs if isinstance(s, (list, tuple)) and len(s) >= 3]
                        for exe, segs in day_apps.items() if isinstance(segs, list)}
        self.days = clean
        self._prune()
        return True


def _hhmm(t):
    lt = time.localtime(t)
    return f"{lt.tm_hour:02d}:{lt.tm_min:02d}"


def fmt_dur(seconds):
    """Durata compatta: 45s, 12m, 2h05, 1g 3h."""
    s = int(seconds)
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m"
    if s < 86400:
        return f"{s // 3600}h{s % 3600 // 60:02d}"
    return f"{s // 86400}g {s % 86400 // 3600}h"


def _state_totals(segments):
    """{stato: secondi totali} dai segmenti di un'app."""
    tot = {}
    for s, e, st in segments:
        tot[st] = tot.get(st, 0) + max(0.0, e - s)
    return tot


def totals_html(hist):
    """Tabella dei totali del giorno per stato + fuso orario del PC."""
    per_state = {}
    for app in hist.get("apps", []):
        for st, secs in _state_totals(app["segments"]).items():
            per_state[st] = per_state.get(st, 0) + secs
    if not per_state:
        return ""
    rows = "".join(
        f'<tr><td><span style="color:{STATE_COLORS.get(st, "#777")};">&#9632;</span> '
        f'{html.escape(STATE_IT.get(st, st))}</td><td style="text-align:right">{fmt_dur(secs)}</td></tr>'
        for st, secs in sorted(per_state.items(), key=lambda kv: -kv[1])
    )
    tz = time.strftime("%Z") or "ora locale"
    return (f'<h3 style="margin-bottom:4px">Totali del giorno ({html.escape(hist.get("date", ""))})</h3>'
            f'<table>{rows}</table>'
            f'<p style="color:#777;font-size:11px;margin:4px 0">Orario nel fuso del PC monitorato: '
            f'{html.escape(tz)}</p>')


def render_svg(hist, width=880):
    """Grafico SVG: righe = applicazioni, barre = segmenti colorati per stato.

    Ascisse: da mezzanotte a fine periodo (ora per oggi, 24:00 per gli altri
    giorni). Pure string, nessun JavaScript.
    """
    m0, now = hist.get("from", 0), hist.get("to", time.time())
    span = max(now - m0, 120.0)
    label_w = 140
    totals_w = 190
    chart_w = width - label_w - totals_w - 12
    apps = hist.get("apps", [])[:MAX_ROWS]
    row_h, gap, top = 14, 3, 34
    height = top + max(len(apps), 1) * (row_h + gap) + 20

    def x(t):
        return label_w + (t - m0) / span * chart_w

    out = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
           f'style="background:#181818;border-radius:6px;font-family:Segoe UI,sans-serif">']

    # griglia oraria + etichette (ogni ora se c'è spazio, altrimenti ogni 2)
    step_h = 1 if chart_w / max(span / 3600.0, 1) >= 34 else 2
    t = m0
    while t <= now:
        xx = x(t)
        out.append(f'<line x1="{xx:.1f}" y1="{top-6}" x2="{xx:.1f}" y2="{height-16}" stroke="#2a2a2a"/>')
        lt = time.localtime(t)
        out.append(f'<text x="{xx:.1f}" y="{top-10}" fill="#888" font-size="10" text-anchor="middle">'
                   f'{lt.tm_hour:02d}</text>')
        t += step_h * 3600
    # linea "adesso" solo per il giorno corrente
    if span < 86300:
        out.append(f'<line x1="{x(now):.1f}" y1="{top-6}" x2="{x(now):.1f}" y2="{height-16}" '
                   f'stroke="#e66" stroke-dasharray="3,3"/>')
        out.append(f'<text x="{x(now)+4:.1f}" y="{top-10}" fill="#e66" font-size="10">ora</text>')

    for i, app in enumerate(apps):
        y = top + i * (row_h + gap)
        out.append(f'<text x="4" y="{y + 11}" fill="#ccc" font-size="11">{html.escape(app["exe"])}</text>')
        for s, e, st in app["segments"]:
            x1 = x(s)
            x2 = max(x(e), x1 + 1.0)
            color = STATE_COLORS.get(st, "#777")
            tip = f'{html.escape(app["exe"])}  {_hhmm(s)}\u2013{_hhmm(e)}  ({STATE_IT.get(st, st)})'
            out.append(f'<rect x="{x1:.1f}" y="{y}" width="{x2 - x1:.1f}" height="{row_h}" '
                       f'fill="{color}" rx="1"><title>{tip}</title></rect>')
        # totali per stato a destra della riga (solo stati effettivamente presenti)
        tot = _state_totals(app["segments"])
        if tot:
            tx = label_w + chart_w + 10
            parts = [f'<text x="{tx}" y="{y + 11}" font-size="11">']
            first = True
            for st, secs in sorted(tot.items(), key=lambda kv: -kv[1]):
                sep = "" if first else ' <tspan fill="#666">&#183;</tspan> '
                first = False
                color = STATE_COLORS.get(st, "#777")
                parts.append(f'{sep}<tspan fill="{color}">{fmt_dur(secs)}</tspan>')
            parts.append("</text>")
            out.append("".join(parts))

    if not apps:
        out.append(f'<text x="{label_w}" y="{top + 8}" fill="#777" font-size="12">'
                   f'nessuna attività registrata questo giorno</text>')
    out.append("</svg>")
    return "".join(out)


LEGEND_HTML = (
    '<p style="color:#777;font-size:12px;margin:4px 0">'
    + " ".join(f'<span style="color:{c};">&#9632;</span> {html.escape(STATE_IT[s])}'
               for s, c in STATE_COLORS.items())
    + "</p>"
)


def day_nav_html(hist, current=None):
    """Navigazione tra i giorni disponibili: link relativi '?day=YYYY-MM-DD'."""
    days = hist.get("available_days") or ([hist.get("date")] if hist.get("date") else [])
    if not days:
        return ""
    current = current or hist.get("date")
    parts = ['<p style="font-size:12px;margin:4px 0">Giorni: ']
    for d in days:
        label = f"{d[8:10]}/{d[5:7]}"
        if d == current:
            parts.append(f"<b>{label}</b> ")
        else:
            parts.append(f'<a href="?day={d}" style="color:#7C6">{label}</a> ')
    parts.append("</p>")
    return "".join(parts)


def chart_section_html(hist, day=None):
    """Sezione completa del grafico: navigazione giorni + SVG + totali."""
    if hist is None:
        return '<p style="color:#777">grafico non disponibile</p>'
    try:
        return day_nav_html(hist, day) + LEGEND_HTML + render_svg(hist) + totals_html(hist)
    except Exception:
        return '<p style="color:#777">grafico non disponibile</p>'
