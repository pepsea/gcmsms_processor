"""正解の面積が分かっている人工波形で、計算の正しさを確かめる"""
import sys, pathlib
sys.path.insert(0, str(pathlib.Path(__file__).parents[1]))
import numpy as np
from app.peaks import DEFAULT_PARAMS as P, detect, redetect, process_molecule, integrate_exact, make_flags, split_peak

T = np.arange(4, 6, 1 / 60)          # 1秒に1点
def g(c, h, s, t=T): return h * np.exp(-0.5 * ((t - c) / s) ** 2)
def true_area(h, s): return h * s * np.sqrt(2 * np.pi) * 60
def tail(c, h, s, tau):
    """裾を引くピーク：ガウスを指数関数でぼかしたもの。面積はガウスと同じ"""
    fine = np.arange(3, 8, 1 / 600)
    k = np.exp(-np.arange(0, 10 * tau, 1 / 600) / tau); k /= k.sum()
    return np.interp(T, fine, np.convolve(g(c, h, s, fine), k)[:len(fine)])

def errs(make, area, n=200, noise=100, which=0, count=1):
    rng, out, ok = np.random.default_rng(1), [], 0
    for _ in range(n):
        y = make() + 500 + rng.normal(0, noise, len(T))
        ps = detect(T, y, P, 4.3, 5.7)
        if len(ps) == count:
            ok += 1; out.append(ps[which]["area"] / area - 1)
    return np.array(out), ok / n

def test_gaussian_area():
    e, ok = errs(lambda: g(5, 1e4, .05), true_area(1e4, .05))
    print("ガウス SN100", e.mean(), e.std(), ok); assert ok > .98 and abs(e.mean()) < .02 and np.mean(abs(e) < .05) > .95

def test_tailing_is_one_peak_and_area_follows_shape():
    e, ok = errs(lambda: tail(5, 1e4, .04, .06), true_area(1e4, .04))
    print("裾引き", e.mean(), e.std(), ok); assert ok > .97 and abs(e.mean()) < .05

def test_low_sn():
    e, ok = errs(lambda: g(5, 1e3, .05), true_area(1e3, .05))
    print("SN10", e.mean(), e.std(), np.mean(abs(e) < .05), ok); assert ok > .9 and abs(e.mean()) < .05

def test_sn30():
    e, ok = errs(lambda: g(5, 3e3, .05), true_area(3e3, .05), n=500)
    print("SN30", e.mean(), e.std(), np.mean(abs(e) < .05), ok); assert np.mean(abs(e) < .10) > .95

def test_two_peaks_split():
    f = lambda: g(4.9, 1e4, .04) + g(5.08, 5e3, .04)
    for w, h in ((0, 1e4), (1, 5e3)):
        e, ok = errs(f, true_area(h, .04), which=w, count=2)
        print("2本", w, e.mean(), e.std(), ok); assert ok > .98 and abs(e.mean()) < .07  # 谷で縦に区切るため、少しずれる

def test_overlapped_small_peak_keeps_its_tail():
    """重なった小さい方のピークも、裾の終わりまで積分する（途中で切らない）。左右どちらが小さくても同じ"""
    for name, big, small, which in (("後ろが小さい", 4.9, 5.08, 1), ("前が小さい", 5.08, 4.9, 0)):
        e, ok = errs(lambda: g(big, 1e4, .04) + g(small, 5e3, .04), true_area(5e3, .04), which=which, count=2)
        print("重なり", name, e.mean(), e.std(), ok); assert ok > .98 and abs(e.mean()) < .02 and np.mean(abs(e) < .05) > .95

def test_drifting_baseline():
    e, ok = errs(lambda: g(5, 1e4, .05) + 2000 * (T - 4), true_area(1e4, .05))
    print("傾き", e.mean(), ok); assert ok > .95 and abs(e.mean()) < .03

def test_shoulder_stays_one():
    _, ok = errs(lambda: g(5, 1e4, .05) + g(5.07, 3e3, .05), 1); assert ok > .95

def test_noise_only():
    rng = np.random.default_rng(3)
    hit = np.mean([len(detect(T, 500 + rng.normal(0, 100, len(T)), P, 4.5, 5.5)) > 0 for _ in range(300)])
    print("ノイズだけで誤検出", hit); assert hit < .02

def test_common_rt_beats_taller_single():
    """1ファイルだけにある高い妨害ピークではなく、共通RTのピークを選ぶ"""
    rng = np.random.default_rng(2); tr = []
    for i in range(10):
        y = g(5 + rng.normal(0, .015), 5e3, .04) + 300 + rng.normal(0, 60, len(T))
        if i == 3: y += g(5.3, 3e4, .04)
        tr.append((T, y))
    slots, res = process_molecule(tr, 4.95, P)
    assert len(slots) == 1 and all(len(r) == 1 and abs(r[0]["rt"] - 5) < .06 for r in res)

def test_two_common_peaks():
    rng = np.random.default_rng(2)
    tr = [(T, g(4.9, 5e3, .04) + g(5.1, 4e3, .04) + rng.normal(300, 50, len(T))) for _ in range(8)]
    # 設定で2本にしたときは、2本とも取れる
    slots, res = process_molecule(tr, 4.9, {**P, "max_peaks": 2})
    assert len(slots) == 2 and all([q["slot"] for q in r] == [1, 2] for r in res)
    # 普段は、登録RTに近い1本だけを取る。選ばなかった候補のRTは残す
    for rt0, take, other, h in ((4.9, 4.9, 5.1, 5e3), (5.1, 5.1, 4.9, 4e3)):
        slots, res = process_molecule(tr, rt0, P)
        assert len(slots) == 1 and abs(slots[0]["rt"] - take) < .02
        assert len(slots[0]["others"]) == 1 and abs(slots[0]["others"][0] - other) < .02
        e = [r[0]["area"] / true_area(h, .04) - 1 for r in res]
        print("1本だけ", rt0, np.mean(e)); assert all(len(r) == 1 for r in res) and abs(np.mean(e)) < .05

def test_neighbour_does_not_bend_baseline():
    """隣に3倍の高さの妨害ピークがあっても、面積が変わらない"""
    e, ok = errs(lambda: g(4.9, 1e4, .045) + g(5.23, 3e4, .045), true_area(1e4, .045), count=2)
    print("隣に妨害", e.mean(), e.std(), ok); assert ok > .98 and abs(e.mean()) < .02

def test_narrow_range_keeps_area():
    """人が狭い幅（±3σ）を選んでも、面積が小さく出ない"""
    rng, s = np.random.default_rng(4), .04
    for near, gap, slope in ((0, .4, 0), (2e4, .4, 0), (5e3, .18, 0), (5e3, .18, 2000)):    # 幅の外に隣のピークや、ベースラインの傾きがある場合も確かめる
        e = [redetect(T, g(5, 1e4, s) + g(5 + gap, near, s) + slope * (T - 4) + 500 + rng.normal(0, 100, len(T)), P, 5 - 3 * s, 5 + 3 * s, min_sn=2)[0]["area"]
             / true_area(1e4, s) - 1 for _ in range(200)]
        print("狭い幅", near, gap, slope, np.mean(e), np.std(e)); assert abs(np.mean(e)) < .02

def test_exact_width():
    r = integrate_exact(T, g(5, 1e4, .05) + 500, P, 4.8, 5.2)
    assert abs(r["area"] / true_area(1e4, .05) - 1) < .01

def shoulder_files(ratios, gap=.15, h=1e4, noise=100, seed=6):
    """主ピーク（5.00分）と、高さの比が ratios の肩を持つファイルを作る"""
    rng = np.random.default_rng(seed)
    return [(T, g(5, h, .05) + g(5 + gap, r * h, .05) + 500 + rng.normal(0, noise, len(T))) for r in ratios]

def test_shoulder_takes_the_one_near_registered_rt():
    """肩は重なった2本とみなし、登録RTに近い方だけを取る"""
    tr = shoulder_files([.4] * 8)
    for rt0, rt, true in ((5.0, 5.0, true_area(1e4, .05)), (5.15, 5.15, true_area(4e3, .05))):
        slots, res = process_molecule(tr, rt0, P)
        e = [r[0]["area"] / true - 1 for r in res]
        print("肩", rt0, np.mean(e), np.std(e))
        assert len(slots) == 1 and abs(slots[0]["rt"] - rt) < .03
        assert all(len(r) == 1 and r[0]["shoulder"] and abs(r[0]["rt"] - rt) < .04 for r in res) and abs(np.mean(e)) < .05

def test_shoulder_is_split_in_every_file_when_common():
    """肩が一定の割合で見つかれば、小さくて見逃したファイルも同じ位置で分ける"""
    _, res = process_molecule(shoulder_files([.4, .4, .4, .4, .3, .15, .1, .12]), 5, P)
    e = np.array([r[0]["area"] for r in res]) / true_area(1e4, .05) - 1
    print("肩 全ファイル", e); assert all(r[0]["shoulder"] for r in res) and abs(e).max() < .08

def test_shoulder_in_one_file_does_not_change_others():
    tr = shoulder_files([0, 0, 0, .4, 0, 0, 0, 0])
    _, res = process_molecule(tr, 5, P)
    assert [bool(r[0].get("shoulder")) for r in res] == [i == 3 for i in range(8)]
    assert abs(res[3][0]["area"] / true_area(1e4, .05) - 1) < .05

def test_no_false_shoulder():
    """左右対称、裾引き、頭打ちのピークは分けない"""
    rng = np.random.default_rng(8)
    shapes = [g(5, 1e4, .05), g(5, 1e3, .05), tail(5, 1.8e4, .04, .06), tail(5, 2.5e4, .04, .12), np.minimum(g(5, 3e4, .05), 1.5e4),
              1e4 * np.exp(-((T - 5) / .1) ** 4)]
    for i, y in enumerate(shapes):
        hit = [bool(r[0].get("shoulder")) for _ in range(200) for r in process_molecule([(T, y + 500 + rng.normal(0, 100, len(T)))], 5, P)[1] if r]
        print("肩の誤判定", i, np.mean(hit)); assert len(hit) > 190 and np.mean(hit) < .01

def test_pick_shoulder_by_hand():
    """人が肩だけを選べば肩を、主ピークを含めて選べば登録RTに近い方を取る"""
    t, y = shoulder_files([.4])[0]
    for lo, hi, rt, true in ((5.09, 5.3, 5.15, 4e3), (4.8, 5.35, 5.0, 1e4)):
        q, = redetect(t, y, P, lo, hi, min_sn=2, near=5.0)
        print("手で選ぶ", lo, hi, q["rt"], q["area"] / true_area(true, .05) - 1)
        assert abs(q["rt"] - rt) < .04 and abs(q["area"] / true_area(true, .05) - 1) < .08

def test_shoulder_area_is_wave_minus_other_gaussian():
    """肩は、実際の波形から相手側のガウス曲線を引いて面積を出す。近い肩でも、縦に区切るより正確"""
    tr = shoulder_files([.5] * 30, gap=.125)
    for rt0, h in ((5.0, 1e4), (5.125, 5e3)):
        _, res = process_molecule(tr, rt0, P)
        e = np.array([r[0]["area"] for r in res]) / true_area(h, .05) - 1
        print("ガウス差し引き", rt0, e.mean(), e.std())
        assert all(r[0]["split"] == "gauss" for r in res) and abs(e.mean()) < .03 and e.std() < .05

def test_file_without_shoulder_gets_no_shoulder_area():
    """肩を取る分子で、肩のないファイルの主ピークの裾を、肩と数えない"""
    _, res = process_molecule(shoulder_files([.4] * 6 + [0] * 4), 5.15, P)
    a = [r[0]["area"] / true_area(4e3, .05) if r else 0 for r in res]
    print("肩なしファイル", np.round(a, 3)); assert np.all(np.abs(np.array(a[:6]) - 1) < .08) and max(a[6:]) < .03

def test_bad_fit_falls_back_to_vertical_split():
    """ガウス曲線に合わない形（強い裾引き）では、縦に区切る方法に戻し、印を付ける"""
    rng = np.random.default_rng(9)
    y = tail(5, 2.5e4, .03, .1) + g(5.3, 5e3, .03)
    q = detect(T, y + 500 + rng.normal(0, 30, len(T)), P, 4.3, 5.7)[0]
    part = split_peak(T, y + 500, P, {**q, "end": 5.5}, 5.2, 5.3, "main")
    assert part["split"] == "cut" and "肩を縦に区切り" in make_flags([{**part, "slot": 1}], [{"rt": part["rt"]}], {}, P)

def test_neighbour_at_window_edge():
    """探す範囲の端（登録RT±0.5分）に隣の高いピークがかかっても、面積が狂わない"""
    rng, worst = np.random.default_rng(12), []
    for gap in np.arange(.40, .66, .02):
        for side in (-1, 1):
            tr = [(T, g(5, 5e3, .04) + g(5 + side * gap, 1e4, .04) + 500 + rng.normal(0, 60, len(T))) for _ in range(6)]
            _, res = process_molecule(tr, 5, P)
            e = [r[0]["area"] / true_area(5e3, .04) - 1 for r in res if r and abs(r[0]["rt"] - 5) < .05]
            assert len(e) == 6
            worst += e
    print("範囲の端の隣ピーク 最大のずれ", max(worst, key=abs)); assert np.mean(np.abs(worst) < .05) > .95 and max(np.abs(worst)) < .10

def shoulder_missing(side, own, tau=.02, after=0):
    """肩のある8ファイルと、ピークが肩の手前で終わる4ファイル。own なら、肩の物質が離れた1本のピークとして出ている。
    after は、ピークの後の信号の高さ"""
    t, rng = 5 + side * (np.arange(560) - 280) / 200, np.random.default_rng(3)
    files = [g(5, 1e5, .05, t) + g(5 + side * .13, 4e4, .05, t) + rng.normal(0, 30, 560) for _ in range(8)]
    for h in (1e5, 3e4, 1e4, 3e3):
        # 主ピークは細く、頂点の後ろに短い裾がある。その先は、装置が小さい信号を0にしている
        y = g(5, h, .02, t) + np.where(side * (t - 5) > 0, .3 * h * np.exp(-np.abs(t - 5) / tau), 0)
        y = np.where(side * (t - 5) > .1, after * (side * (t - 5) > .22), y + 20 * (side * (t - 5) < 0))
        files.append(y + (g(5 + side * .15, h, .008, t) if own else 0))
    if side < 0:
        t, files = t[::-1], [y[::-1] for y in files]
    return [(t, y) for y in files]

def test_peak_ending_before_shoulder():
    """落ちた例：ピークが肩の位置より手前で終わり、共通の肩の位置に何もない。主ピークの面積を肩の値として出してもいけない"""
    for side in (1, -1):
        for own, tau, after in ((False, .02, 0), (False, .03, 1000), (True, .02, 0)):
            traces = shoulder_missing(side, own, tau, after)
            _, res = process_molecule(traces, 5 + side * .13, P)
            assert all(r and r[0]["shoulder"] == "shoulder" for r in res[:8])
            print(side, own, after, [(round(q["rt"], 3), round(q["area"])) for r in res[8:] for q in r])
            if own:
                assert all(r and abs(r[0]["rt"] - 5 - side * .15) < .01 and abs(r[0]["area"] / true_area(h, .008) - 1) < .1 for r, h in zip(res[8:], (1e5, 3e4, 1e4, 3e3)))
            else:
                assert not any(res[8:])
