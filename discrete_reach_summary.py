"""
Result overview for the Discrete Reaching assessment.

Shown when the assessment finishes. Contains:
  * ROM          - medio-lateral (ML) and anterior-posterior (AP) range of the
                   MLAP assessment the targets were derived from.
  * Overall      - mean speed, mean reach time and mean SPARC smoothness.
  * Star plot    - every reach drawn from Home (center) to where its target
                   spawned, with the reach number and mean speed at the target.
  * Reach cards  - one small card per reach (#1, #2, ... in spawn order) with
                   speed, reach time and SPARC.

Metric calculation (``compute_reach_metrics``) is separate from the widgets so
it can be tested without a GUI. No numpy: SPARC is computed in pure Python.
"""

import math
from datetime import datetime

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import (QColor, QFont, QFontMetricsF, QLinearGradient, QPainter, QPainterPath, QPen,
                           QPolygonF)
from PySide6.QtWidgets import (QFrame, QGraphicsDropShadowEffect, QHBoxLayout, QLabel,
                               QVBoxLayout, QWidget)

from discrete_reach_data import DiscreteReachTarget

_TIME_FMT = "%Y-%m-%d %H:%M:%S.%f"
_PEAK_TARGETS = (DiscreteReachTarget.TOP, DiscreteReachTarget.LEFT, DiscreteReachTarget.RIGHT)
_PEAK_NAMES = {t.name for t in _PEAK_TARGETS}

# One distinct color per reach number (cycled if there are more than 12).
_PALETTE = ["#1E88E5", "#E53935", "#43A047", "#FB8C00", "#8E24AA", "#00ACC1",
            "#D81B60", "#6D4C41", "#3949AB", "#7CB342", "#F4511E", "#546E7A"]


def _color(n: int) -> str:
    return _PALETTE[(n - 1) % len(_PALETTE)]


# --------------------------------------------------------------------------- #
# Metric calculation
# --------------------------------------------------------------------------- #
def _parse_time(value):
    try:
        return datetime.strptime(str(value), _TIME_FMT).timestamp()
    except (ValueError, TypeError):
        return None


def _speed_series(samples, smooth: int = 5):
    """Speed profile from (t, y, z) samples -> (times, speeds), lightly smoothed."""
    kept = []
    for s in samples:
        if not kept or s[0] - kept[-1][0] >= 0.004:  # drop near-duplicate timestamps
            kept.append(s)
    ts, vs = [], []
    for a, b in zip(kept, kept[1:]):
        dt = b[0] - a[0]
        ts.append((a[0] + b[0]) / 2)
        vs.append(math.hypot(b[1] - a[1], b[2] - a[2]) / dt)
    if smooth > 1 and len(vs) >= smooth:
        half = smooth // 2
        vs = [sum(vs[max(0, i - half):i + half + 1]) / len(vs[max(0, i - half):i + half + 1])
              for i in range(len(vs))]
    return ts, vs


def sparc(ts, vs, fs: float = 50.0, pad: int = 4, fc: float = 10.0, amp_th: float = 0.05):
    """SPARC smoothness (Balasubramanian et al. 2015) of a speed profile.

    Always <= 0; values closer to 0 mean a smoother movement. Returns None when
    the profile is too short to evaluate.
    """
    if len(vs) < 5:
        return None
    t0, t1 = ts[0], ts[-1]
    n = int((t1 - t0) * fs) + 1
    if n < 8:
        return None

    # Resample the speed profile to a uniform rate.
    u, j = [], 0
    for i in range(n):
        t = t0 + i / fs
        while j < len(ts) - 2 and ts[j + 1] < t:
            j += 1
        a, b = ts[j], ts[j + 1]
        w = 0.0 if b == a else min(max((t - a) / (b - a), 0.0), 1.0)
        u.append(vs[j] * (1 - w) + vs[j + 1] * w)

    # Magnitude spectrum (zero padded) up to fc, via a rotating phasor per bin.
    nfft = 1 << (math.ceil(math.log2(n)) + pad)
    df = fs / nfft
    kmax = int(fc / df)
    mags = []
    for k in range(kmax + 1):
        rot = complex(math.cos(-2 * math.pi * k / nfft), math.sin(-2 * math.pi * k / nfft))
        z, acc = 1 + 0j, 0j
        for x in u:
            acc += x * z
            z *= rot
        mags.append(abs(acc))
    if mags[0] <= 0:
        return None
    mf = [m / mags[0] for m in mags]
    last = max(i for i, m in enumerate(mf) if m >= amp_th)
    if last < 1:
        return None

    span = last * df
    return -sum(math.sqrt(((df) / span) ** 2 + (mf[i + 1] - mf[i]) ** 2) for i in range(last))


SETTLE_HOLD = 0.3   # s speed must stay below threshold to count as settled
SETTLE_TAIL = 0.25  # s of rest kept on the graph after settling


def compute_reach_metrics(dr_data, tolerance: float) -> dict:
    """Per-reach and overall metrics from the logged summary trajectory.

    A reach starts at the first MOVING_TO_TARGET sample of a trial (target
    shown) and ends at the first sample inside the target tolerance box.
    Reaches that never arrive (timeouts) are listed as not reached.

    * speed      = AVERAGE speed: path length during the reach / reach time  [m/s]
    * peak       = highest point of the speed profile                        [m/s]
    * reach time = spawn -> first entry into the target       [s]
    * SPARC      = smoothness of the speed profile between movement onset
                   (5% of peak speed) and arrival

    Returns {"reaches": [...in spawn order...], "overall": {...}}. Each reach is
    {"n", "target", "spawn", "points", "reached", "speed" (average), "peak",
    "time", "sparc", "profile" (times [s], speeds [m/s])}.
    """
    groups = {}
    for row in dr_data.summary_trajectory:
        if row.get("Target", "") in _PEAK_NAMES:
            groups.setdefault((row["Target"], row.get("Trial_Number", "")), []).append(row)

    reaches = []
    for (name, _), rows in groups.items():
        target = DiscreteReachTarget[name]
        spawn = dr_data.target_positions.get(target)
        moving = [r for r in rows if str(r.get("MoveStates", "")).startswith("MOVING_TO_TARGET")]
        if not moving or spawn is None:
            continue

        # Everything logged for this trial, from spawn until the hold finished, so
        # the velocity profile runs on until the arm is at rest (speed ~ 0).
        trial_rows = [r for r in rows if str(r.get("MoveStates", "")).startswith(
            ("MOVING_TO_TARGET", "IN_TARGET", "HOLD_STABILIZING", "HOLDING"))]

        samples, full, arrived_at, arrived_idx = [], [], None, None
        for r in trial_rows:
            y, z, t = r.get("EndPointYPlane"), r.get("EndPointZPlane"), _parse_time(r.get("SystemTime"))
            if y is None or z is None or t is None:
                continue
            full.append((t, y, z))
            if arrived_at is None and abs(y - spawn[0]) < tolerance and abs(z - spawn[1]) < tolerance:
                arrived_at = t
                arrived_idx = len(full)  # samples up to and including arrival
        samples = full[:arrived_idx] if arrived_idx else full

        reach = {"n": len(reaches) + 1, "target": target, "spawn": spawn,
                 "points": [(s[1], s[2]) for s in samples],
                 "reached": False, "speed": None, "time": None, "sparc": None,
                 "peak": None, "profile": None}

        # Speed profile from spawn until the trial finished (arm at rest).
        ts, vs = _speed_series(full) if len(full) >= 2 else ([], [])
        settle = None
        if vs:
            # Stop the profile where the arm has settled: after the peak, speed
            # below 5% of peak (min 1 cm/s) and staying there for SETTLE_HOLD s.
            peak_i = max(range(len(vs)), key=lambda j: vs[j])
            th = max(0.05 * vs[peak_i], 0.01)
            for i in range(peak_i, len(vs)):
                if vs[i] >= th:
                    continue
                j = i
                while j < len(vs) and ts[j] - ts[i] < SETTLE_HOLD and vs[j] < th:
                    j += 1
                if j >= len(vs) or ts[j] - ts[i] >= SETTLE_HOLD:
                    settle = i
                    break
            if settle is not None:
                keep = max(k for k in range(len(ts)) if ts[k] <= ts[settle] + SETTLE_TAIL)
                ts, vs = ts[:keep + 1], vs[:keep + 1]
            reach["profile"] = ([t - full[0][0] for t in ts], vs)

        if arrived_at is not None and samples and arrived_at > samples[0][0]:
            duration = arrived_at - samples[0][0]
            path = sum(math.hypot(b[1] - a[1], b[2] - a[2]) for a, b in zip(samples, samples[1:]))
            reach.update(reached=True, time=duration, speed=path / duration,
                         arrival=arrived_at - full[0][0])
            if vs:
                reach["peak"] = max(vs)
                # SPARC over the whole movement: onset -> arm settled.
                th = 0.05 * max(vs)
                onset = next((i for i, v in enumerate(vs) if v >= th), 0)
                end = max(i for i, v in enumerate(vs) if v >= th)
                reach["onset"] = ts[onset] - full[0][0]
                reach["sparc"] = sparc(ts[onset:end + 1], vs[onset:end + 1])
        reaches.append(reach)

    def _mean(key):
        vals = [r[key] for r in reaches if r[key] is not None]
        return sum(vals) / len(vals) if vals else None

    overall = {"attempted": len(reaches),
               "reached": sum(1 for r in reaches if r["reached"]),
               "speed": _mean("speed"), "time": _mean("time"), "sparc": _mean("sparc")}
    return {"reaches": reaches, "overall": overall}


# --------------------------------------------------------------------------- #
# Look & feel
# --------------------------------------------------------------------------- #
_FONT = "Segoe UI"
_FONT_CSS = "'Segoe UI Variable Display', 'Segoe UI', 'Helvetica Neue', Arial, sans-serif"
_FONT_SEMI = "'Segoe UI Semibold', 'Segoe UI', Arial, sans-serif"

_BG = "#EEF2F7"
_INK = "#16233A"        # primary text
_MUTED = "#6B7A90"      # captions
_LINE = "#E1E8F0"       # hairlines / borders
_GOOD = "#2E9E5B"
_WARN = "#E8710A"
_SIDE_COLORS = {"LEFT": "#1E88E5", "TOP": "#12A37F", "RIGHT": "#E5484D"}

_C_ROM = "#2F6FED"
_C_SPEED = "#0E9F8E"
_C_TIME = "#7C4DFF"
_C_SPARC = "#F08A00"


def _font(pt: float, weight=QFont.Normal, spacing: float = 0.0) -> QFont:
    f = QFont(_FONT, 1)
    f.setPointSizeF(pt)
    f.setWeight(weight)
    if spacing:
        f.setLetterSpacing(QFont.AbsoluteSpacing, spacing)
    f.setStyleStrategy(QFont.PreferAntialias)
    return f


def _shadow(widget, blur=26, dy=5, alpha=34):
    fx = QGraphicsDropShadowEffect(widget)
    fx.setBlurRadius(blur)
    fx.setOffset(0, dy)
    fx.setColor(QColor(22, 35, 58, alpha))
    widget.setGraphicsEffect(fx)


def _fmt(value, scale=1.0, digits=1):
    return "—" if value is None else f"{value * scale:.{digits}f}"


# --------------------------------------------------------------------------- #
# Vector icons (drawn with QPainter, so they stay crisp at any size/DPI)
# --------------------------------------------------------------------------- #
def paint_icon(p: QPainter, name: str, rect: QRectF, color, width: float = 0.0):
    """Draw a simple stroked icon inside ``rect``."""
    p.save()
    p.setRenderHint(QPainter.Antialiasing)
    s = min(rect.width(), rect.height())
    ox = rect.x() + (rect.width() - s) / 2
    oy = rect.y() + (rect.height() - s) / 2

    def P(a, b):
        return QPointF(ox + a * s, oy + b * s)

    col = QColor(color)
    p.setPen(QPen(col, width or s * 0.085, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
    p.setBrush(Qt.NoBrush)

    if name == "ml":        # <-->
        p.drawLine(P(.14, .5), P(.86, .5))
        p.drawPolyline(QPolygonF([P(.32, .31), P(.14, .5), P(.32, .69)]))
        p.drawPolyline(QPolygonF([P(.68, .31), P(.86, .5), P(.68, .69)]))
    elif name == "ap":      # up / down
        p.drawLine(P(.5, .14), P(.5, .86))
        p.drawPolyline(QPolygonF([P(.31, .32), P(.5, .14), P(.69, .32)]))
        p.drawPolyline(QPolygonF([P(.31, .68), P(.5, .86), P(.69, .68)]))
    elif name == "speed":   # gauge
        p.drawArc(QRectF(ox + .14 * s, oy + .2 * s, .72 * s, .72 * s), -20 * 16, 220 * 16)
        p.drawLine(P(.5, .56), P(.68, .34))
        p.setBrush(col)
        p.drawEllipse(P(.5, .56), s * .05, s * .05)
    elif name == "time":    # stopwatch
        p.drawEllipse(P(.5, .58), s * .31, s * .31)
        p.drawLine(P(.5, .27), P(.5, .14))
        p.drawLine(P(.39, .13), P(.61, .13))
        p.drawLine(P(.5, .58), P(.5, .4))
        p.drawLine(P(.5, .58), P(.63, .65))
    elif name == "wave":    # smoothness
        path = QPainterPath(P(.1, .5))
        path.cubicTo(P(.22, .12), P(.38, .12), P(.5, .5))
        path.cubicTo(P(.62, .88), P(.78, .88), P(.9, .5))
        p.drawPath(path)
    elif name == "rom":     # fan / protractor
        p.drawArc(QRectF(ox + .1 * s, oy + .32 * s, .8 * s, .8 * s), 25 * 16, 130 * 16)
        p.drawLine(P(.5, .72), P(.12, .56))
        p.drawLine(P(.5, .72), P(.88, .56))
        p.drawLine(P(.5, .72), P(.5, .22))
    elif name == "check":
        p.drawPolyline(QPolygonF([P(.2, .53), P(.42, .74), P(.8, .28)]))
    elif name == "stats":   # bars
        p.drawLine(P(.24, .82), P(.24, .52))
        p.drawLine(P(.5, .82), P(.5, .24))
        p.drawLine(P(.76, .82), P(.76, .4))
    elif name == "target":
        p.drawEllipse(P(.5, .5), s * .38, s * .38)
        p.drawEllipse(P(.5, .5), s * .2, s * .2)
        p.setBrush(col)
        p.drawEllipse(P(.5, .5), s * .05, s * .05)
    elif name == "ruler":   # distance
        p.drawLine(P(.1, .5), P(.9, .5))
        for fx, ln in ((.1, .3), (.3, .18), (.5, .3), (.7, .18), (.9, .3)):
            p.drawLine(P(fx, .5 - ln / 2 - .02), P(fx, .5 + ln / 2 + .02))
    elif name == "home":
        p.drawPolyline(QPolygonF([P(.12, .5), P(.5, .17), P(.88, .5)]))
        p.drawPolyline(QPolygonF([P(.24, .44), P(.24, .84), P(.76, .84), P(.76, .44)]))
        p.drawLine(P(.43, .84), P(.43, .62))
        p.drawLine(P(.43, .62), P(.57, .62))
        p.drawLine(P(.57, .62), P(.57, .84))
    p.restore()


class _IconBadge(QWidget):
    """Round gradient badge with a white vector icon."""

    def __init__(self, icon: str, color: str, size: int = 46, glass: bool = False):
        super().__init__()
        self._icon, self._color, self._glass = icon, QColor(color), glass
        self.setFixedSize(size, size)

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        r = QRectF(self.rect()).adjusted(1, 1, -1, -1)
        if self._glass:   # translucent white disc for use on the gradient header
            p.setPen(QPen(QColor(255, 255, 255, 120), 1.5))
            p.setBrush(QColor(255, 255, 255, 60))
        else:
            g = QLinearGradient(r.topLeft(), r.bottomRight())
            g.setColorAt(0, self._color.lighter(125))
            g.setColorAt(1, self._color.darker(108))
            p.setPen(Qt.NoPen)
            p.setBrush(g)
        p.drawEllipse(r)
        m = r.width() * 0.25
        paint_icon(p, self._icon, r.adjusted(m, m, -m, -m), "white", r.width() * 0.062)
        p.end()


class _Pill(QWidget):
    """Colored status pill with an optional check icon."""

    def __init__(self, text: str, color: str, icon: str = "check"):
        super().__init__()
        self._text, self._color, self._icon = text, QColor(color), icon
        self._f = _font(9.5, QFont.DemiBold)
        w = QFontMetricsF(self._f).horizontalAdvance(text) + (46 if icon else 28)
        self.setFixedSize(int(w), 28)

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        r = QRectF(self.rect())
        p.setPen(Qt.NoPen)
        p.setBrush(self._color)
        p.drawRoundedRect(r, r.height() / 2, r.height() / 2)
        x = 14
        if self._icon:
            paint_icon(p, self._icon, QRectF(12, 6, 16, 16), "white", 2.0)
            x = 34
        p.setPen(QColor("white"))
        p.setFont(self._f)
        p.drawText(QRectF(x, 0, r.width() - x - 10, r.height()), Qt.AlignVCenter | Qt.AlignLeft, self._text)
        p.end()


# --------------------------------------------------------------------------- #
# Building blocks
# --------------------------------------------------------------------------- #
class _Tile(QFrame):
    """One metric: icon badge, small-caps caption, large value + unit, optional hint."""

    def __init__(self, icon: str, caption: str, value: str, unit: str = "",
                 color: str = _C_ROM, hint: str = ""):
        super().__init__()
        self.setObjectName("tile")
        self.setStyleSheet(
            f"QFrame#tile {{ background: #F6F9FD; border: 1px solid {_LINE}; border-radius: 12px; }}"
            "QLabel { background: transparent; border: none; }"
        )
        lay = QHBoxLayout(self)
        lay.setContentsMargins(16, 12, 16, 12)
        lay.setSpacing(14)
        lay.addWidget(_IconBadge(icon, color, 50))

        col = QVBoxLayout()
        col.setSpacing(0)
        cap = QLabel(caption.upper())
        cap.setFont(_font(8, QFont.DemiBold, 0.9))
        cap.setStyleSheet(f"color: {_MUTED};")
        col.addWidget(cap)

        val = QLabel(f"<span style=\"font-family:{_FONT_SEMI}; font-size:23pt; color:{_INK};\">{value}</span>"
                     f"<span style=\"font-family:{_FONT_CSS}; font-size:10.5pt; color:{_MUTED};\">&nbsp;{unit}</span>")
        col.addWidget(val)
        if hint:
            h = QLabel(hint)
            h.setFont(_font(8.5))
            h.setStyleSheet(f"color: {_MUTED};")
            col.addWidget(h)
        lay.addLayout(col, 1)


class _Card(QFrame):
    """White rounded card: icon + title (+ right-aligned widget) and a row of tiles."""

    def __init__(self, icon: str, title: str, color: str, right: QWidget = None):
        super().__init__()
        self.setObjectName("card")
        self.setStyleSheet(f"QFrame#card {{ background: white; border: 1px solid {_LINE}; border-radius: 16px; }}"
                           "QLabel { background: transparent; border: none; }")
        _shadow(self)
        self._outer = QVBoxLayout(self)
        self._outer.setContentsMargins(22, 16, 22, 18)
        self._outer.setSpacing(12)

        head = QHBoxLayout()
        head.setSpacing(10)
        head.addWidget(_IconBadge(icon, color, 30))
        t = QLabel(title)
        t.setFont(_font(13, QFont.DemiBold))
        t.setStyleSheet(f"color: {_INK};")
        head.addWidget(t)
        head.addStretch(1)
        if right is not None:
            head.addWidget(right)
        self._outer.addLayout(head)

    def add_tiles(self, tiles):
        row = QHBoxLayout()
        row.setSpacing(12)
        for tile in tiles:
            row.addWidget(tile, 1)
        self._outer.addLayout(row)


class _Header(QWidget):
    """Gradient banner: title, subtitle and context chips."""

    def __init__(self, title: str, subtitle: str, chips):
        super().__init__()
        self.setFixedHeight(92)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(26, 0, 26, 0)
        lay.setSpacing(16)

        lay.addWidget(_IconBadge("target", "#FFFFFF", 54, glass=True))

        col = QVBoxLayout()
        col.setSpacing(2)
        col.addStretch(1)
        t = QLabel(title)
        t.setFont(_font(20, QFont.DemiBold))
        t.setStyleSheet("color: white; background: transparent;")
        sub = QLabel(subtitle)
        sub.setFont(_font(10.5))
        sub.setStyleSheet("color: rgba(255,255,255,0.82); background: transparent;")
        col.addWidget(t)
        col.addWidget(sub)
        col.addStretch(1)
        lay.addLayout(col, 1)

        for text in chips:
            c = QLabel(text)
            c.setFixedHeight(32)
            c.setAlignment(Qt.AlignCenter)
            c.setFont(_font(10, QFont.DemiBold))
            c.setStyleSheet("color: white; background: rgba(255,255,255,0.20); "
                            "border: 1px solid rgba(255,255,255,0.35); border-radius: 16px; padding: 0px 16px;")
            lay.addWidget(c)
        _shadow(self, 22, 4, 40)

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        g = QLinearGradient(0, 0, self.width(), self.height())
        g.setColorAt(0, QColor("#1F4FD8"))
        g.setColorAt(1, QColor("#13A38A"))
        p.setPen(Qt.NoPen)
        p.setBrush(g)
        p.drawRoundedRect(QRectF(self.rect()), 18, 18)
        p.end()


class _StarPlot(QWidget):
    """Home at the center; each reach drawn out to where its target spawned."""

    def __init__(self, reaches, labels, home, flip_x: bool, parent=None):
        super().__init__(parent)
        self._reaches = reaches
        self._labels = labels
        self._home = home
        self._flip = -1.0 if flip_x else 1.0
        self.setMinimumSize(420, 420)
        _shadow(self)

    # robot (y, z) relative to Home -> (right, up) in meters, same orientation
    # as the assessment canvas (z is mirrored for the right limb).
    def _rel(self, y, z):
        return ((z - self._home[1]) * self._flip, y - self._home[0])

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setRenderHint(QPainter.TextAntialiasing)
        w, h = self.width(), self.height()

        # Card.
        p.setBrush(QColor("white"))
        p.setPen(QPen(QColor(_LINE), 1))
        p.drawRoundedRect(QRectF(0.5, 0.5, w - 1, h - 1), 16, 16)

        # Title row.
        paint_icon(p, "target", QRectF(20, 16, 24, 24), _C_ROM, 2.0)
        p.setFont(_font(13, QFont.DemiBold))
        p.setPen(QColor(_INK))
        p.drawText(QRectF(52, 12, w - 80, 30), Qt.AlignLeft | Qt.AlignVCenter, "Reach paths from Home")
        p.setFont(_font(9.5))
        p.setPen(QColor(_MUTED))
        p.drawText(QRectF(52, 36, w - 80, 20), Qt.AlignLeft | Qt.AlignVCenter,
                   "Average speed, reach time and smoothness at each target")

        # Geometry.
        pts = [self._rel(*r["spawn"]) for r in self._reaches]
        for r in self._reaches:
            pts += [self._rel(y, z) for y, z in r["points"]]
        max_dx = max([abs(x) for x, _ in pts] + [0.01])
        up = max([y for _, y in pts] + [0.02])
        down = max([-y for _, y in pts] + [0.0])
        down = max(down, 0.012)            # room for the Home marker itself

        top_pad, bottom_pad = 135, 78      # title + average block above / Home label + legend below
        avail = max(h - top_pad - bottom_pad, 100)
        scale = min((w / 2 - 250) / max_dx, avail / (up + down))
        scale = max(scale, 1.0)
        cx, cy = w / 2, top_pad + up * scale
        max_dy = max(up, down)

        def to_px(x, y):
            return QPointF(cx + x * scale, cy - y * scale)

        # Distance rings every 5 cm (soft alternating fill), labelled.
        reach_max = math.hypot(max_dx, max_dy)
        n_rings = max(1, math.ceil(reach_max / 0.05))
        p.save()
        clip = QPainterPath()
        clip.addRoundedRect(QRectF(1, 1, w - 2, h - 2), 15, 15)
        p.setClipPath(clip)
        for i in range(n_rings, 0, -1):
            rad = i * 0.05 * scale
            p.setPen(QPen(QColor("#DCE5F0"), 1, Qt.DashLine))
            p.setBrush(QColor("#F7FAFE") if i % 2 == 0 else QColor("#FBFCFF"))
            p.drawEllipse(QPointF(cx, cy), rad, rad)
        p.setFont(_font(8))
        p.setPen(QColor("#9AA9BD"))
        for i in range(1, n_rings + 1):
            rr = i * 0.05 * scale
            p.drawText(QPointF(cx + rr * 0.82 - 12, cy + rr * 0.57 + 4), f"{i * 5} cm")
        p.restore()

        # Reach paths: solid + arrow head when reached, dashed grey when missed.
        for r in self._reaches:
            if len(r["points"]) < 2:
                continue
            color = QColor(_SIDE_COLORS.get(self._labels[r["target"]], "#1E88E5"))
            if r["reached"]:
                color.setAlpha(205)
                pen = QPen(color, 2.6, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)
            else:
                pen = QPen(QColor("#B7C3D0"), 1.8, Qt.DashLine, Qt.RoundCap)
            p.setPen(pen)
            p.setBrush(Qt.NoBrush)
            pts_r = list(r["points"]) + ([r["spawn"]] if r["reached"] else [])
            poly = [to_px(*self._rel(y, z)) for y, z in pts_r]
            for a, b in zip(poly, poly[1:]):
                p.drawLine(a, b)

        # Targets + one average block per side.
        groups = {}
        for r in self._reaches:
            groups.setdefault(r["target"], []).append(r)
        blocks = []
        width, head_h, row_h = 196, 32, 30   # average-block geometry
        for target, items in groups.items():
            sx, sy = self._rel(*items[0]["spawn"])
            c = to_px(sx, sy)
            label = self._labels[target]
            color = QColor(_SIDE_COLORS.get(label, "#1E88E5"))

            # Target marker: halo + ring + dot.
            halo = QColor(color)
            halo.setAlpha(45)
            p.setPen(Qt.NoPen)
            p.setBrush(halo)
            p.drawEllipse(c, 17, 17)
            p.setPen(QPen(color, 3))
            p.setBrush(QColor("white"))
            p.drawEllipse(c, 9, 9)
            p.setPen(Qt.NoPen)
            p.setBrush(color)
            p.drawEllipse(c, 4, 4)

            done = [r for r in items if r["reached"]]

            def avg(key):
                vals = [r[key] for r in done if r[key] is not None]
                return sum(vals) / len(vals) if vals else None

            rows = [("speed", f"{_fmt(avg('speed'), 100)}", "cm/s"),
                    ("time", f"{_fmt(avg('time'), 1, 2)}", "s"),
                    ("wave", f"{_fmt(avg('sparc'), 1, 2)}", "SPARC")]
            height = head_h + len(rows) * row_h + 8
            side = -1 if sx < -1e-6 else 1
            x = c.x() + 24 if side > 0 else c.x() - 24 - width
            rect = QRectF(x, c.y() - height / 2, width, height)

            blocks.append((rect, label, color, rows, len(done), len(items)))

        # Keep blocks from overlapping: nudge a block down if it hits the one above.
        blocks.sort(key=lambda b: b[0].y())
        placed = []
        for rect, label, color, rows, n_done, n_all in blocks:
            for prev in placed:
                if rect.intersects(prev.adjusted(-6, -6, 6, 6)):
                    rect.moveTop(prev.bottom() + 12)
            placed.append(QRectF(rect))

            # soft shadow, body, colored header
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(22, 35, 58, 22))
            p.drawRoundedRect(rect.translated(0, 4), 12, 12)
            p.setPen(QPen(QColor(_LINE), 1))
            p.setBrush(QColor("white"))
            p.drawRoundedRect(rect, 12, 12)
            head = QRectF(rect.x(), rect.y(), width, head_h)
            g = QLinearGradient(head.topLeft(), head.bottomRight())
            g.setColorAt(0, color.lighter(118))
            g.setColorAt(1, color.darker(105))
            p.setPen(Qt.NoPen)
            p.setBrush(g)
            p.drawRoundedRect(head, 12, 12)
            p.drawRect(QRectF(head.x(), head.y() + head_h / 2, width, head_h / 2))
            p.setFont(_font(10.5, QFont.DemiBold, 0.5))
            p.setPen(QColor("white"))
            p.drawText(QRectF(head.x() + 14, head.y(), width - 80, head_h), Qt.AlignLeft | Qt.AlignVCenter,
                       label.upper())
            paint_icon(p, "check", QRectF(head.right() - 66, head.y() + 8, 16, 16), "white", 2.0)
            p.setFont(_font(10, QFont.DemiBold))
            p.drawText(QRectF(head.right() - 46, head.y(), 40, head_h), Qt.AlignLeft | Qt.AlignVCenter,
                       f"{n_done}/{n_all}")

            for i, (icon, value, unit) in enumerate(rows):
                ry = rect.y() + head_h + 6 + i * row_h
                paint_icon(p, icon, QRectF(rect.x() + 14, ry + 5, 20, 20), color, 1.8)
                p.setFont(_font(13, QFont.DemiBold))
                p.setPen(QColor(_INK))
                vr = QRectF(rect.x() + 46, ry, 80, row_h)
                p.drawText(vr, Qt.AlignLeft | Qt.AlignVCenter, value)
                p.setFont(_font(9.5))
                p.setPen(QColor(_MUTED))
                p.drawText(QRectF(rect.x() + 112, ry, width - 122, row_h),
                           Qt.AlignLeft | Qt.AlignVCenter, unit)

        # Home marker on top.
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(22, 35, 58, 28))
        p.drawEllipse(QPointF(cx, cy + 2), 20, 20)
        p.setBrush(QColor(_INK))
        p.drawEllipse(QPointF(cx, cy), 18, 18)
        paint_icon(p, "home", QRectF(cx - 11, cy - 11, 22, 22), "white", 1.8)
        p.setFont(_font(9.5, QFont.DemiBold))
        p.setPen(QColor(_INK))
        p.drawText(QRectF(cx - 40, cy + 22, 80, 18), Qt.AlignCenter, "Home")

        # Legend.
        ly = h - 26
        p.setPen(QPen(QColor(_SIDE_COLORS["LEFT"]), 2.6, Qt.SolidLine, Qt.RoundCap))
        p.drawLine(QPointF(24, ly), QPointF(54, ly))
        p.setFont(_font(9))
        p.setPen(QColor(_MUTED))
        p.drawText(QRectF(62, ly - 10, 90, 20), Qt.AlignLeft | Qt.AlignVCenter, "Reached")
        p.setPen(QPen(QColor("#B7C3D0"), 1.8, Qt.DashLine, Qt.RoundCap))
        p.drawLine(QPointF(140, ly), QPointF(170, ly))
        p.setPen(QColor(_MUTED))
        p.drawText(QRectF(178, ly - 10, 90, 20), Qt.AlignLeft | Qt.AlignVCenter, "Missed")
        p.end()


def _nice_step(span: float, n: int = 5) -> float:
    """A round tick step (1, 2, 2.5, 5 x 10^k) giving about ``n`` ticks over ``span``."""
    raw = max(span, 1e-9) / n
    mag = 10 ** math.floor(math.log10(raw))
    for m in (1, 2, 2.5, 5, 10):
        if raw <= m * mag:
            return m * mag
    return 10 * mag


class _TrialHeader(QWidget):
    """Gradient banner with the big trial number, the side and the reached/missed badge."""

    def __init__(self, n: int, total: int, label: str, color: QColor, ok: bool):
        super().__init__()
        self._n, self._total, self._label, self._color, self._ok = n, total, label, color, ok
        self.setFixedHeight(112)
        _shadow(self, 22, 4, 40)

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setRenderHint(QPainter.TextAntialiasing)
        r = QRectF(self.rect())
        g = QLinearGradient(r.topLeft(), r.bottomRight())
        g.setColorAt(0, self._color.lighter(118))
        g.setColorAt(1, self._color.darker(110))
        p.setPen(Qt.NoPen)
        p.setBrush(g)
        p.drawRoundedRect(r, 18, 18)

        # Big trial-number badge.
        d = 76
        badge = QRectF(28, (r.height() - d) / 2, d, d)
        p.setPen(QPen(QColor(255, 255, 255, 150), 2))
        p.setBrush(QColor(255, 255, 255, 60))
        p.drawEllipse(badge)
        p.setPen(QColor("white"))
        p.setFont(_font(30, QFont.Bold))
        p.drawText(badge, Qt.AlignCenter, str(self._n))

        p.setPen(QColor(255, 255, 255, 220))
        p.setFont(_font(11, QFont.DemiBold, 1.6))
        p.drawText(QRectF(126, 20, 500, 24), Qt.AlignLeft | Qt.AlignVCenter, f"TRIAL {self._n} OF {self._total}")
        p.setPen(QColor("white"))
        p.setFont(_font(26, QFont.DemiBold))
        p.drawText(QRectF(126, 44, 600, 48), Qt.AlignLeft | Qt.AlignVCenter, f"{self._label.title()} side")

        status = "Target reached" if self._ok else "Target missed"
        sf = _font(13, QFont.DemiBold)
        sw = QFontMetricsF(sf).horizontalAdvance(status) + 70
        chip = QRectF(r.right() - 32 - sw, (r.height() - 42) / 2, sw, 42)
        p.setPen(QPen(QColor(255, 255, 255, 150), 1.5))
        p.setBrush(QColor(255, 255, 255, 55))
        p.drawRoundedRect(chip, 21, 21)
        paint_icon(p, "check" if self._ok else "target", QRectF(chip.x() + 16, chip.y() + 10, 22, 22), "white", 2.4)
        p.setPen(QColor("white"))
        p.setFont(sf)
        p.drawText(QRectF(chip.x() + 46, chip.y(), chip.width() - 52, chip.height()),
                   Qt.AlignLeft | Qt.AlignVCenter, status)
        p.end()


class _ChartCard(QWidget):
    """Shared base: white rounded card with an icon, title and subtitle."""

    def __init__(self, icon: str, title: str, subtitle: str, accent: str = _C_ROM):
        super().__init__()
        self._icon, self._title, self._subtitle, self._accent = icon, title, subtitle, accent
        self.setMinimumSize(320, 300)
        _shadow(self)

    def _draw_card(self, p: QPainter):
        w, h = self.width(), self.height()
        p.setPen(QPen(QColor(_LINE), 1))
        p.setBrush(QColor("white"))
        p.drawRoundedRect(QRectF(0.5, 0.5, w - 1, h - 1), 16, 16)
        paint_icon(p, self._icon, QRectF(22, 18, 26, 26), self._accent, 2.1)
        p.setFont(_font(14, QFont.DemiBold))
        p.setPen(QColor(_INK))
        p.drawText(QRectF(58, 14, w - 80, 30), Qt.AlignLeft | Qt.AlignVCenter, self._title)
        p.setFont(_font(10))
        p.setPen(QColor(_MUTED))
        p.drawText(QRectF(58, 38, w - 80, 22), Qt.AlignLeft | Qt.AlignVCenter, self._subtitle)


class _VelocityChart(_ChartCard):
    """Speed (cm/s) against time (s) for one reach, with the peak and average marked."""

    def __init__(self, reach: dict, color: QColor):
        super().__init__("speed", "Velocity profile",
                         "Speed from target spawn until the arm is at rest" if reach["reached"]
                         else "Speed until the target timed out", _C_SPEED)
        self._reach = reach
        self._color = color if reach["reached"] else QColor("#8A9BB0")

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setRenderHint(QPainter.TextAntialiasing)
        self._draw_card(p)
        w, h = self.width(), self.height()
        prof = self._reach["profile"]
        plot = QRectF(78, 86, w - 78 - 34, h - 86 - 66)

        if not prof or len(prof[0]) < 2:
            p.setPen(QColor(_MUTED))
            p.setFont(_font(12))
            p.drawText(plot, Qt.AlignCenter, "No movement recorded")
            p.end()
            return

        ts = prof[0]
        vs = [v * 100 for v in prof[1]]                       # cm/s
        t_max = max(ts[-1], 0.1)
        v_step = _nice_step(max(vs) * 1.1, 5)
        v_max = math.ceil(max(vs) * 1.12 / v_step) * v_step
        t_step = _nice_step(t_max, 6)

        def X(t):
            return plot.x() + t / t_max * plot.width()

        def Y(v):
            return plot.bottom() - v / v_max * plot.height()

        # Grid + tick labels.
        p.setFont(_font(9))
        k = 0.0
        while k <= v_max + 1e-9:
            y = Y(k)
            p.setPen(QPen(QColor("#E6EDF5"), 1))
            p.drawLine(QPointF(plot.x(), y), QPointF(plot.right(), y))
            p.setPen(QColor(_MUTED))
            p.drawText(QRectF(plot.x() - 56, y - 10, 48, 20), Qt.AlignRight | Qt.AlignVCenter, f"{k:g}")
            k += v_step
        k = 0.0
        while k <= t_max + 1e-9:
            x = X(k)
            p.setPen(QPen(QColor("#EEF3F9"), 1))
            p.drawLine(QPointF(x, plot.y()), QPointF(x, plot.bottom()))
            p.setPen(QColor(_MUTED))
            p.drawText(QRectF(x - 24, plot.bottom() + 6, 48, 18), Qt.AlignHCenter | Qt.AlignVCenter, f"{k:g}")
            k += t_step
        p.setPen(QPen(QColor("#C9D5E3"), 1.4))
        p.drawLine(plot.bottomLeft(), plot.bottomRight())
        p.drawLine(plot.bottomLeft(), plot.topLeft())

        # Axis titles.
        p.setFont(_font(10, QFont.DemiBold))
        p.setPen(QColor(_INK))
        p.drawText(QRectF(plot.x(), h - 34, plot.width(), 22), Qt.AlignCenter, "Time (s)")
        p.save()
        p.translate(22, plot.center().y())
        p.rotate(-90)
        p.drawText(QRectF(-80, -12, 160, 24), Qt.AlignCenter, "Speed (cm/s)")
        p.restore()

        # Area + curve.
        pts = [QPointF(X(t), Y(v)) for t, v in zip(ts, vs)]
        area = QPainterPath(QPointF(X(ts[0]), plot.bottom()))
        for pt in pts:
            area.lineTo(pt)
        area.lineTo(QPointF(X(ts[-1]), plot.bottom()))
        area.closeSubpath()
        fill = QLinearGradient(0, plot.y(), 0, plot.bottom())
        top = QColor(self._color)
        top.setAlpha(95)
        bot = QColor(self._color)
        bot.setAlpha(8)
        fill.setColorAt(0, top)
        fill.setColorAt(1, bot)
        p.setPen(Qt.NoPen)
        p.setBrush(fill)
        p.drawPath(area)
        p.setPen(QPen(self._color, 3.2, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        p.setBrush(Qt.NoBrush)
        line = QPainterPath(pts[0])
        for pt in pts[1:]:
            line.lineTo(pt)
        p.drawPath(line)

        # Arrival marker (first entry into the target).
        # Event lines: leaving Home (movement onset) and reaching the target.
        for key, text, col in (("onset", "Left home", "#7A5AF8"),
                               ("arrival", "Reached target", "#16A34A")):
            tv = self._reach.get(key)
            if tv is None or tv > ts[-1]:
                continue
            ex = X(tv)
            p.setPen(QPen(QColor(col), 1.8, Qt.DashLine))
            p.drawLine(QPointF(ex, plot.y()), QPointF(ex, plot.bottom()))
            lf = _font(9, QFont.DemiBold)
            lw = QFontMetricsF(lf).horizontalAdvance(text) + 14
            lx = ex + 5 if ex + 5 + lw <= plot.right() else ex - 5 - lw
            lr = QRectF(lx, plot.y() + 4, lw, 18)
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(col))
            p.drawRoundedRect(lr, 9, 9)
            p.setFont(lf)
            p.setPen(QColor("white"))
            p.drawText(lr, Qt.AlignCenter, text)

        # Average speed line.
        if self._reach["speed"] is not None:
            av = self._reach["speed"] * 100
            ay = Y(av)
            p.setPen(QPen(QColor(_C_SPARC), 2, Qt.DashLine))
            p.drawLine(QPointF(plot.x(), ay), QPointF(plot.right(), ay))
            tag = f"Average  {av:.1f} cm/s"
            tf = _font(10, QFont.DemiBold)
            tw = QFontMetricsF(tf).horizontalAdvance(tag) + 22
            tr = QRectF(plot.right() - tw - 8, ay - 28, tw, 24)
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(_C_SPARC))
            p.drawRoundedRect(tr, 12, 12)
            p.setPen(QColor("white"))
            p.setFont(tf)
            p.drawText(tr, Qt.AlignCenter, tag)

        # Peak marker.
        if self._reach["peak"] is not None:
            i = max(range(len(vs)), key=lambda j: vs[j])
            pk = QPointF(X(ts[i]), Y(vs[i]))
            p.setPen(QPen(QColor(self._color), 1.4, Qt.DotLine))
            p.drawLine(QPointF(pk.x(), pk.y()), QPointF(pk.x(), plot.bottom()))
            halo = QColor(self._color)
            halo.setAlpha(60)
            p.setPen(Qt.NoPen)
            p.setBrush(halo)
            p.drawEllipse(pk, 13, 13)
            p.setPen(QPen(QColor(self._color), 3))
            p.setBrush(QColor("white"))
            p.drawEllipse(pk, 6.5, 6.5)
            tag = f"Peak  {vs[i]:.1f} cm/s"
            tf = _font(10, QFont.DemiBold)
            tw = QFontMetricsF(tf).horizontalAdvance(tag) + 22
            x0 = min(max(pk.x() - tw / 2, plot.x() + 4), plot.right() - tw - 4)
            tr = QRectF(x0, max(pk.y() - 44, plot.y() - 4), tw, 24)
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(self._color))
            p.drawRoundedRect(tr, 12, 12)
            p.setPen(QColor("white"))
            p.setFont(tf)
            p.drawText(tr, Qt.AlignCenter, tag)
        p.end()


class _PathChart(_ChartCard):
    """Only Home and this trial's target: the straight guide line and the path taken."""

    def __init__(self, reach: dict, label: str, home, flip_x: bool, color: QColor):
        super().__init__("target", "Reach path",
                         f"Home to the {label.lower()} target", _C_ROM)
        self._reach, self._label, self._home = reach, label, home
        self._flip = -1.0 if flip_x else 1.0
        self._color = color

    def _rel(self, y, z):
        return ((z - self._home[1]) * self._flip, y - self._home[0])

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setRenderHint(QPainter.TextAntialiasing)
        self._draw_card(p)
        w, h = self.width(), self.height()
        r = self._reach
        ok = r["reached"]

        spawn = self._rel(*r["spawn"])
        pts = [(0.0, 0.0), spawn] + [self._rel(y, z) for y, z in r["points"]]
        minx, maxx = min(x for x, _ in pts), max(x for x, _ in pts)
        miny, maxy = min(y for _, y in pts), max(y for _, y in pts)
        inner = QRectF(60, 96, w - 120, h - 96 - 60)
        span_x, span_y = max(maxx - minx, 0.02), max(maxy - miny, 0.02)
        scale = min(inner.width() / span_x, inner.height() / span_y)
        ox = inner.center().x() - (minx + maxx) / 2 * scale
        oy = inner.center().y() + (miny + maxy) / 2 * scale

        def to_px(x, y):
            return QPointF(ox + x * scale, oy - y * scale)

        home, tgt = to_px(0, 0), to_px(*spawn)

        # Straight guide Home -> target, then the path actually taken.
        p.setPen(QPen(QColor("#B7C3D0"), 1.6, Qt.DashLine, Qt.RoundCap))
        p.drawLine(home, tgt)
        if len(r["points"]) >= 2:
            seq = list(r["points"]) + ([r["spawn"]] if ok else [])
            poly = [to_px(*self._rel(y, z)) for y, z in seq]
            p.setPen(QPen(self._color if ok else QColor("#8A9BB0"), 3.6,
                          Qt.SolidLine if ok else Qt.DashLine, Qt.RoundCap, Qt.RoundJoin))
            for a, b in zip(poly, poly[1:]):
                p.drawLine(a, b)

        # Distance chip (ruler icon + Home -> target distance), beside the guide line.
        dist_cm = math.hypot(r["spawn"][0] - self._home[0], r["spawn"][1] - self._home[1]) * 100
        tag = f"{dist_cm:.1f} cm"
        tf = _font(11, QFont.DemiBold)
        tw = QFontMetricsF(tf).horizontalAdvance(tag) + 46
        dx, dy = tgt.x() - home.x(), tgt.y() - home.y()
        ln = math.hypot(dx, dy) or 1.0
        nx, ny = -dy / ln, dx / ln
        if nx < -1e-6 or (abs(nx) <= 1e-6 and ny > 0):
            nx, ny = -nx, -ny
        off = abs(nx) * (tw / 2 + 12) + abs(ny) * 24
        mid = QPointF((home.x() + tgt.x()) / 2 + nx * off, (home.y() + tgt.y()) / 2 + ny * off)
        chip = QRectF(mid.x() - tw / 2, mid.y() - 13, tw, 26)
        p.setPen(QPen(QColor("#D5DEE9"), 1.2))
        p.setBrush(QColor("white"))
        p.drawRoundedRect(chip, 13, 13)
        paint_icon(p, "ruler", QRectF(chip.x() + 9, chip.y() + 4, 18, 18), _C_ROM, 1.7)
        p.setFont(tf)
        p.setPen(QColor(_INK))
        p.drawText(QRectF(chip.x() + 30, chip.y(), tw - 34, 26), Qt.AlignLeft | Qt.AlignVCenter, tag)

        # Target marker + label.
        halo = QColor(self._color)
        halo.setAlpha(55)
        p.setPen(Qt.NoPen)
        p.setBrush(halo)
        p.drawEllipse(tgt, 19, 19)
        p.setPen(QPen(self._color, 3.4))
        p.setBrush(QColor("white"))
        p.drawEllipse(tgt, 10, 10)
        p.setPen(Qt.NoPen)
        p.setBrush(self._color)
        p.drawEllipse(tgt, 4.5, 4.5)
        p.setFont(_font(11, QFont.DemiBold))
        p.setPen(QColor(_INK))
        p.drawText(QRectF(tgt.x() - 60, tgt.y() - 44, 120, 22), Qt.AlignCenter, self._label.title())

        # Home marker.
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(22, 35, 58, 28))
        p.drawEllipse(QPointF(home.x(), home.y() + 2), 21, 21)
        p.setBrush(QColor(_INK))
        p.drawEllipse(home, 19, 19)
        paint_icon(p, "home", QRectF(home.x() - 12, home.y() - 12, 24, 24), "white", 1.9)
        p.setFont(_font(11, QFont.DemiBold))
        p.setPen(QColor(_INK))
        p.drawText(QRectF(home.x() - 40, home.y() + 24, 80, 20), Qt.AlignCenter, "Home")
        p.end()


class _ContinueBar(QWidget):
    """Dark pill telling the user how to continue."""

    def __init__(self):
        super().__init__()
        self.setFixedHeight(54)

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setRenderHint(QPainter.TextAntialiasing)
        msg = "Press the MARS button to continue"
        f = _font(13, QFont.DemiBold)
        fw = QFontMetricsF(f).horizontalAdvance(msg) + 76
        r = QRectF((self.width() - fw) / 2, 4, fw, 46)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(_INK))
        p.drawRoundedRect(r, 23, 23)
        p.setBrush(QColor("#FFC107"))
        p.drawEllipse(QPointF(r.x() + 28, r.center().y()), 9, 9)
        p.setPen(QColor("white"))
        p.setFont(f)
        p.drawText(QRectF(r.x() + 50, r.y(), r.width() - 58, r.height()), Qt.AlignLeft | Qt.AlignVCenter, msg)
        p.end()


class TrialResultCard(QWidget):
    """Full-window result of ONE trial (reach), shown until the MARS button is pressed.

    Big trial number, peak / average speed, reach time and SPARC, the speed-vs-time
    graph, and a path graph with only Home and this trial's target.
    """

    def __init__(self, reach: dict, n: int, total: int, labels: dict, home, flip_x: bool, parent=None):
        super().__init__(parent)
        self.setObjectName("trialRoot")
        self.setStyleSheet(f"QWidget#trialRoot {{ background: {_BG}; }}"
                           f"QLabel {{ font-family: {_FONT_CSS}; }}")
        label = labels[reach["target"]]
        color = QColor(_SIDE_COLORS.get(label, "#1E88E5"))
        ok = reach["reached"]

        root = QVBoxLayout(self)
        root.setContentsMargins(26, 18, 26, 12)
        root.setSpacing(16)
        root.addWidget(_TrialHeader(n, total, label, color, ok))

        metrics = _Card("stats", "Reach metrics", _C_SPEED)
        metrics.add_tiles([
            _Tile("speed", "Peak speed", _fmt(reach["peak"], 100), "cm/s", _C_SPEED, "Highest point of the graph"),
            _Tile("speed", "Average speed", _fmt(reach["speed"], 100), "cm/s", "#2F6FED", "Path length / reach time"),
            _Tile("time", "Reach time", _fmt(reach["time"], 1, 2), "s", _C_TIME, "Spawn to target"),
            _Tile("wave", "Smoothness", _fmt(reach["sparc"], 1, 2), "SPARC", _C_SPARC, "Closer to 0 = smoother"),
        ])
        root.addWidget(metrics)

        charts = QHBoxLayout()
        charts.setSpacing(18)
        charts.addWidget(_VelocityChart(reach, color), 3)
        charts.addWidget(_PathChart(reach, label, home, flip_x, color), 2)
        root.addLayout(charts, 1)

        root.addWidget(_ContinueBar())


class DiscreteReachSummaryWidget(QWidget):
    """Full-window result overview for the discrete reaching assessment."""

    def __init__(self, dr_data, mlap_arom, tolerance: float, display_name, parent=None):
        """
        Args:
            dr_data: finished DiscreteReachData.
            mlap_arom: MarsArom of the MLAP assessment (source of the ROM values).
            tolerance: target tolerance box half-size in meters.
            display_name: callable(DiscreteReachTarget) -> label shown to the user
                (mirrored for the right limb).
        """
        super().__init__(parent)
        self.setObjectName("summaryRoot")
        self.setStyleSheet(f"QWidget#summaryRoot {{ background: {_BG}; }}"
                           f"QLabel {{ font-family: {_FONT_CSS}; }}")
        result = compute_reach_metrics(dr_data, tolerance)
        reaches, overall = result["reaches"], result["overall"]

        root = QVBoxLayout(self)
        root.setContentsMargins(26, 18, 26, 14)
        root.setSpacing(16)

        # ---- Header ----------------------------------------------------- #
        ts = getattr(dr_data, "timestamp", None)
        chips = []
        if getattr(dr_data, "patient_id", None):
            chips.append(f"Patient  {dr_data.patient_id}")
        chips.append(f"{str(getattr(dr_data, 'limb', '')).title()} limb")
        if getattr(dr_data, "time_point", None):
            chips.append(str(dr_data.time_point))
        if ts:
            chips.append(ts.strftime("%d %b %Y"))
        root.addWidget(_Header("Discrete Reaching", "Assessment overview", chips))

        # ---- Top row: ROM + overall ------------------------------------- #
        top = QHBoxLayout()
        top.setSpacing(18)

        ml = ap = None
        if mlap_arom is not None:
            ml, ap = mlap_arom.ml_range, mlap_arom.ap_range  # adjusted (global max) range
        rom = _Card("rom", "Range of Motion", _C_ROM)
        rom.add_tiles([
            _Tile("ml", "Medio-lateral", _fmt(ml, 100), "cm", _C_ROM, "Assessed in MLAP"),
            _Tile("ap", "Anterior-posterior", _fmt(ap, 100), "cm", _C_ROM, "Assessed in MLAP"),
        ])
        top.addWidget(rom, 2)

        all_ok = overall["attempted"] > 0 and overall["reached"] == overall["attempted"]
        pill = _Pill(f"{overall['reached']}/{overall['attempted']} targets reached",
                     _GOOD if all_ok else _WARN, "check")
        summary = _Card("stats", "Overall Performance", _C_SPEED, pill)
        summary.add_tiles([
            _Tile("speed", "Mean speed", _fmt(overall["speed"], 100), "cm/s", _C_SPEED, "Path length / reach time"),
            _Tile("time", "Mean reach time", _fmt(overall["time"], 1, 2), "s", _C_TIME, "Spawn to target"),
            _Tile("wave", "Smoothness", _fmt(overall["sparc"], 1, 2), "SPARC", _C_SPARC, "Closer to 0 = smoother"),
        ])
        top.addWidget(summary, 3)
        root.addLayout(top)

        # ---- Star plot -------------------------------------------------- #
        home = dr_data.target_positions.get(DiscreteReachTarget.HOME) or (0.0, 0.0)
        flip = getattr(dr_data, "limb", "RIGHT") == "RIGHT"
        labels = {t: display_name(t) for t in _PEAK_TARGETS}
        root.addWidget(_StarPlot(reaches, labels, home, flip), 1)
