"""ピーク検出と面積計算（質量分析用の既存ライブラリは使わず、NumPyだけで計算する）"""
import numpy as np

# 画面の「パラメーター」で変更できる値。時間の単位はすべて「分」
DEFAULT_PARAMS = {
    "rt_window": 0.5,        # 登録RTの前後、何分までピークを探すか
    "common_tol": 0.10,      # ファイル間で「共通のRT」とみなす幅（±分）
    "common_fraction": 0.5,  # 2本目以降のピークを採用するのに必要なファイルの割合
    "max_peaks": 1,          # 1分子あたりに取るピークの最大数（普段は1本だけ）
    "second_ratio": 0.10,    # 2本目を採用する最小の高さ（主ピークに対する比）
    "split_depth": 0.10,     # 谷の深さが、低い方の山の高さのこの割合以上なら2本に分ける
    "smooth_points": 5,      # 平滑化の幅（点数）。検出だけに使い、面積には使わない
    "min_sn": 5.0,           # 検出する最小のS/N比
    "edge_fraction": 0.01,   # ピークの端とみなす高さ（頂点に対する比）
    "flag_sn": 10.0,         # これ未満のS/N比は「要確認」
    "flag_rt": 0.10,         # 共通RTからこれを超えてずれたら「要確認」
    "channel_tol": 0.05,     # メインと確認チャネルのRTが一致したとみなす幅（±分）
    "flag_overlap": 0.30,    # 谷の高さが低い方の山のこの割合を超えたら「要確認」
    "flag_shape": 0.80,      # ガウス形状との一致度がこれ未満なら「要確認」
}


# 肩がこの割合以上のファイルで見つかれば、その分子の全ファイルに肩があるとみなす
COMMON_SHOULDER = 0.2


def smooth(y, points):
    """ガウス関数の重みで平滑化する。points は重みの半値幅（点数）"""
    if points <= 1:
        return y.copy(), 1.0
    sigma = points / 2.355
    r = max(1, int(np.ceil(3 * sigma)))
    k = np.exp(-0.5 * (np.arange(-r, r + 1) / sigma) ** 2)
    k /= k.sum()
    out = np.convolve(np.pad(y, r, mode="edge"), k, mode="valid")
    # 2つ目の戻り値は、平滑化でノイズが何倍に減るか
    return out, float(np.sqrt((k ** 2).sum()))


def estimate_noise(y):
    """隣り合う点の差からノイズの標準偏差を推定する（ピークの影響を受けにくい）"""
    d = np.abs(np.diff(y))
    low = y[:-1] <= np.median(y)
    noise = 1.4826 * np.median(d[low]) / np.sqrt(2) if low.any() else 0.0
    if noise == 0:
        # ベースラインが0に張り付いたデータ用
        noise = 1.2533 * float(np.mean(np.sort(d)[: max(1, int(len(d) * 0.9))])) / np.sqrt(2)
    return max(float(noise), 0.001 * float(y.max()), 1e-9)


def _half_width(ys, apex, end, step, base):
    """頂点から片側へ進み、高さが半分になるまでの点数（小数）"""
    half = base + (ys[apex] - base) / 2
    i = apex
    while i != end:
        if ys[i + step] <= half:
            return abs(i - apex) + (ys[i] - half) / max(ys[i] - ys[i + step], 1e-12)
        i += step
    return max(1.0, abs(end - apex))


def _apex_time(t, ys, c):
    """頂点とその両隣の3点に放物線を当てはめ、測定点の間にある頂点の時間を求める"""
    if not 0 < c < len(t) - 1:
        return float(t[c])
    a, b, d = ys[c - 1], ys[c], ys[c + 1]
    q = a - 2 * b + d
    move = 0.5 * (a - d) / q if q < 0 else 0.0
    return float(t[c] + np.clip(move, -0.5, 0.5) * (t[c + 1] - t[c - 1]) / 2)


def _shape_score(ys, apex, lo, hi, base, wl, wr):
    """左右の幅が違ってもよいガウス形状との一致度（決定係数、1が完全一致）"""
    a = max(lo, int(apex - 1.3 * wl - 1))
    b = min(hi, int(apex + 1.3 * wr + 1))
    x = np.arange(a, b + 1) - apex
    if len(x) < 4:
        return 0.0
    s = np.where(x < 0, wl, wr) / 1.1774
    model = base + (ys[apex] - base) * np.exp(-0.5 * (x / s) ** 2)
    seg = ys[a:b + 1]
    ss = ((seg - seg.mean()) ** 2).sum()
    return float(max(0.0, 1 - ((seg - model) ** 2).sum() / max(ss, 1e-12)))


def _line(t, left, right):
    """2点（時間, 高さ）を結ぶ直線。ベースラインとして使う"""
    if right[0] - left[0] < 1e-9:
        return np.full(len(t), left[1])
    return left[1] + (t - left[0]) * (right[1] - left[1]) / (right[0] - left[0])


def integrate(t, y, a, b, line):
    """元の波形（平滑化なし）からベースラインを引き、台形法で面積を出す。単位は 強度×秒"""
    tt, h = t[a:b + 1], y[a:b + 1] - line[a:b + 1]
    return float(np.sum((h[1:] + h[:-1]) / 2 * np.diff(tt)) * 60)


def detect(t, y, p, lo, hi, min_sn=None):
    """時間 lo〜hi の間のピークをすべて検出し、面積まで計算して返す"""
    n = len(t)
    if n < 7:
        return []
    min_sn = p["min_sn"] if min_sn is None else min_sn
    ys, reduce_ = smooth(y, p["smooth_points"])
    noise = estimate_noise(y)
    ns = noise * reduce_
    i0, i1 = int(np.searchsorted(t, lo)), int(np.searchsorted(t, hi, side="right")) - 1
    if i1 - i0 < 4:
        return []
    w = ys[i0:i1 + 1]
    b0 = float(np.percentile(w, 10))

    # 1. 山の頂点（両隣より高い点）をすべて挙げる
    mid = w[1:-1]
    tops = list(np.where((mid > w[:-2]) & (mid >= w[2:]))[0] + 1 + i0)
    tops = [i for i in tops if ys[i] - b0 > 2 * ns]
    if not tops:
        return []
    valleys = [a + int(np.argmin(ys[a:b + 1])) for a, b in zip(tops[:-1], tops[1:])]

    # 2. 谷が浅い山どうしは、1つのピークとしてまとめる
    while valleys:
        best, best_gap = None, 0.0
        for k, v in enumerate(valleys):
            h = min(ys[tops[k]], ys[tops[k + 1]])
            need = max(3 * ns, p["split_depth"] * (h - b0))
            gap = need - (h - ys[v])
            if gap > best_gap:
                best, best_gap = k, gap
        if best is None:
            break
        lower = best + 1 if ys[tops[best + 1]] <= ys[tops[best]] else best
        del tops[lower], valleys[best]

    # 3. S/N比が足りない山を除く（谷の位置は残った山の間で取り直す）
    tops = [i for i in tops if (ys[i] - b0) / noise >= min_sn]
    if not tops:
        return []
    valleys = [a + int(np.argmin(ys[a:b + 1])) for a, b in zip(tops[:-1], tops[1:])]

    # 平滑化で谷の位置が少しずれるため、元の波形に近い軽い平均（3点）で決め直す
    light = smooth(y, 2)[0]
    valleys = [max(a + 1, v - 2) + int(np.argmin(light[max(a + 1, v - 2):min(b, v + 3)]))
               for a, v, b in zip(tops[:-1], valleys, tops[1:])]

    # 4. それぞれのピークの外側でベースラインの高さと位置を測り、両端を決める
    raw = []
    for k, c in enumerate(tops):
        left = valleys[k - 1] if k else i0
        right = valleys[k] if k < len(valleys) else i1
        wl = _half_width(ys, c, left, -1, b0)
        wr = _half_width(ys, c, right, +1, b0)
        base = []
        for step, end, hw in ((-1, left, wl), (1, right, wr)):
            sigma = hw / 1.1774
            near, far = c + step * int(np.ceil(3.5 * sigma)), c + step * int(np.ceil(10 * sigma))
            near, far = (max(near, end), max(far, end)) if step < 0 else (min(near, end), min(far, end))
            # 外へ進む途中で隣のピークの裾にかかったら、その手前で止める
            i, low = near, ys[near]
            while i != far and ys[i + step] <= low + 6 * ns:
                i += step
                low = min(low, ys[i])
            u, v = min(near, i), max(near, i) + 1
            if v - u >= 4:
                base.append((float(np.mean(t[u:v])), float(np.median(y[u:v]))))
            else:
                u, v = min(c, end), max(c, end) + 1
                q = u + int(np.argmin(ys[u:v]))
                base.append((float(t[q]), float(ys[q])))
        line = _line(t, base[0], base[1])
        # 端の基準。低すぎると、裾のプラスのノイズを拾って面積が大きめに出る
        stop = max(p["edge_fraction"] * (ys[c] - line[c]), 2.0 * ns)
        s, e = c, c
        while s != left and ys[s] - line[s] > stop:
            s -= 1
        while e != right and ys[e] - line[e] > stop:
            e += 1
        raw.append([c, s, base[0], e, base[1], wl, wr])

    # 5. 裾が重なったピークは、共通のベースラインを引いて谷で縦に区切る
    joined = []
    for k, v in enumerate(valleys):
        h = min(ys[tops[k]], ys[tops[k + 1]]) - b0
        joined.append(ys[v] - b0 > max(0.01 * h, 1.5 * ns))
        if joined[-1]:
            raw[k][3], raw[k + 1][1] = v, v

    out, k = [], 0
    while k < len(raw):
        m = k
        while m < len(joined) and joined[m]:
            m += 1
        line = _line(t, raw[k][2], raw[m][4])
        if m > k:
            # 重なったピークは、外側の端を共通のベースラインで決め直す（仮の線では、裾の途中で終わりと判断してしまう）
            left, right = valleys[k - 1] if k else i0, valleys[m] if m < len(valleys) else i1
            for j, step, end, side in ((k, -1, left, 1), (m, 1, right, 3)):
                i = c = raw[j][0]
                stop = max(p["edge_fraction"] * (ys[c] - line[c]), 2.0 * ns)
                while i != end and ys[i] - line[i] > stop:
                    i += step
                raw[j][side] = i
        for j in range(k, m + 1):
            c, s, _, e, _, wl, wr = raw[j]
            if e - s < 2 or (ys[c] - line[c]) / noise < min_sn:
                continue
            height = float(ys[c] - line[c])
            overlap = 0.0
            for q in (j - 1, j):
                if 0 <= q < len(joined) and joined[q]:
                    low = min(ys[tops[q]], ys[tops[q + 1]]) - b0
                    overlap = max(overlap, float((light[valleys[q]] - b0) / max(low, 1e-9)))
            top = y[s:e + 1]
            out.append({
                "rt": _apex_time(t, ys, c), "start": float(t[s]), "end": float(t[e]),
                "height": height, "sn": height / noise,
                "area": integrate(t, y, s, e, line),
                "base_start": float(line[s]), "base_end": float(line[e]),
                "fwhm": float((wl + wr) * np.median(np.diff(t))),
                "shape": _shape_score(ys, c, s, e, float(line[c]), wl, wr),
                "overlap": overlap,
                "saturated": bool(height > 20 * noise and (top >= top.max() * 0.9999).sum() >= 4),
            })
        k = m + 1
    return out


def detect_auto(t, y, p, lo, hi, min_sn=None):
    """自動検出用。探すのは lo〜hi の中だけだが、ベースラインと両端は波形全体から決める。
    範囲の中だけで決めると、端にかかった隣のピークの斜面をベースラインと間違え、面積が大きく狂う"""
    found = detect(t, y, p, lo, hi, min_sn)
    if not found:
        return []
    whole = detect(t, y, p, t[0], t[-1], min_sn)
    out = []
    for q in found:
        w = next((w for w in whole if abs(w["rt"] - q["rt"]) < 1e-6), None)
        # 全体で見ると隣の山と1本にまとまるときは、範囲の中だけの結果を使う
        merged = w and any(o is not q and w["start"] < o["rt"] < w["end"] for o in found)
        out.append(w if w and not merged else q)
    return out


def find_shoulder(t, y, q):
    """ピーク q に、頂点のない「肩」があれば (区切る時間, 肩の時間) を返す。なければ None。
    肩の所では波形の曲がり方（2次微分）がもう一度山形になる。なめらかな裾引きでは、そうならない"""
    if q["saturated"]:
        return None
    a, b, c = (int(np.argmin(np.abs(t - q[k]))) for k in ("start", "end", "rt"))
    ys, line = smooth(y, 3)[0], _line(t, (q["start"], q["base_start"]), (q["end"], q["base_end"]))
    # 2次微分をノイズに強い形で計算する。なめらかさはピークの幅に合わせる
    s = max(1.2, 0.4 * q["fwhm"] / np.median(np.diff(t)) / 2.355)
    r = int(np.ceil(4 * s))
    x = np.arange(-r, r + 1)
    k = np.exp(-0.5 * (x / s) ** 2)
    k = k / k.sum() * (x ** 2 / s ** 4 - 1 / s ** 2)
    k -= k.mean()
    d = np.convolve(np.pad(y, r, mode="edge"), k, mode="valid")
    limit = 4 * estimate_noise(y) * float(np.sqrt((k ** 2).sum()))
    best = None
    for i in range(max(a, 1), min(b, len(t) - 2) + 1):
        if not (d[i] < d[i - 1] and d[i] <= d[i + 1] and d[i] < -limit):
            continue
        # 頂点に近すぎるものは、平らな頂点の角とみなして除く。基準は、肩と反対側の幅
        step, end = (-1, a) if i > c else (1, b)
        if abs(i - c) < 1.25 * _half_width(ys, c, end, step, line[c]):
            continue
        u, v = min(i, c), max(i, c)
        m = u + int(np.argmax(d[u:v + 1]))
        if d[m] - d[i] > limit and (best is None or d[i] < best[0]):
            best = d[i], float(t[m]), float(t[i])
    return best and best[1:]


def cut_peak(t, y, p, q, cut, top, name):
    """ピーク q を時間 cut で縦に区切り、時間 top がある側だけを返す。ベースラインは q のものを使う"""
    m = int(np.argmin(np.abs(t - cut)))
    a, b, c = (int(np.argmin(np.abs(t - v))) for v in (q["start"], q["end"], top))
    m = min(max(m, a), b)          # 区切る時間がピークの外なら、ピークの端で区切る
    a, b, step = (a, m, -1) if top < cut else (m, b, 1)
    if b - a < 2:
        return q
    ys, line = smooth(y, p["smooth_points"])[0], _line(t, (q["start"], q["base_start"]), (q["end"], q["base_end"]))
    w = _half_width(ys, c, a if step < 0 else b, step, line[c])
    height = float(ys[c] - line[c])
    return {**q, "rt": float(top), "start": float(t[a]), "end": float(t[b]), "height": height, "sn": height * q["sn"] / q["height"],
            "area": integrate(t, y, a, b, line), "base_start": float(line[a]), "base_end": float(line[b]),
            "fwhm": float(2 * w * np.median(np.diff(t))), "shape": _shape_score(ys, c, a, b, float(line[c]), w, w),
            "shoulder": name, "split": "cut"}


def gauss(t, center, width):
    return np.exp(-0.5 * ((t - center) / width) ** 2)


def fit_two(t, f, main_rt, side_rt, width, gap=None):
    """波形 f（ベースラインを引いた後）に、同じ幅の2本のガウス曲線を最小二乗法で当てはめる。
    gap を渡すと、2本の間隔を固定する。戻り値は (主の時間, 肩の時間, 幅, 主の高さ, 肩の高さ, 残り)"""
    def solve(x):
        # 位置と幅を決めれば、高さは直接計算できる
        w = np.exp(np.clip(x[1], np.log(width / 3), np.log(width * 3)))
        c = (x[0], x[0] + (x[2] if gap is None else gap))
        m = np.stack([gauss(t, c[0], w), gauss(t, c[1], w)], 1)
        h = np.maximum(np.linalg.lstsq(m, f, rcond=None)[0], 0)
        return (*c, w, *h), f - m @ h
    x = np.array([main_rt, np.log(width)] + ([side_rt - main_rt] if gap is None else []))
    out, r = solve(x)
    step = 1e-3
    for _ in range(60):
        # 値を少しずつ動かして残りの変化を調べ、残りが減る方向へ進む（レーベンバーグ・マーカート法）
        j = np.stack([(solve(x + d)[1] - r) / 1e-5 for d in np.eye(len(x)) * 1e-5], 1)
        a = j.T @ j
        x2 = x + np.linalg.solve(a + np.diag(step * np.diag(a) + 1e-9), -j.T @ r)
        out2, r2 = solve(x2)
        if r2 @ r2 < r @ r:
            done = r @ r - r2 @ r2 < 1e-8 * (r @ r)
            x, out, r, step = x2, out2, r2, step / 5
            if done:
                break
        else:
            step *= 5
            if step > 1e8:
                break
    return (*map(float, out), r)


def split_peak(t, y, p, q, cut, side_rt, name, gap=None):
    """肩のあるピーク q を2本に分け、name（main か shoulder）の側を返す。
    面積は、実際の波形から相手側のガウス曲線を引いて積分する。うまく合わなければ、時間 cut で縦に区切る"""
    a, b = (int(np.argmin(np.abs(t - q[k]))) for k in ("start", "end"))
    line = _line(t, (q["start"], q["base_start"]), (q["end"], q["base_end"]))
    noise, side = q["height"] / q["sn"], np.sign(side_rt - q["rt"])
    f = (y - line)[a:b + 1]
    # 幅の初めの見積もりには、肩と反対側の、重なっていない側を使う
    c = int(np.argmin(np.abs(t - q["rt"])))
    ys = smooth(y, 3)[0]
    w0 = _half_width(ys, c, a if side > 0 else b, -int(side), line[c]) / 1.1774 * float(np.median(np.diff(t)))
    m, s, w, hm, hs, rest = fit_two(t[a:b + 1], f, q["rt"], side_rt, w0, gap)
    good = (np.sqrt(np.mean(rest ** 2)) < max(2 * noise, 0.03 * q["height"]) and 0.5 < w / w0 < 1.5
            and abs(m - q["rt"]) < w0 and 0.8 * w < side * (s - m) < 5 * w and hm > hs and (gap is not None or hs > 0))
    if not good:
        return cut_peak(t, y, p, q, cut, side_rt if name == "shoulder" else q["rt"], name)
    own, other = ((m, hm), (s, hs)) if name == "main" else ((s, hs), (m, hm))
    area = integrate(t, y, a, b, line + other[1] * gauss(t, other[0], w))
    return {**q, "rt": own[0], "height": own[1], "sn": own[1] / noise, "area": area, "fwhm": 2.3548 * w,
            "shape": float(max(0.0, 1 - (rest ** 2).sum() / max(((f - f.mean()) ** 2).sum(), 1e-12))), "overlap": 0.0,
            "shoulder": name, "split": "gauss", "width": w, "other_rt": other[0], "other_height": other[1]}


def take_shoulder(main_rt, shoulder_rt, near, lo, hi):
    """主ピークと肩のどちらを取るか。選んだ範囲の中にあり、登録RT（near）に近い方。肩を取るなら True"""
    inside = [r for r in (main_rt, shoulder_rt) if lo <= r <= hi] or [main_rt, shoulder_rt]
    return min(inside, key=lambda r: abs(r - near)) == shoulder_rt


def split_shoulders(traces, results, slots, rt0, p, lo, hi):
    """肩のあるピークを重なった2本とみなし、片方だけを残す。2割以上のファイルに肩があれば、
    見つからなかったファイルも同じ位置で分ける（ファイルによって面積の意味が変わらないようにするため）"""
    for j, s in enumerate(slots, 1):
        whole = {i: q.get("whole", q) for i, qs in enumerate(results) for q in qs if q["slot"] == j}
        by_hand = any("whole" in q for qs in results for q in qs if q["slot"] == j)
        if by_hand:
            # 人が肩だけを選んだとき、肩が見えないファイルでは、分ける前のピークを波形全体から探す
            rt = float(np.median([q["rt"] for q in whole.values()]))
            for i, tr in enumerate(traces):
                near = [q for q in detect(*tr, p, tr[0][0], tr[0][-1]) if abs(q["rt"] - rt) <= p["common_tol"]] if tr and i not in whole else []
                if near:
                    whole[i] = min(near, key=lambda q: abs(q["rt"] - rt))
        seen = {i: f for i, q in whole.items() if (f := find_shoulder(*traces[i], q))}
        if not seen:
            continue
        right = [i for i in seen if seen[i][1] > whole[i]["rt"]]
        left = [i for i in seen if i not in right]
        same = max(right, left, key=len)
        common = len(same) >= COMMON_SHOULDER * len(whole)
        gap_cut, gap_top = np.median([[seen[i][0] - whole[i]["rt"], seen[i][1] - whole[i]["rt"]] for i in same], axis=0)
        main_rt = float(np.median([whole[i]["rt"] for i in whole]))
        near = rt0 if s["main"] else s["rt"]
        # 肩が見えないファイルは、見えたファイルと同じ間隔で当てはめる。肩がなければ、肩の高さは0に近くなる
        trial = [split_peak(*traces[i], p, whole[i], *seen[i], "main") for i in same] if common else []
        gaps = [q["other_rt"] - q["rt"] for q in trial if q["split"] == "gauss"]
        gap = float(np.median(gaps)) if gaps else float(gap_top)
        use = common and take_shoulder(main_rt, main_rt + gap_top, near, lo, hi)
        for i, q in whole.items():
            if i in seen:
                cut, top, fixed = *seen[i], None
            elif common:
                cut, top, fixed = q["rt"] + gap_cut, q["rt"] + gap, gap
            else:
                continue
            # 一部のファイルだけの肩は妨害とみなし、他のファイルと同じ主ピークの側を取る
            pick = use and (i in same or i not in seen) if common else by_hand and take_shoulder(q["rt"], top, near, lo, hi)
            if pick and not q["start"] <= top <= q["end"]:
                # ピークが肩の位置より手前で終わっている。肩の位置に別のピークがあればそれを取り、なければピークなしとする
                t = traces[i][0]
                other = [r for r in detect(*traces[i], p, t[0], t[-1]) if abs(r["rt"] - top) <= min(p["common_tol"], abs(r["rt"] - q["rt"]))]
                part = min(other, key=lambda r: abs(r["rt"] - top), default={**q, "sn": 0.0})
            else:
                part = split_peak(*traces[i], p, q, cut, top, "shoulder" if pick else "main", fixed)
            # 分けた結果、取る側がノイズと区別できないほど小さければ、ピークなしとする
            keep = [{**part, "slot": j}] if part["sn"] >= min(3.0, p["min_sn"]) else []
            results[i] = sorted([r for r in results[i] if r["slot"] != j] + keep, key=lambda r: r["slot"])
        left_rts = [q["rt"] for qs in results for q in qs if q["slot"] == j]
        s["rt"] = float(np.median(left_rts)) if left_rts else s["rt"]
    for qs in results:
        for q in qs:
            q.pop("whole", None)


def redetect(t, y, p, lo, hi, min_sn=None, near=None):
    """人が選んだ幅の中を再検出する。どのピークを取るかは幅の中で決め、ベースラインは波形全体を見て決める。
    幅の中だけで決めると、幅が狭いときにピークの裾をベースラインと間違え、面積が小さく出る。
    near（登録RT）を渡すと、肩のあるピークは2本とみなして片方だけを返す"""
    found = detect(t, y, p, lo, hi, min_sn)
    # まず普段のS/N比の基準で全体を見る。弱いピークで見つからなければ、基準を下げてもう一度見る
    for sn in (p["min_sn"], min_sn):
        whole = detect(t, y, p, t[0], t[-1], sn)
        same = [next((w for w in whole if abs(w["rt"] - q["rt"]) < 1e-6), None) for q in found]
        if all(same):
            break
    if not found or not any(same):
        # 頂点が幅の中になくても、肩だけが選ばれていれば、その肩を取る
        for w in detect(t, y, p, t[0], t[-1]):
            f = find_shoulder(t, y, w)
            if f and lo <= f[1] <= hi and not lo <= w["rt"] <= hi:
                part = split_peak(t, y, p, w, *f, "shoulder")
                return [part if near is not None else {**part, "whole": w}]
    if not all(same):
        return found          # 全体で見ると山の分け方が変わるときは、幅の中だけの結果を使う
    out = []
    for w in same:
        # ピークの両端が幅の外に出たら、幅の中に収めて積分し直す
        a = int(np.searchsorted(t, max(w["start"], lo)))
        b = int(np.searchsorted(t, min(w["end"], hi), side="right")) - 1
        line = _line(t, (w["start"], w["base_start"]), (w["end"], w["base_end"]))
        out.append({**w, "start": float(t[a]), "end": float(t[b]), "area": integrate(t, y, a, b, line),
                    "base_start": float(line[a]), "base_end": float(line[b])})
        # 肩のあるピークは、幅で切らずにピーク全体を2本に分ける
        f = find_shoulder(t, y, w)
        if near is None:
            out[-1]["whole"] = w
        elif f:
            pick = take_shoulder(w["rt"], f[1], near, lo, hi)
            out[-1] = split_peak(t, y, p, w, *f, "shoulder" if pick else "main")
    return out


def pick_at(t, y, p, rt, near):
    """人が指した時間 rt の近くのピークを1本返す。肩も候補に入れ、頂点がいちばん近いものを選ぶ。なければ None"""
    best = None
    for q in detect(t, y, p, t[0], t[-1], min_sn=min(2.0, p["min_sn"])):
        f = find_shoulder(t, y, q)
        for top, name in [(q["rt"], "main")] + ([(f[1], "shoulder")] if f else []):
            if abs(top - rt) <= near and (best is None or abs(top - rt) < best[0]):
                best = abs(top - rt), q, f, name
    if not best:
        return None
    _, q, f, name = best
    return split_peak(t, y, p, q, *f, name) if f else q


def integrate_exact(t, y, p, lo, hi):
    """指定した幅を、そのまま1本のピークとして積分する"""
    a, b = int(np.searchsorted(t, lo)), int(np.searchsorted(t, hi, side="right")) - 1
    if b - a < 2:
        return None
    ys, _ = smooth(y, p["smooth_points"])
    # 端の高さは、端に近い3点の平均を使う
    ea, eb = float(np.mean(y[max(0, a - 1):a + 2])), float(np.mean(y[b - 1:b + 2]))
    line = np.interp(t, [t[a], t[b]], [ea, eb])
    noise = estimate_noise(y)
    c = a + int(np.argmax(ys[a:b + 1] - line[a:b + 1]))
    height = float(ys[c] - line[c])
    wl, wr = _half_width(ys, c, a, -1, line[c]), _half_width(ys, c, b, 1, line[c])
    return {"rt": _apex_time(t, ys, c), "start": float(t[a]), "end": float(t[b]), "height": height,
            "sn": height / noise, "area": integrate(t, y, a, b, line),
            "base_start": float(line[a]), "base_end": float(line[b]),
            "fwhm": float((wl + wr) * np.median(np.diff(t))),
            "shape": _shape_score(ys, c, a, b, float(line[c]), wl, wr),
            "overlap": 0.0, "saturated": False}


def channel_peaks(t, y, p, lo, hi):
    """確認チャネルのピークを探す。RTの照合だけに使い、面積は使わない。肩の位置も候補に入れる"""
    out = []
    for q in detect(t, y, p, lo, hi):
        noise = q["height"] / q["sn"]
        out.append({"rt": q["rt"], "height": q["height"], "noise": noise})
        f = find_shoulder(t, y, q)
        if f:
            i = int(np.argmin(np.abs(t - f[1])))
            out.append({"rt": f[1], "height": max(float(smooth(y, 3)[0][i] - q["base_start"]), noise), "noise": noise})
    return out


def channel_match(q, mains, sub, p):
    """メインのピーク q と同じRTに、確認チャネルのピークがあるか。
    True：ある　False：見えるはずなのに、ない　None：確認チャネルが弱くて判断できない"""
    if not sub:
        return None
    if min(abs(s["rt"] - q["rt"]) for s in sub) <= p["channel_tol"]:
        return True
    # 他のピークでの高さの比から、確認チャネルに見えるはずの高さを見積もる
    ratios = [s["height"] / max(m["height"], 1e-9) for m in mains for s in sub if abs(s["rt"] - m["rt"]) <= p["channel_tol"]]
    if ratios and q["height"] * max(ratios) < 2 * p["min_sn"] * sub[0]["noise"]:
        return None
    return False


def find_common(cands, rt0, n_files, p, subs=None):
    """全ファイルの候補から、登録RTに近く、多くのファイルに共通するRTを選ぶ。
    subs（確認チャネルのピーク）を渡すと、確認チャネルとRTが合うものを優先する"""
    items = [(c["rt"], f, c["shape"], c["height"]) for f, cs in enumerate(cands) for c in cs]
    tol, groups = p["common_tol"], []
    while items and len(groups) < 6:
        rts = np.array([i[0] for i in items])
        best = None
        for c in rts:
            idx = np.where(np.abs(rts - c) <= tol)[0]
            files = {items[i][1] for i in idx}
            near = np.exp(-0.5 * ((c - rt0) / (p["rt_window"] / 2)) ** 2)
            tight = np.exp(-np.mean(np.abs(rts[idx] - c)) / tol)
            score = len(files) / n_files * near * np.mean([items[i][2] for i in idx]) * tight
            if best is None or score > best[0]:
                best = (score, idx, len(files))
        score, idx, count = best
        center = float(np.median(rts[idx]))
        groups.append({"rt": center, "score": float(score), "files": count,
                       "height": float(np.median([items[i][3] for i in idx]))})
        items = [it for it in items if abs(it[0] - center) > tol]
    if not groups:
        return []
    if subs:
        for g in groups:
            seen = []
            for cs, chans in zip(cands, subs):
                near = [c for c in cs if abs(c["rt"] - g["rt"]) <= tol]
                if near:
                    q = min(near, key=lambda c: abs(c["rt"] - g["rt"]))
                    seen += [m for m in (channel_match(q, cs, sub, p) for sub in chans) if m is not None]
            g["match"] = float(np.mean(seen)) if seen else None
        good = [g for g in groups if g["match"] is not None and g["match"] >= 0.5]
        # RTが合うものがあれば、合わないものは妨害とみなして除く。どれも合わなければ、メインだけで決める
        if good:
            groups = good[:1] + [g for g in groups if g is not good[0] and (g["match"] is None or g["match"] >= 0.5)]
    main = groups[0]
    main["main"] = True
    keep, others = [main], []
    for g in groups[1:]:
        if g["files"] / n_files >= p["common_fraction"] and g["height"] >= p["second_ratio"] * main["height"]:
            (keep if len(keep) < p["max_peaks"] else others).append(g)
    # 条件を満たすのに選ばなかった候補も、人が気づけるようにRTを残す
    main["others"] = sorted(g["rt"] for g in others)
    return [{"rt": g["rt"], "main": bool(g.get("main")), "others": g.get("others", [])} for g in sorted(keep, key=lambda g: g["rt"])]


def assign(peaks, slots, tol):
    """検出したピークを、いちばん近い共通RTの枠（P1、P2…）に割り当てる"""
    pairs = sorted((abs(pk["rt"] - s["rt"]), i, j) for i, pk in enumerate(peaks) for j, s in enumerate(slots))
    used_p, used_s, out = set(), set(), []
    for d, i, j in pairs:
        if d <= tol and i not in used_p and j not in used_s:
            used_p.add(i); used_s.add(j)
            out.append({**peaks[i], "slot": j + 1})
    return sorted(out, key=lambda q: q["slot"]), [peaks[i] for i in range(len(peaks)) if i not in used_p]


def process_molecule(traces, rt0, p, lo=None, hi=None, find=detect_auto, subs=None):
    """1分子について全ファイルをまとめて処理する。traces は (時間, 強度) または None のリスト。
    人が幅を選んだときは、find に redetect を渡す。
    subs は、ファイルごとの、確認チャネルのピーク（channel_peaks の結果）のリスト"""
    lo = rt0 - p["rt_window"] if lo is None else lo
    hi = rt0 + p["rt_window"] if hi is None else hi
    cands = [find(*tr, p, lo, hi) if tr else [] for tr in traces]
    n_files = max(1, sum(tr is not None for tr in traces))
    slots = find_common(cands, rt0, n_files, p, subs)
    if not slots:
        # 弱いピークでも、多くのファイルで同じRTにあれば本物の可能性が高いので採用する
        cands = [find(*tr, p, lo, hi, min_sn=min(3.0, p["min_sn"])) if tr else [] for tr in traces]
        slots = [s for s in find_common(cands, rt0, n_files, p, subs)
                 if sum(any(abs(c["rt"] - s["rt"]) <= p["common_tol"] for c in cs) for cs in cands) >= p["common_fraction"] * n_files]
    results = []
    for tr, cs in zip(traces, cands):
        got, _ = assign(cs, slots, p["common_tol"] * 1.5)
        if tr and len(got) < len(slots):
            # 共通RTに弱いピークがないか、基準を下げてもう一度探す
            weak, _ = assign(find(*tr, p, lo, hi, min_sn=min(3.0, p["min_sn"])), slots, p["common_tol"])
            have = {g["slot"] for g in got}
            used = [g["rt"] for g in got]
            got += [g for g in weak if g["slot"] not in have and all(abs(g["rt"] - r) > 1e-6 for r in used)]
            got.sort(key=lambda g: g["slot"])
        results.append(got)
    split_shoulders(traces, results, slots, rt0, p, lo, hi)
    return slots, results


def make_flags(peaks, slots, widths, p, has_trace=True, sub=()):
    """人の確認が必要な理由を並べる。空なら確認不要。sub は、このファイルの確認チャネルのピーク"""
    if not has_trace:
        return ["波形なし"]
    if not peaks:
        return ["ピークなし"]
    flags = []
    if len(peaks) != len(slots):
        flags.append("ピーク数の違い")
    for pk in peaks:
        slot = pk["slot"] - 1
        if slot < len(slots) and abs(pk["rt"] - slots[slot]["rt"]) > p["flag_rt"]:
            flags.append("RTのずれ")
        if any(channel_match(pk, peaks, s, p) is False for s in sub):
            flags.append("確認とRT不一致")
        if pk["sn"] < p["flag_sn"]:
            flags.append("低S/N")
        if pk["shape"] < p["flag_shape"]:
            flags.append("形状")
        w = widths.get(pk["slot"])
        if w and not 0.5 <= pk["fwhm"] / w <= 2:
            flags.append("幅")
        if pk.get("shoulder"):
            flags.append("肩を縦に区切り" if pk.get("split") == "cut" else "肩を分離")
        elif pk["overlap"] > p["flag_overlap"]:
            flags.append("重なり")
        if pk["saturated"]:
            flags.append("頭打ち")
    return list(dict.fromkeys(flags))
