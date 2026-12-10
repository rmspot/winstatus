"""Cronologia per-applicazione del giorno + grafico SVG timeline.

Usato da winstatus_agent.py (registrazione campioni + endpoint /history +
grafico nella pagina 8451) e da winstatus_service.py (grafico nella pagina
8450). Solo stdlib, senza dipendenze da Windows: la registrazione avviene
nell'agente, il modulo si limita a fondere i campioni in segmenti e a
disegnare il grafico.

Modello dati:
    apps[exe] = {"segments": [[inizio_epoch, fine_epoch, stato], ...]}
stato: "focused" | "fullscreen" | "maximized" | "normal" | "minimized"
"""

import html
import time

SAMPLE_S = 2.0        # cadenza di campionamento delle finestre
GAP_S = 6.0           # gap massimo per fondere due campioni consecutivi
MAX_APPS = 40         # applicazioni tenute in cronologia
MAX_SEGMENTS = 4000   # segmenti massimi per applicazione
MAX_ROWS = 25         # righe mostrate nel grafico (le più usate)

STATE_RANK = {"focused": 4, "fullscreen": 3, "maximized": 2, "normal": 1, "minimized": 0}
STATE_COLORS = {
    "focused": "#7C6",      # verde
    "fullscreen": "#4bc",   # teal
    "maximized": "#68f",    # blu
    "normal": "#89b",       # grigio-blu
    "minimized": "#555",    # grigio scuro
}
STATE_IT = {
    "focused": "con focus",
    "fullscreen": "fullscreen",
    "maximized": "ingrandita",
    "normal": "finestra",
    "minimized": "ridotta a icona",
}


def midnight_epoch(now=None):
    """Epoch della mezzanotte locale del giorno di `now`."""
    now = time.time() if now is None else now
    lt = time.localtime(now)
    return time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))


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
    """Cronologia del giorno corrente: si azzera alla mezzanotte."""

    def __init__(self):
        self.today = time.strftime("%Y-%m-%d")
        self.apps = {}

    def record(self, now, app_states):
        """Registra i campioni {exe: stato} osservati all'istante `now`."""
        today = time.strftime("%Y-%m-%d", time.localtime(now))
        if today != self.today:
            self.today = today
            self.apps = {}
        for exe in list(self.apps.keys()):
            if len(self.apps) > MAX_APPS and exe not in app_states:
                del self.apps[exe]  # applicazioni non più presenti escono al prossimo giro
        for exe, state in app_states.items():
            entry = self.apps.setdefault(exe, {"segments": []})
            segs = entry["segments"]
            if segs and segs[-1][2] == state and now - segs[-1][1] <= GAP_S:
                segs[-1][1] = now
            else:
                segs.append([now, now, state])
                if len(segs) > MAX_SEGMENTS:
                    del segs[0]
        # ricentra: le app con più tempo restano, il surplus esce gradualmente
        if len(self.apps) > MAX_APPS:
            ranked = sorted(self.apps.items(),
                            key=lambda kv: -sum(s[1] - s[0] for s in kv[1]["segments"]))
            self.apps = dict(ranked[:MAX_APPS])

    def to_dict(self, now):
        """Snapshot per /history e per il grafico (solo segmenti di oggi)."""
        m0 = midnight_epoch(now)
        apps = []
        for exe, entry in self.apps.items():
            segs = [s for s in entry["segments"] if s[1] >= m0]
            if not segs:
                continue
            total = sum(s[1] - s[0] for s in segs)
            apps.append({
                "exe": exe,
                "segments": [[round(s[0], 1), round(s[1], 1), s[2]] for s in segs],
                "total_s": round(total, 1),
            })
        apps.sort(key=lambda a: -a["total_s"])
        return {"date": self.today, "from": round(m0, 1), "to": round(now, 1), "apps": apps}

    def save(self, path):
        import json
        try:
            with open(path, "w", encoding="utf-8") as fh:
                json.dump({"date": self.today, "apps": self.apps}, fh)
            return True
        except OSError:
            return False

    def load(self, path):
        """Ricarica la cronologia solo se è del giorno corrente."""
        import json
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if data.get("date") == self.today and isinstance(data.get("apps"), dict):
                self.apps = data["apps"]
                return True
        except (OSError, ValueError):
            pass
        return False


def _hhmm(t):
    lt = time.localtime(t)
    return f"{lt.tm_hour:02d}:{lt.tm_min:02d}"


def render_svg(hist, width=740, now=None):
    """Grafico SVG: righe = applicazioni, barre = segmenti colorati per stato.

    Ascisse: dalla mezzanotte al momento corrente. Pure string, nessuna JS.
    """
    now = time.time() if now is None else now
    m0 = midnight_epoch(now)
    span = max(now - m0, 120.0)
    label_w = 140
    chart_w = width - label_w - 12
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
    # linea "adesso"
    out.append(f'<line x1="{x(now):.1f}" y1="{top-6}" x2="{x(now):.1f}" y2="{height-16}" stroke="#e66" stroke-dasharray="3,3"/>')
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

    if not apps:
        out.append(f'<text x="{label_w}" y="{top + 8}" fill="#777" font-size="12">'
                   f'nessuna attività registrata oggi</text>')
    out.append("</svg>")
    return "".join(out)


LEGEND_HTML = (
    '<p style="color:#777;font-size:12px;margin:4px 0">'
    + " ".join(f'<span style="color:{c};">&#9632;</span> {html.escape(STATE_IT[s])}'
               for s, c in STATE_COLORS.items())
    + "</p>"
)
