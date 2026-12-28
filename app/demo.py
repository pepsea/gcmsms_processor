"""練習・検証用の人工データを作る。実在の試料とは関係ない"""
import base64, csv, pathlib, zlib
import numpy as np


def _array(x, cv, name, unit):
    b = base64.b64encode(zlib.compress(np.asarray(x, "<f8").tobytes(), 1)).decode()
    return (f'<binaryDataArray encodedLength="{len(b)}"><cvParam cvRef="MS" accession="MS:1000523" name="64-bit float" value=""/>'
            f'<cvParam cvRef="MS" accession="MS:1000574" name="zlib compression" value=""/>'
            f'<cvParam cvRef="MS" accession="{cv}" name="{name}" value="" {unit}/><binary>{b}</binary></binaryDataArray>')


def write_mzml(path, chroms):
    """chroms は (Q1, Q3, 時間[分], 強度) のリスト"""
    with open(path, "w", encoding="utf-8") as f:
        f.write('<?xml version="1.0" encoding="utf-8"?>\n<mzML xmlns="http://psi.hupo.org/ms/mzml" version="1.1.0"><run id="demo">'
                f'<chromatogramList count="{len(chroms)}">')
        for i, (q1, q3, t, y) in enumerate(chroms):
            f.write(f'<chromatogram index="{i}" id="SRM SIC Q1={q1} Q3={q3}" defaultArrayLength="{len(t)}">'
                    '<cvParam cvRef="MS" accession="MS:1001473" name="selected reaction monitoring chromatogram" value=""/>')
            for tag, mz in (("precursor", q1), ("product", q3)):
                f.write(f'<{tag}><isolationWindow><cvParam cvRef="MS" accession="MS:1000827" name="isolation window target m/z" value="{mz}"/></isolationWindow></{tag}>')
            f.write('<binaryDataArrayList count="2">' + _array(t, "MS:1000595", "time array", 'unitAccession="UO:0000031" unitName="minute"')
                    + _array(y, "MS:1000515", "intensity array", "") + '</binaryDataArrayList></chromatogram>')
        f.write("</chromatogramList></run></mzML>")


def shape(t, c, h, s, tau):
    """裾を引く、現実に近いピーク"""
    k = np.arange(0, 6, 0.4)
    w = np.exp(-k); w /= w.sum()
    return h * sum(wi * np.exp(-0.5 * ((t - c - ki * tau) / s) ** 2) for wi, ki in zip(w, k))


# 操作を試すための例。(名前, 登録RT, 主ピークのRT, もう1本までの間隔, もう1本の高さの比の範囲, もう1本がないファイルの割合, 確認チャネルの有無)
EXAMPLES = [("Ex1_shoulder_take_main", 14.0, 14.0, .15, (.3, .6), 0, False),       # 肩あり。主ピークを取る
            ("Ex2_shoulder_take_side", 15.15, 15.0, .15, (.3, .6), .2, False),      # 肩あり。肩を取る。肩のないファイルもある
            ("Ex3_shoulder_too_close", 16.0, 16.0, .10, (.3, .3), 0, False),        # 肩が近すぎて見つからない
            ("Ex4_switch_to_second", 17.0, 17.02, .33, (.4, .6), 0, False),        # 2本ある。登録RTに近い前の1本が選ばれる。後ろの1本に切り替える
            ("Ex5_match_sub_channel", 18.05, 18.0, .35, (.4, .6), 0, True)]  # 高いピークはメインだけの妨害。確認チャネルとRTが合う後ろを取る


def example_traces(k, seed):
    """k番目のファイルの、例の波形を作る"""
    rng, out = np.random.default_rng([seed, 100, k]), []
    for _, _, main, gap, ratio, none, sub in EXAMPLES:
        t = np.arange(main - 1, main + 1, 1 / 60)
        c, h = main + rng.normal(0, .015), 3e4 * rng.lognormal(0, .3)
        side = 0 if k % 5 == 4 and none else rng.uniform(*ratio)
        y = shape(t, c, h, .05, 0) + shape(t, c + gap, h * side, .05, 0) + 200
        ys = shape(t, c + gap, h * side * .45, .05, 0) + 150 if sub else None
        out.append((t, *(None if v is None else np.maximum(v + rng.normal(0, 1, len(t)) * np.sqrt(60 ** 2 + v), 0) for v in (y, ys))))
    return out


def make_demo(folder, n_files=20, n_mol=24, seed=7):
    folder = pathlib.Path(folder)
    rng = np.random.default_rng(seed)
    mols = []
    for i in range(n_mol):
        kind = "normal"
        if i % 6 == 3: kind = "two"          # 2本のピークを持つ分子
        if i % 8 == 5: kind = "interference" # 一部のファイルに妨害ピーク
        if i % 8 == 6: kind = "weak"         # 信号が弱い分子
        mols.append({"name": f"Compound_{i + 1:03d}", "q1": round(180 + i * 3.7 % 600 + i * .01, 2), "q3": round(80 + i * 2.3 % 300, 2),
                     "rt": round(1.5 + 12 * i / n_mol, 2), "kind": kind, "h": 10 ** rng.uniform(4, 5.3),
                     "s": rng.uniform(.03, .045), "tau": rng.uniform(.0, .035), "off": rng.normal(0, .04)})
    mols[0].update(name="IS_1", kind="normal", h=8e4)
    # 3分子に1つは確認チャネルを1本、12分子に1つは2本持つ。比はメインに対する高さ
    for i, m in enumerate(mols):
        m["subs"] = [(round(m["q3"] + 20.5 + 14 * k, 2), (.45, .2)[k]) for k in range(2 if i % 12 == 5 else i % 3 == 2)]
    rng2 = np.random.default_rng(seed + 1)
    with open(folder / "molecules.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["name", "q1", "q3", "rt", "is_name", "channel"])
        for m in mols:
            w.writerow([m["name"], m["q1"], m["q3"], m["rt"], "" if m["name"] == "IS_1" else "IS_1", "main"])
            for q3, _ in m["subs"]:
                w.writerow([m["name"], m["q1"], q3, m["rt"], "", "sub"])
        for i, (name, rt, *_, sub) in enumerate(EXAMPLES):
            w.writerow([name, 900 + 10 * i, 500, rt, "IS_1", "main"])
            if sub:
                w.writerow([name, 900 + 10 * i, 520, rt, "", "sub"])
    for k in range(n_files):
        drift, chroms = rng.normal(0, .02), []
        for m in mols:
            t = np.arange(m["rt"] - 1, m["rt"] + 1, 1 / 60)
            c = m["rt"] + m["off"] + drift + rng.normal(0, .006)
            h = m["h"] * rng.lognormal(0, .35) * (.02 if m["kind"] == "weak" else 1)
            y = shape(t, c, h, m["s"], m["tau"])
            if m["kind"] == "two":
                y += shape(t, c + .2, h * .6, m["s"], m["tau"])
            if m["kind"] == "interference" and k % 5 == 2:
                y += shape(t, c + .33, h * 3, m["s"], .02)
            y += 200 + 60 * (t - t[0]) + rng.normal(0, 1, len(t)) * np.sqrt(60 ** 2 + y)
            chroms.append((m["q1"], m["q3"], t, np.maximum(y, 0)))
            for q3, ratio in m["subs"]:
                # 妨害ピークはメインだけに出る（確認チャネルを見れば区別できる例）
                ys = shape(t, c, h * ratio, m["s"], m["tau"]) + (shape(t, c + .2, h * .6 * ratio, m["s"], m["tau"]) if m["kind"] == "two" else 0)
                ys += 150 + rng2.normal(0, 1, len(t)) * np.sqrt(50 ** 2 + ys)
                chroms.append((m["q1"], q3, t, np.maximum(ys, 0)))
        for i, (t, y, ys) in enumerate(example_traces(k, seed)):
            chroms += [(900 + 10 * i, 500, t, y)] + ([(900 + 10 * i, 520, t, ys)] if ys is not None else [])
        write_mzml(folder / f"Sample_{k + 1:03d}.mzML", chroms)
