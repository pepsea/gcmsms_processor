"""サンプルごとのRTのずれを、多くの分子のピークを目印にして見積もる（NumPyだけで計算する）。
波形は変えない。ピークを探す位置を直すためだけに使う"""
import numpy as np

STEPS = (0.30, 0.15)     # 目印を探す幅（±分）。広く探してから狭める。最後は普段の幅で探す
MIN_SN = 15.0            # 目印に使うピークの最小のS/N比
MIN_ANCHORS = 10         # 目印がこれより少ないサンプルは補正しない
GRID = 60                # ずれの曲線を記録する点の数


def _local_line(x, d, weight, at):
    """at の各点で、近い目印ほど重くした直線を当てはめ、その点の高さを返す"""
    k = min(len(x), max(12, int(0.3 * len(x))))
    dist = np.abs(at[:, None] - x[None, :])
    band = np.maximum(np.partition(dist, k - 1, axis=1)[:, k - 1], 0.5) * 1.001
    w = np.clip(1 - (dist / band[:, None]) ** 3, 0, None) ** 3 * weight + 1e-12
    total = w.sum(1)
    mx, md = (w @ x) / total, (w @ d) / total
    dx = x[None, :] - mx[:, None]
    var = (w * dx ** 2).sum(1) / total
    slope = np.where(var > 0.05, (w * dx * (d[None, :] - md[:, None])).sum(1) / total / np.maximum(var, 0.05), 0.0)
    return md + slope * (at - mx)


def shift_curve(x, d, at):
    """目印（RT x、ずれ d）から、なめらかなずれの曲線を作る。外れた目印は無視し、目印の外側は端の値で止める"""
    weight = np.ones(len(x))
    for _ in range(4):
        rest = d - _local_line(x, d, weight, x)
        spread = 1.4826 * np.median(np.abs(rest)) + 0.003
        weight = np.clip(1 - (rest / (6 * spread)) ** 2, 0, None) ** 2
    return _local_line(x, d, weight, np.clip(at, x.min(), x.max()))


def estimate(found, files):
    """found は分子ごとの (共通RT, 目印に使ってよいか, {ファイル: (RT, S/N比)})。
    戻り値は {"grid": RTの点, "files": {ファイル: 各点でのずれ}, "anchors": {ファイル: 目印の数}}"""
    good = [f for f in found if f[1] and len(f[2]) >= 0.5 * len(files)]
    grid = np.linspace(min((f[0] for f in good), default=0.0), max((f[0] for f in good), default=1.0), GRID)
    curves, count = {}, {}
    for f in files:
        marks = [(rt, peaks[f][0] - rt) for rt, _, peaks in good if f in peaks and peaks[f][1] >= MIN_SN]
        count[f] = len(marks)
        if len(marks) >= MIN_ANCHORS:
            x, d = np.array(marks).T
            curves[f] = shift_curve(x, d, grid)
    if curves:
        # ずれの基準は、全サンプルの真ん中にする
        middle = np.median(list(curves.values()), axis=0)
        curves = {f: c - middle for f, c in curves.items()}
    return {"grid": grid.round(4).tolist(), "files": {f: c.round(5).tolist() for f, c in curves.items()}, "anchors": count}


def shift_at(curves, file, rt):
    """あるサンプルの、時間 rt でのずれ（分）。補正しないサンプルは 0"""
    c = curves["files"].get(str(file), curves["files"].get(file)) if curves else None
    return float(np.interp(rt, curves["grid"], c)) if c else 0.0
