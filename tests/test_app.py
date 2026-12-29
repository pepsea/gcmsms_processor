"""読み込み・修正・履歴・出力がつながって動くことを確かめる"""
import os, pathlib, sys, tempfile, time
os.environ["MRM_DATA"] = tempfile.mkdtemp()
sys.path.insert(0, str(pathlib.Path(__file__).parents[1]))
import numpy as np
from fastapi.testclient import TestClient
from app import db, main
from app.demo import make_demo, write_mzml
from app.mzml import read_mrm

c = TestClient(main.app, base_url="http://127.0.0.1")

def wait():
    while c.get("/api/progress").json()["running"]: time.sleep(.05)
    assert not c.get("/api/progress").json()["error"]

def upload(folder, listfile="molecules.csv", extra=()):
    fs = [("files", (p.name, p.read_bytes())) for p in sorted(pathlib.Path(folder).glob("*.mzML"))] + list(extra)
    return c.post("/api/import", files=fs + [("mol_list", ("m.csv", (pathlib.Path(folder) / listfile).read_bytes()))])

def test_mzml_roundtrip(tmp_path):
    t, y = np.linspace(1, 2, 50), np.arange(50.)
    write_mzml(tmp_path / "a.mzML", [(200.1, 100.2, t, y)])
    q1, q3, t2, y2 = next(read_mrm(tmp_path / "a.mzML"))
    assert (q1, q3) == (200.1, 100.2) and np.allclose(t, t2) and np.allclose(y, y2)

def test_flow(tmp_path):
    make_demo(tmp_path, 6, 12)
    # 壊れたファイルが混ざっても、他のファイルは処理される
    assert upload(tmp_path, extra=[("files", ("broken.mzML", b"<mzML>"))]).status_code == 200
    wait()
    st = c.get("/api/state").json()
    assert len(st["files"]) == 7 and [f["name"] for f in st["files"] if f["error"]] == ["broken"]
    m = c.get("/api/molecule/4").json()
    # 2本のピークを持つ分子でも、取るのは1本だけ
    assert len(m["slots"]) == 1 and len(m["slots"][0]["others"]) == 1 and all(len(f["peaks"]) <= 1 for f in m["files"])
    # 手で広く選んでも1本だけで、1ファイルずつでも全ファイルでも同じピークになる
    wide = {"mol": 4, "file": m["files"][1]["file"], "action": "redetect", "start": m["slots"][0]["rt"] - .2, "end": m["slots"][0]["rt"] + .4}
    got = []
    for every in (False, True):
        assert c.post("/api/edit", json={**wide, "all_files": every}).status_code == 200
        got.append(c.get("/api/molecule/4").json()["files"][1]["peaks"])
        assert c.post("/api/undo", json={}).status_code == 200
    assert len(got[0]) == 1 and got[0][0]["area"] == got[1][0]["area"] and abs(got[0][0]["rt"] - m["slots"][0]["rt"]) < .1
    undone = len(c.get("/api/export/history.csv").text.strip().splitlines()) - 1
    auto = m["files"][1]["peaks"]
    other = m["files"][2]["peaks"]
    r = {"mol": 4, "file": m["files"][1]["file"], "action": "redetect", "start": auto[0]["start"], "end": auto[0]["end"], "user": "a"}
    assert c.post("/api/edit", json=r).status_code == 200
    m = c.get("/api/molecule/4").json()
    assert len(m["files"][1]["peaks"]) == 1 and m["files"][2]["peaks"] == other      # 他のファイルは変わらない
    # 修正した波形だけに、画面で印を付けられる
    marks = lambda f: [x["name"] for x in c.get(f"/api/overview/{m['files'][f]['file']}").json() if x["edited"]]
    assert marks(1) == [m["name"]] and marks(2) == [] and [x["edited"] for x in c.get("/api/state").json()["molecules"] if x["id"] == 4] == [1]
    # パラメーターを変えても、人の修正は残る
    p = c.get("/api/params").json()["values"]
    assert c.post("/api/params", json={"values": {**p, "min_sn": 6}}).status_code == 200
    wait()
    assert c.get("/api/molecule/4").json()["files"][1]["status"] == "manual"
    assert c.post("/api/undo", json={}).status_code == 200
    assert c.get("/api/molecule/4").json()["files"][1]["peaks"] == auto
    assert len(c.get("/api/export/history.csv").text.strip().splitlines()) == 3 + undone
    assert len(c.get("/api/export/areas.csv").text.strip().splitlines()) == 8
    # 新しく読み込んでも、前のデータは残る
    c.post("/api/demo"); wait()
    assert list((db.DATA / "old").glob("*.db"))

def test_bad_list(tmp_path):
    make_demo(tmp_path, 1, 2)
    (tmp_path / "bad.csv").write_text("name,q1,q3,rt\nA,1,x,2\n")
    r = upload(tmp_path, "bad.csv")
    assert r.status_code == 400 and "2 行目" in r.json()["detail"]

def test_channels(tmp_path):
    """同じ名前の行は1分子の複数チャネル。面積はメインだけから出る"""
    t = np.arange(4, 6, 1 / 60)
    g = lambda h, c: h * np.exp(-0.5 * ((t - c) / .05) ** 2) + 100 + np.random.default_rng(0).normal(0, 10, len(t))
    for i in range(3):
        write_mzml(tmp_path / f"s{i}.mzML", [(200, 100, t, g(1e4, 5)), (200, 120, t, g(5e4, 5.3)), (200, 140, t, g(2e3, 5))])
    (tmp_path / "m.csv").write_text("name,q1,q3,rt,channel\nA,200,120,5,sub\nA,200,100,5,main\nA,200,140,,sub\n")
    assert upload(tmp_path, "m.csv").status_code == 200
    wait()
    assert len(c.get("/api/state").json()["molecules"]) == 1
    m = c.get("/api/molecule/1").json()
    assert m["q3"] == 100 and m["subs"] == [[200, 120], [200, 140]]
    f = m["files"][0]
    assert len(f["subs"]) == 2 and len(f["peaks"]) == 1 and abs(f["peaks"][0]["rt"] - 5) < .02
    assert abs(f["peaks"][0]["area"] / (1e4 * .05 * np.sqrt(2 * np.pi) * 60) - 1) < .03
    assert c.get("/api/export/areas.csv").text.lstrip("\ufeff").splitlines()[0] == "file,A"
    (tmp_path / "m2.csv").write_text("name,q1,q3,rt,channel\nA,200,120,5,main\nA,200,100,5,main\n")
    assert upload(tmp_path, "m2.csv").status_code == 400

def test_redetect_all_files(tmp_path):
    """幅の中を全ファイルで再検出し、1回の「元に戻す」で全部戻る"""
    t = np.arange(4, 6, 1 / 60)
    g = lambda h, c: h * np.exp(-0.5 * ((t - c) / .04) ** 2)
    for i in range(5):
        # 登録RTの近くに高いピーク、5.42分に目的のピーク。最後のファイルには目的のピークがない
        y = g(2e4, 5) + (g(1e4, 5.42) if i < 4 else 0) + 100 + np.random.default_rng(i).normal(0, 10, len(t))
        write_mzml(tmp_path / f"s{i}.mzML", [(200, 100, t, y)])
    (tmp_path / "m.csv").write_text("name,q1,q3,rt\nA,200,100,5\n")
    assert upload(tmp_path, "m.csv").status_code == 200
    wait()
    keys = ("peaks", "status", "approved", "flags")
    look = lambda: (lambda m: (m["slots"], [{k: f[k] for k in keys} for f in m["files"]]))(c.get("/api/molecule/1").json())
    first = c.get("/api/molecule/1").json()["files"][0]["file"]
    # 1ファイルを先に手で直しておく
    r = {"mol": 1, "file": first, "action": "redetect", "start": 4.8, "end": 5.17}
    assert c.post("/api/edit", json=r).status_code == 200
    before = look()

    r = {"mol": 1, "file": first, "action": "redetect", "start": 5.2, "end": 5.64, "all_files": True}
    a = c.post("/api/edit", json=r).json()
    assert (a["changed"], a["missed"]) == (4, 1)
    slots, files = look()
    assert len(slots) == 1 and abs(slots[0]["rt"] - 5.42) < .02
    for f in files[:4]:
        assert len(f["peaks"]) == 1 and abs(f["peaks"][0]["rt"] - 5.42) < .02
        assert abs(f["peaks"][0]["area"] / (1e4 * .04 * np.sqrt(2 * np.pi) * 60) - 1) < .03
        assert f["status"] == "manual" and not f["approved"] and not f["flags"]     # 承認済みにはしない
    # 1ファイルずつ再検出したときと、同じ面積になる
    c.post("/api/edit", json={**r, "all_files": False})
    assert look()[1][0]["peaks"][0]["area"] == files[0]["peaks"][0]["area"]
    assert c.post("/api/undo", json={}).status_code == 200
    # 見つからないファイルは前の結果のままで、共通RTと違うので要確認になる
    assert files[4]["peaks"] == before[1][4]["peaks"] and files[4]["flags"]

    assert c.post("/api/undo", json={}).status_code == 200
    assert look() == before
    # その前の、1ファイルだけの修正も続けて戻せる
    assert c.post("/api/undo", json={}).status_code == 200
    assert look()[1][0]["status"] == "auto"

    # 「幅のまま積分」も全ファイルに使える
    a = c.post("/api/edit", json={**r, "action": "exact"}).json()
    assert (a["changed"], a["missed"]) == (5, 0)
    assert all(abs(f["peaks"][0]["start"] - 5.2) < .02 for f in look()[1])
    # 幅が狭すぎて何も見つからなければ、何も変えない
    now = look()
    assert c.post("/api/edit", json={**r, "start": 5.2, "end": 5.21}).status_code == 422
    assert look() == now

def test_shoulder_by_hand(tmp_path):
    """肩だけを全ファイルで選ぶと、どのファイルも肩が取れ、1回で元に戻せる"""
    t = np.arange(4, 6, 1 / 60)
    g = lambda h, c: h * np.exp(-0.5 * ((t - c) / .05) ** 2)
    for i, ratio in enumerate([.4, .4, .4, .3, .12]):
        y = g(1e4, 5) + g(ratio * 1e4, 5.15) + 500 + np.random.default_rng(i).normal(0, 100, len(t))
        write_mzml(tmp_path / f"s{i}.mzML", [(200, 100, t, y)])
    (tmp_path / "m.csv").write_text("name,q1,q3,rt\nA,200,100,5\n")
    assert upload(tmp_path, "m.csv").status_code == 200
    wait()
    look = lambda: [(f["peaks"], f["status"], f["flags"]) for f in c.get("/api/molecule/1").json()["files"]]
    auto = look()
    assert all(len(p) == 1 and p[0]["shoulder"] == "main" and "肩を分離" in fl for p, _, fl in auto)
    first = c.get("/api/molecule/1").json()["files"][0]["file"]
    r = {"mol": 1, "file": first, "action": "redetect", "start": 5.09, "end": 5.32}
    assert c.post("/api/edit", json=r).status_code == 200
    one = look()[0][0][0]
    assert c.post("/api/undo", json={}).status_code == 200
    assert c.post("/api/edit", json={**r, "all_files": True}).json()["changed"] == 5
    now = look()
    assert all(p[0]["shoulder"] == "shoulder" and abs(p[0]["rt"] - 5.15) < .04 and "whole" not in p[0] for p, _, _ in now)
    assert now[0][0][0]["area"] == one["area"]          # 1ファイルずつ選んだときと同じ面積
    assert c.post("/api/undo", json={}).status_code == 200
    assert look() == auto

def test_demo_examples_can_be_operated():
    """練習用データの例が、説明書の手順どおりに動く"""
    c.post("/api/demo"); wait()
    ids = {m["name"][:3]: m["id"] for m in c.get("/api/state").json()["molecules"] if m["name"].startswith("Ex")}
    get = lambda n: c.get(f"/api/molecule/{ids[n]}").json()["files"]
    redo = lambda n, a, b: c.post("/api/edit", json={"mol": ids[n], "file": get(n)[0]["file"], "action": "redetect", "start": a, "end": b, "all_files": True})
    # 例1：主ピークが取れていて、肩だけを選ぶと全ファイルが肩に変わり、元に戻せる
    before = get("Ex1")
    assert all(f["peaks"][0]["shoulder"] == "main" for f in before)
    assert redo("Ex1", 14.09, 14.35).json()["changed"] == 20
    assert all(f["peaks"][0]["shoulder"] == "shoulder" for f in get("Ex1"))
    c.post("/api/undo", json={}); assert get("Ex1") == before
    # 例2：肩を取り、肩のない4ファイルは「ピークなし」になる
    assert [len(f["peaks"]) for f in get("Ex2")] == [1, 1, 1, 1, 0] * 4
    # 例3：近すぎる肩は1本のままで、印も付かない
    assert all(not f["peaks"][0].get("shoulder") for f in get("Ex3"))
    # 例5：高い方ではなく、確認チャネルとRTが合うピークを取り、印は付かない
    assert all(abs(f["peaks"][0]["rt"] - 18.35) < .08 and len(f["peaks"]) == 1 and not f["flags"] for f in get("Ex5"))
    # 例4：前の1本が選ばれている。1回の操作で、全ファイルを後ろの1本に切り替えられる
    assert all(len(f["peaks"]) == 1 and abs(f["peaks"][0]["rt"] - 17.02) < .08 for f in get("Ex4"))
    assert redo("Ex4", 17.2, 17.55).json()["changed"] == 20
    assert all(abs(f["peaks"][0]["rt"] - 17.35) < .08 and len(f["peaks"]) == 1 for f in get("Ex4"))

def test_sample_order(tmp_path):
    """サンプルの順番は、一覧、波形、RT確認、CSVのすべてに効く"""
    make_demo(tmp_path, 4, 3)
    assert upload(tmp_path).status_code == 200
    wait()
    ids = [f["id"] for f in c.get("/api/state").json()["files"]]
    new = [ids[2], ids[0], ids[3], ids[1]]
    assert c.post("/api/order", json={"files": new}).status_code == 200
    assert [f["id"] for f in c.get("/api/state").json()["files"]] == new
    assert [f["file"] for f in c.get("/api/molecule/1").json()["files"]] == new
    assert [f["file"] for f in c.get("/api/rtcheck/1").json()["files"]] == new
    for kind in ("areas", "peaks"):
        rows = c.get(f"/api/export/{kind}.csv").text.strip().splitlines()[1:]
        assert list(dict.fromkeys(r.split(",")[0] for r in rows)) == ["Sample_003", "Sample_001", "Sample_004", "Sample_002"]
    # 足りない、重なっている順番は受け付けない
    assert c.post("/api/order", json={"files": new[:3]}).status_code == 400
    assert c.post("/api/order", json={"files": new[:3] + new[:1]}).status_code == 400
    # 読み込み直すと、元の順番に戻る
    assert upload(tmp_path).status_code == 200
    wait()
    assert [f["name"] for f in c.get("/api/state").json()["files"]] == [f"Sample_{i:03d}" for i in range(1, 5)]

def test_main_peak_matches_sub_channel(tmp_path):
    """メインだけに出る妨害ピークではなく、確認チャネルとRTが合うピークを取る。面積はメインだけから出す"""
    t = np.arange(4, 6, 1 / 60)
    g = lambda h, c: h * np.exp(-0.5 * ((t - c) / .05) ** 2)
    for i in range(6):
        n = lambda k: 200 + np.random.default_rng([i, k]).normal(0, 60, len(t))
        chroms = [(200, 100, t, g(3e4, 5) + g(1e4, 5.35) + n(0)), (200, 120, t, g(4e3, 5.35) + n(1))]
        write_mzml(tmp_path / f"s{i}.mzML", chroms)
    (tmp_path / "m.csv").write_text("name,q1,q3,rt,channel\nA,200,100,5.05,main\nA,200,120,5.05,sub\n")
    assert upload(tmp_path, "m.csv").status_code == 200
    wait()
    m = c.get("/api/molecule/1").json()
    assert len(m["slots"]) == 1 and abs(m["slots"][0]["rt"] - 5.35) < .02
    for f in m["files"]:
        assert len(f["peaks"]) == 1 and abs(f["peaks"][0]["area"] / (1e4 * .05 * np.sqrt(2 * np.pi) * 60) - 1) < .05 and not f["flags"]
    r = c.get("/api/rtcheck/1").json()
    assert all(abs(f["peaks"][0]["rt"] - f["subs"][0]) < .03 for f in r["files"])
    # 人が妨害ピークの方を選ぶと、結果は人の指定どおりにし、RTが合わない印を付ける
    e = {"mol": 1, "file": m["files"][0]["file"], "action": "redetect", "start": 4.8, "end": 5.17, "all_files": True}
    assert c.post("/api/edit", json=e).status_code == 200
    assert all(abs(f["peaks"][0]["rt"] - 5) < .02 and "確認とRT不一致" in f["flags"] for f in c.get("/api/molecule/1").json()["files"])

def test_weak_sub_channel_changes_nothing(tmp_path):
    """確認チャネルが弱くてピークが見えないときは、メインだけで決め、印も付けない"""
    t = np.arange(4, 6, 1 / 60)
    g = lambda h, c: h * np.exp(-0.5 * ((t - c) / .05) ** 2)
    for i in range(4):
        n = lambda k: 200 + np.random.default_rng([i, k]).normal(0, 60, len(t))
        write_mzml(tmp_path / f"s{i}.mzML", [(200, 100, t, g(1e4, 5) + n(0)), (200, 120, t, g(60, 5) + n(1))])
    (tmp_path / "m.csv").write_text("name,q1,q3,rt,channel\nA,200,100,5,main\nA,200,120,5,sub\n")
    assert upload(tmp_path, "m.csv").status_code == 200
    wait()
    assert all(len(f["peaks"]) == 1 and not f["flags"] for f in c.get("/api/molecule/1").json()["files"])

def test_rt_map(tmp_path):
    """RT一覧：全分子×全サンプルの、共通RTからのずれ。横はサンプル順"""
    t = np.arange(4, 6, 1 / 60)
    g = lambda c: 1e4 * np.exp(-0.5 * ((t - c) / .05) ** 2)
    shift = [0, .06, 0, -.04, 0]
    for i, s in enumerate(shift):
        n = lambda k: 200 + np.random.default_rng([i, k]).normal(0, 60, len(t))
        # 分子Bは、最後のファイルにピークがない
        write_mzml(tmp_path / f"s{i}.mzML", [(200, 100, t, g(5 + s) + n(0)), (300, 100, t, (g(5 + s) if i < 4 else 0) + n(1))])
    (tmp_path / "m.csv").write_text("name,q1,q3,rt\nA,200,100,5\nB,300,100,5\n")
    assert upload(tmp_path, "m.csv").status_code == 200
    wait()
    r = c.get("/api/rtmap").json()
    assert [m["name"] for m in r["molecules"]] == ["A", "B"] and np.allclose(r["molecules"][0]["shift"], shift, atol=.01)
    assert r["molecules"][1]["shift"][4] is None and np.allclose(r["molecules"][1]["shift"][:4], shift[:4], atol=.01)
    ids = [f["id"] for f in r["files"]]
    assert c.post("/api/order", json={"files": ids[::-1]}).status_code == 200
    r2 = c.get("/api/rtmap").json()
    assert [f["id"] for f in r2["files"]] == ids[::-1] and r2["molecules"][0]["shift"] == r["molecules"][0]["shift"][::-1]

def test_molecule_list(tmp_path):
    """分子リスト：登録RTとメインを、読み込んだデータの中だけで変えられる。変えた分子だけ検出し直す"""
    t = np.arange(4, 6.5, 1 / 60)
    g = lambda h, c: h * np.exp(-0.5 * ((t - c) / .05) ** 2)
    for i in range(4):
        n = lambda k: 200 + np.random.default_rng([i, k]).normal(0, 30, len(t))
        # A：登録RTは4.9だが、本当のピークは5.7。範囲（±0.5分）の外にある。B：メインより確認チャネルが強い
        write_mzml(tmp_path / f"s{i}.mzML", [(200, 100, t, g(1e4, 5.7) + n(0)), (300, 100, t, g(2e3, 5) + n(1)), (300, 120, t, g(1e4, 5) + n(2))])
    (tmp_path / "m.csv").write_text("name,q1,q3,rt,channel\nA,200,100,4.9,main\nB,300,100,5,main\nB,300,120,5,sub\n")
    assert upload(tmp_path, "m.csv").status_code == 200
    wait()
    mol = lambda i: c.get(f"/api/molecule/{i}").json()
    row = lambda i: c.get("/api/molecules").json()["molecules"][i - 1]
    true = lambda h: h * .05 * np.sqrt(2 * np.pi) * 60
    send = lambda *ch: c.post("/api/molecules", json={"changes": list(ch)})
    assert all(not f["peaks"] for f in mol(1)["files"])
    old_b = mol(2)
    # 登録RTを直すと、見つかる。他の分子は変わらない
    assert send({"id": 1, "rt": 5.7}).status_code == 200
    wait()
    assert all(abs(f["peaks"][0]["area"] / true(1e4) - 1) < .03 for f in mol(1)["files"]) and mol(2) == old_b
    assert row(1)["rt"] == 5.7 and row(1)["original"]["rt"] == 4.9 and row(1)["changed"] and not row(2)["changed"]
    # RT一覧のずれの割合は、登録RTが基準
    m = c.get("/api/rtmap").json()["molecules"][0]
    assert m["registered"] == 5.7 and np.abs(np.array(m["shift"]) + m["rt"] - 5.7).max() < .02
    # メインを切り替えると、面積は新しいメインから出る。前のメインは確認チャネルになる
    ids = [f["file"] for f in old_b["files"]]
    assert c.post("/api/edit", json={"mol": 2, "file": ids[0], "action": "exact", "start": 4.8, "end": 5.2}).status_code == 200
    assert send({"id": 2, "main": [300, 120]}).status_code == 200
    wait()
    b = mol(2)
    assert (b["q3"], b["subs"]) == (120, [[300, 100]])
    assert all(f["status"] == "auto" and abs(f["peaks"][0]["area"] / true(1e4) - 1) < .03 for f in b["files"])
    assert [f["subs"][0]["y"] for f in b["files"]] == [f["y"] for f in old_b["files"]]
    # 前のメインでの修正は履歴に残るが、「元に戻す」で面積が混ざることはない
    assert "幅のまま積分" in c.get("/api/export/history.csv").text
    assert c.post("/api/undo", json={}).status_code == 400
    # 分子リストの出力に、今の値と元の値が両方残る
    text = c.get("/api/export/molecules.csv").text.lstrip("\ufeff").splitlines()
    assert text[1].split(",")[:4] == ["A", "200.0", "100.0", "5.7"] and "4.9" in text[1]
    # 元に戻せる
    assert send({"id": 1, "rt": 4.9}, {"id": 2, "main": [300, 100]}).status_code == 200
    wait()
    assert mol(2) == old_b and not row(1)["changed"] and not row(2)["changed"]
    # おかしな値は受け付けず、何も変えない
    for bad in ({"id": 1, "rt": 50}, {"id": 1, "main": [300, 120]}, {"id": 99, "rt": 5}):
        assert send(bad).status_code == 400
    assert row(1)["rt"] == 4.9
    # 読み込み直すと、CSVの値に戻る
    assert send({"id": 1, "rt": 5.7}).status_code == 200
    wait()
    assert upload(tmp_path, "m.csv").status_code == 200
    wait()
    assert row(1)["rt"] == 4.9 and not row(1)["changed"]

def test_molecule_list_isomers(tmp_path):
    """同じQ1/Q3の異性体は、登録RTを変えると、探す範囲の境目も決め直す"""
    t = np.arange(4, 6, 1 / 60)
    g = lambda c: 1e4 * np.exp(-0.5 * ((t - c) / .04) ** 2)
    for i in range(3):
        write_mzml(tmp_path / f"s{i}.mzML", [(200, 100, t, g(4.8) + g(5.2) + 200 + np.random.default_rng(i).normal(0, 30, len(t)))])
    (tmp_path / "m.csv").write_text("name,q1,q3,rt\nA,200,100,4.8\nB,200,100,4.95\n")
    assert upload(tmp_path, "m.csv").status_code == 200
    wait()
    assert c.post("/api/molecules", json={"changes": [{"id": 2, "rt": 5.2}]}).status_code == 200
    wait()
    a, b = (c.get(f"/api/molecule/{i}").json() for i in (1, 2))
    assert abs(a["range"][1] - 5) < 1e-6 and abs(b["range"][0] - 5) < 1e-6
    assert abs(a["slots"][0]["rt"] - 4.8) < .02 and abs(b["slots"][0]["rt"] - 5.2) < .02

def test_rt_correction(tmp_path):
    """RT補正：時間によって違うずれを見積もり、ずれたサンプルのピークも正しく取る。オフに戻せば元の結果になる"""
    rng, nf, rts = np.random.default_rng(3), 8, np.linspace(2, 18, 24)
    bend = np.linspace(-1, 1, nf)
    true = np.array([[rt + .28 * b * (rt - 2) / 16 for b in bend] for rt in rts])      # 遅いRTほど大きくずれる
    for j in range(nf):
        chroms = []
        for i, rt in enumerate(rts):
            t = np.arange(rt - 1, rt + 1, 1 / 60)
            chroms.append((200 + 10 * i, 100, t, 1e4 * np.exp(-0.5 * ((t - true[i, j]) / .04) ** 2) + 300 + rng.normal(0, 60, len(t))))
        write_mzml(tmp_path / f"s{j}.mzML", chroms)
    (tmp_path / "m.csv").write_text("name,q1,q3,rt\n" + "".join(f"M{i},{200 + 10 * i},100,{rt}\n" for i, rt in enumerate(rts)))
    assert upload(tmp_path, "m.csv").status_code == 200
    wait()
    def look():
        out = []
        for i in range(len(rts)):
            m = c.get(f"/api/molecule/{i + 1}").json()
            out.append((m["slots"], [(f["peaks"], f["status"], f["flags"]) for f in m["files"]]))
        return out
    def wrong(res):
        return sum(len(f[0]) != 1 or abs(f[0][0]["rt"] - true[i, j]) > .03 for i, r in enumerate(res) for j, f in enumerate(r[1]))
    off = look()
    assert not c.get("/api/state").json()["rt_correct"]["on"] and wrong(off) > 20
    # 1件だけ人が直しておく
    ids = [f["id"] for f in c.get("/api/state").json()["files"]]
    assert c.post("/api/edit", json={"mol": 1, "file": ids[0], "action": "none"}).status_code == 200
    assert c.post("/api/rtcorrect", json={"on": True}).status_code == 200
    wait()
    on = look()
    assert on[0][1][0][:2] == ([], "none")                 # 人の修正は残る
    on[0][1][0] = off[0][1][0]
    assert wrong(on) == 0
    area = [f[0][0]["area"] / (1e4 * .04 * np.sqrt(2 * np.pi) * 60) - 1 for r in on for f in r[1]]
    assert np.abs(area).max() < .05                          # 面積は元の波形から出る
    assert not any("RTのずれ" in f[2] for r in on for f in r[1])
    s = c.get("/api/state").json()["rt_correct"]
    assert s["on"] and s["corrected"] == nf
    m = c.get("/api/rtmap").json()["molecules"][-1]
    assert np.allclose(np.array(m["shift"]) - np.median(m["shift"]), .28 * bend, atol=.02) and np.abs(m["rest"]).max() < .02
    # 全ファイルの再検出：クリックしたサンプルの幅を、他のサンプルではずれの分だけ動かして使う
    last = len(rts)
    e = {"mol": last, "file": ids[0], "action": "redetect", "start": true[-1, 0] - .15, "end": true[-1, 0] + .15, "all_files": True}
    before = look()
    for action in ("redetect", "exact"):
        assert c.post("/api/edit", json={**e, "action": action}).json()["changed"] == nf
        assert all(abs(f[0][0]["rt"] - true[-1, j]) < .03 for j, f in enumerate(look()[-1][1]))
        assert c.post("/api/undo", json={}).status_code == 200
        assert look() == before
    assert c.post("/api/undo", json={}).status_code == 200
    # オフに戻すと、元の結果に戻る
    assert c.post("/api/rtcorrect", json={"on": False}).status_code == 200
    wait()
    assert look() == off
    # 1分子だけ補正する。その分子は全体をオンにしたときと同じ結果になり、他の分子は変わらない
    n = len(rts)
    def one(i, flag):
        assert c.post("/api/rtcorrect", json={"on": flag, "mol": i}).status_code == 200
        wait()
        return look()
    now = one(n, True)
    assert now[-1] == on[-1] and now[:-1] == off[:-1]
    s = c.get("/api/state").json()
    assert not s["rt_correct"]["on"] and s["rt_correct"]["only"] == 1 and [m["id"] for m in s["molecules"] if m["rt_on"]] == [n]
    assert c.get(f"/api/rtcheck/{n}").json()["rt_on"] and not c.get("/api/rtcheck/2").json()["rt_on"]
    r = c.get("/api/rtmap").json()
    assert r["shifted"] and r["molecules"][0]["rest"] == r["molecules"][0]["shift"] and np.abs(r["molecules"][-1]["rest"]).max() < .02
    # パラメーターで全部計算し直しても、作業ファイルに保存して開いても、その分子だけのまま
    v = c.get("/api/params").json()["values"]
    assert c.post("/api/params", json={"values": v}).status_code == 200; wait()
    assert look() == now
    saved = c.get("/api/project/save").content
    assert one(n, False) == off and c.get("/api/state").json()["rt_correct"]["only"] == 0
    assert open_project(saved).status_code == 200 and look() == now
    # 全体をオンにした後、1分子だけ外す
    assert c.post("/api/rtcorrect", json={"on": True}).status_code == 200; wait()
    every = look(); part = one(n, False)
    assert part[-1] == off[-1] and part[:-1] == every[:-1] and every[-1] == on[-1]
    assert c.post("/api/rtcorrect", json={"on": False}).status_code == 200; wait()
    assert look() == off

def test_bulk_edit_survives_correction(tmp_path):
    """全ファイルで別のピークに切り替えた分子は、RT補正を切り替えても、共通RTも印もそのまま"""
    c.post("/api/demo"); wait()
    i = next(m["id"] for m in c.get("/api/state").json()["molecules"] if m["name"].startswith("Ex4"))
    look = lambda: (lambda m: (round(m["slots"][0]["rt"], 1), [(f["peaks"], f["status"], f["flags"]) for f in m["files"]]))(c.get(f"/api/molecule/{i}").json())
    first = c.get(f"/api/molecule/{i}").json()["files"][0]["file"]
    assert c.post("/api/edit", json={"mol": i, "file": first, "action": "redetect", "start": 17.2, "end": 17.55, "all_files": True}).json()["changed"] == 20
    before = look()
    for on in (True, False):
        assert c.post("/api/rtcorrect", json={"on": on}).status_code == 200
        wait()
        assert look() == before

def test_rt_correction_needs_enough_molecules(tmp_path):
    """目印が足りないときは補正せず、オンにしても結果を変えない"""
    make_demo(tmp_path, 4, 5)
    lines = [l for l in (tmp_path / "molecules.csv").read_text().splitlines() if not l.startswith("Ex")]
    (tmp_path / "few.csv").write_text("\n".join(lines))
    assert upload(tmp_path, "few.csv").status_code == 200
    wait()
    look = lambda: [c.get(f"/api/molecule/{i}").json() for i in range(1, 6)]
    before = look()
    assert c.post("/api/rtcorrect", json={"on": True}).status_code == 200
    wait()
    assert c.get("/api/state").json()["rt_correct"]["corrected"] == 0 and look() == before

def everything():
    """画面と出力に出るものを全部集める（保存したファイルを開いて、同じ状態に戻るかを比べるため）"""
    s = c.get("/api/state").json()
    s.pop("job"), s.pop("project")
    mols = [c.get(f"/api/molecule/{m['id']}").json() for m in s["molecules"]]
    out = [c.get(f"/api/export/{k}.csv").text for k in ("areas", "ratios", "peaks", "history", "params", "molecules")]
    return s, mols, out, c.get("/api/rtmap").json()

def open_project(data, name="work.mrm"):
    return c.post("/api/project/open", files={"file": (name, data)})

def test_save_and_open_project(tmp_path):
    """作業の途中をファイルに保存し、別のデータを読み込んだ後でも、開けば続きから始められる"""
    c.post("/api/demo"); wait()
    ids = [f["id"] for f in c.get("/api/state").json()["files"]]
    # いろいろな変更をしておく：修正、承認、サンプル順、パラメーター、分子リスト、RT補正
    assert c.post("/api/rtcorrect", json={"on": True}).status_code == 200; wait()
    assert c.post("/api/molecules", json={"changes": [{"id": 2, "rt": 2.05}, {"id": 3, "main": [187.42, 105.1]}]}).status_code == 200; wait()
    assert c.post("/api/order", json={"files": ids[::-1]}).status_code == 200
    p = c.get("/api/params").json()["values"]
    assert c.post("/api/params", json={"values": {**p, "min_sn": 6}, "mol": 5}).status_code == 200
    for action in ("none", "approve"):
        assert c.post("/api/edit", json={"mol": 7 if action == "approve" else 4, "file": ids[0], "action": action, "user": "y"}).status_code == 200
    before = everything()
    r = c.get("/api/project/save", params={"name": "実験 1/2"})
    assert r.status_code == 200 and r.content[:15] == b"SQLite format 3" and ".mrm" in r.headers["content-disposition"]
    assert everything() == before                        # 保存しても、今の作業は変わらない
    # 別のデータを読み込んでから、保存したファイルを開く
    make_demo(tmp_path, 3, 3)
    assert upload(tmp_path).status_code == 200; wait()
    assert everything() != before
    olds = len(list((db.DATA / "old").glob("*.db")))
    assert open_project(r.content, "実験1.mrm").status_code == 200
    assert everything() == before and c.get("/api/state").json()["project"]["name"] == "実験1"
    assert len(list((db.DATA / "old").glob("*.db"))) == olds + 1      # 開く前の作業も残る
    # 続きの作業ができる：前の修正を元に戻す、もう一度保存する
    assert c.post("/api/undo", json={}).status_code == 200
    assert c.get("/api/project/save").status_code == 200

def test_open_rejects_wrong_files(tmp_path):
    """違うファイルや壊れたファイルは開かず、今の作業も変えない"""
    import sqlite3
    make_demo(tmp_path, 2, 2)
    assert upload(tmp_path).status_code == 200; wait()
    before = everything()
    good = c.get("/api/project/save").content
    def changed(sql):
        f = tmp_path / "x.db"
        f.write_bytes(good)
        con = sqlite3.connect(f); con.executescript(sql); con.commit(); con.close()
        return f.read_bytes()
    bad = [b"", b"name,q1,q3,rt\n", good[: len(good) // 2], changed("DROP TABLE results"), changed("UPDATE molecules SET q1='<b>x</b>'"),
           changed("""UPDATE molecules SET subs='[["<b>",1]]'"""), changed("CREATE TRIGGER t AFTER INSERT ON edits BEGIN DELETE FROM results; END")]
    for b in bad:
        r = open_project(b)
        assert r.status_code == 400 and r.json()["detail"]
    assert everything() == before
    assert open_project(good).status_code == 200 and everything() == before

def test_save_folder(tmp_path):
    """保存先フォルダを選ぶと、作業ファイルとCSVがそこに保存され、設定は読み込み直しても残る"""
    make_demo(tmp_path, 2, 2)
    out = tmp_path / "結果 1"
    (out / "sub").mkdir(parents=True); (out / ".hidden").mkdir(); (out / "a.txt").write_text("x")
    assert upload(tmp_path).status_code == 200; wait()
    assert c.get("/api/state").json()["save_folder"] == ""
    assert c.post("/api/project/save", json={"name": "a"}).status_code == 400          # 保存先がまだない
    # フォルダの一覧：フォルダだけを出す
    r = c.get("/api/folders", params={"path": str(out)}).json()
    assert r["path"] == str(out) and r["parent"] == str(tmp_path) and [d["name"] for d in r["folders"]] == ["sub"]
    assert c.get("/api/folders").json()["path"] and c.get("/api/folders", params={"path": str(out / "none")}).status_code == 400
    for bad in (str(out / "none"), str(out / "a.txt"), "relative"):
        assert c.post("/api/savefolder", json={"path": bad}).status_code == 400
    assert c.post("/api/savefolder", json={"path": str(out)}).status_code == 200
    # 作業ファイル：保存でき、開ける。同じ名前は、確認なしに上書きしない
    before = everything()
    r = c.post("/api/project/save", json={"name": "../x:1"})
    assert r.status_code == 200 and pathlib.Path(r.json()["path"]).parent == out
    f = pathlib.Path(r.json()["path"]); first = f.read_bytes()
    assert c.post("/api/project/save", json={"name": "../x:1"}).status_code == 409 and f.read_bytes() == first
    assert c.post("/api/project/save", json={"name": "../x:1", "overwrite": True}).status_code == 200
    assert open_project(f.read_bytes()).status_code == 200
    now = everything(); assert now[0].pop("save_folder") == before[0].pop("save_folder") == str(out) and now == before
    # CSV：中身は今までの出力と同じ。同じ名前があっても消さない
    paths = [pathlib.Path(c.post("/api/export/areas/save").json()["path"]) for _ in range(2)]
    assert paths[0] != paths[1] and all(p.parent == out and p.read_bytes() == c.get("/api/export/areas.csv").content for p in paths)
    assert c.post("/api/export/unknown/save").status_code == 404
    assert not [p for p in out.iterdir() if p.suffix == ".tmp"]                        # 途中のファイルを残さない
    # 新しく読み込んでも覚えている。フォルダが消えたら、理由を出す
    assert upload(tmp_path).status_code == 200; wait()
    assert c.get("/api/state").json()["save_folder"] == str(out)
    out.rename(tmp_path / "moved")
    assert c.post("/api/project/save", json={"name": "b"}).status_code == 400
    assert c.post("/api/savefolder", json={"path": ""}).status_code == 200 and c.get("/api/state").json()["save_folder"] == ""

def test_columns_are_remembered(tmp_path):
    """波形を並べる列の数は、このPCの設定として覚える。保存先フォルダの設定とは互いに消し合わない"""
    make_demo(tmp_path, 2, 2)
    assert upload(tmp_path).status_code == 200; wait()
    assert c.get("/api/state").json()["cols"] == 8 and c.get("/api/state").json()["rt_percent"] == 2
    # RT一覧で赤くするずれの割合も、同じように覚える
    assert c.post("/api/rtpercent", json={"percent": 1.5}).status_code == 200 and c.get("/api/state").json()["rt_percent"] == 1.5
    for bad in (0, -1, 101):
        assert c.post("/api/rtpercent", json={"percent": bad}).status_code == 400
    assert c.post("/api/rtpercent", json={"percent": 2}).status_code == 200
    assert c.post("/api/savefolder", json={"path": str(tmp_path)}).status_code == 200
    assert c.post("/api/cols", json={"cols": 20}).status_code == 200
    for bad in (0, 21):
        assert c.post("/api/cols", json={"cols": bad}).status_code == 400
    assert upload(tmp_path).status_code == 200; wait()
    s = c.get("/api/state").json()
    assert s["cols"] == 20 and s["save_folder"] == str(tmp_path)
    assert c.post("/api/savefolder", json={"path": ""}).status_code == 200 and c.get("/api/state").json()["cols"] == 20
    assert c.post("/api/cols", json={"cols": 8}).status_code == 200

def test_default_params(tmp_path):
    """パラメーターのデフォルトをこのPCに保存できる。使うのは新しく読み込むデータだけで、前のデータの設定は変えない"""
    make_demo(tmp_path, 2, 2)
    assert upload(tmp_path).status_code == 200; wait()
    first = c.get("/api/params").json()
    assert not first["saved"] and first["values"] == first["defaults"]
    mine = {**first["values"], "min_sn": 8, "smooth_points": 7}
    assert c.post("/api/params/default", json={"values": mine}).status_code == 200
    now = c.get("/api/params").json()
    assert now["saved"] and now["defaults"] == mine and now["values"] == first["values"]      # 今のデータはそのまま
    for bad in ({**mine, "min_sn": 0}, {"unknown": 1}):
        assert c.post("/api/params/default", json={"values": bad}).status_code == 400
    # 列の数などの設定とは、互いに消し合わない
    assert c.post("/api/cols", json={"cols": 8}).status_code == 200 and c.get("/api/params").json()["defaults"] == mine
    assert upload(tmp_path).status_code == 200; wait()
    assert c.get("/api/params").json()["values"] == mine
    # リセットすると最初の値に戻る。保存した値で読み込んだデータは、その値のまま
    assert c.post("/api/params/default", json={"values": {}}).status_code == 200
    now = c.get("/api/params").json()
    assert not now["saved"] and now["defaults"] == first["defaults"] and now["values"] == mine
    assert upload(tmp_path).status_code == 200; wait()
    assert c.get("/api/params").json()["values"] == first["values"]
    # 設定ファイルが壊れていても、最初の値で動く
    for broken in ([1], {"min_sn": "x"}, {"min_sn": -1}):
        main.write_config(params=broken)
        assert not c.get("/api/params").json()["saved"]
    main.write_config(params={})

def test_reject_molecules(tmp_path):
    """不採用にした分子は、面積表などから外れる。データは残り、採用に戻せば元どおりになる"""
    make_demo(tmp_path, 3, 4)
    assert upload(tmp_path).status_code == 200; wait()
    names = [m["name"] for m in c.get("/api/state").json()["molecules"]]
    csvs = lambda: {k: c.get(f"/api/export/{k}.csv").text.lstrip("\ufeff") for k in ("areas", "ratios", "peaks", "molecules")}
    head = lambda text: text.splitlines()[0].split(",")
    before, old, mol2 = everything(), csvs(), c.get("/api/molecule/2").json()
    assert c.post("/api/reject", json={"mols": [2, 3], "on": True}).status_code == 200
    now = csvs()
    for k in ("areas", "ratios"):
        assert [n for n in head(old[k]) if n not in head(now[k])] == names[1:3]
    # 詳しい出力には残し、不採用と分かるようにする
    def column(text):
        i, rows = head(text).index("rejected"), text.splitlines()[1:]
        n = head(text).index("molecule" if "molecule" in head(text) else "name")
        return {r.split(",")[n] for r in rows if r.split(",")[i] == "yes"}
    assert column(now["peaks"]) == column(now["molecules"]) == set(names[1:3])
    assert [m["name"] for m in c.get("/api/state").json()["molecules"] if m["rejected"]] == names[1:3]
    assert not {m["name"] for m in c.get("/api/rtmap").json()["molecules"]} & set(names[1:3])
    assert not {m["name"] for m in c.get("/api/overview/1").json()} & set(names[1:3])
    assert c.get("/api/molecule/2").json() == mol2                    # 波形と結果はそのまま
    # 内部標準を不採用にしても、面積比の計算には使える
    assert c.post("/api/reject", json={"mols": [1], "on": True}).status_code == 200
    assert "IS_1" not in head(csvs()["ratios"]) and csvs()["ratios"].splitlines()[1].split(",")[1]
    # 作業ファイルに保存して開いても残る。計算し直しても残る
    saved = c.get("/api/project/save").content
    assert c.post("/api/params", json={"values": c.get("/api/params").json()["values"]}).status_code == 200; wait()
    assert open_project(saved).status_code == 200
    assert [m["name"] for m in c.get("/api/state").json()["molecules"] if m["rejected"]] == names[:3]
    assert c.post("/api/reject", json={"mols": [1, 2, 3], "on": False}).status_code == 200
    assert everything() == before
    assert c.post("/api/reject", json={"mols": [99], "on": True}).status_code == 400

def test_reset_molecule():
    """修正のリセット：その分子の修正だけを全部自動検出に戻す。1回の「元に戻す」で復元できる"""
    c.post("/api/demo"); wait()
    ids = {m["name"][:3]: m["id"] for m in c.get("/api/state").json()["molecules"] if m["name"].startswith("Ex")}
    files = [f["id"] for f in c.get("/api/state").json()["files"]]
    look = lambda i: c.get(f"/api/molecule/{i}").json()
    ed = lambda i, f, a, **k: c.post("/api/edit", json={"mol": i, "file": f, "action": a, **k}).status_code
    auto, a, b = look(ids["Ex4"]), ids["Ex4"], ids["Ex1"]
    assert c.post("/api/reset", json={"mol": a}).status_code == 400                      # 修正がなければ、何もしない
    assert ed(b, files[0], "none") == 200
    # 全ファイルで別のピークに切り替え、さらに1件をピークなしにし、1件は自動のまま承認する
    assert ed(a, files[0], "redetect", start=17.2, end=17.55, all_files=True) == 200
    assert ed(a, files[1], "none") == 200 and ed(a, files[2], "auto") == 200 and ed(a, files[2], "approve") == 200
    before, other = look(a), look(b)
    assert abs(before["slots"][0]["rt"] - 17.35) < .05
    assert c.post("/api/reset", json={"mol": a, "user": "y"}).json()["changed"] == 19
    now = look(a)
    assert now["slots"] == auto["slots"] and [f["peaks"] for f in now["files"]] == [f["peaks"] for f in auto["files"]]
    assert all(f["status"] == "auto" for f in now["files"]) and [f["approved"] for f in now["files"]] == [0, 0, 1] + [0] * 17
    assert look(b) == other                                                               # 他の分子の修正は残る
    assert "修正をリセット" in c.get("/api/export/history.csv").text
    assert c.post("/api/undo", json={}).json()["count"] == 19 and look(a) == before

def test_sample_types(tmp_path):
    """サンプルの種類：付けた種類は、計算し直しても、作業ファイルに保存しても残る。結果は変わらない"""
    make_demo(tmp_path, 5, 2)
    assert upload(tmp_path).status_code == 200; wait()
    files = lambda: c.get("/api/state").json()["files"]
    ids = [f["id"] for f in files()]
    assert [f["type"] for f in files()] == ["Sample"] * 5                 # 何もしなければ Sample
    areas = c.get("/api/export/areas.csv").text
    kinds = ["Others", "QC", "Sample", "Blank", "Standard"]
    assert c.post("/api/order", json={"files": ids, "types": dict(zip(map(str, ids), kinds))}).status_code == 200
    assert [f["type"] for f in files()] == kinds and c.get("/api/export/areas.csv").text == areas
    # 並べ替えだけをしても、種類は消えない
    assert c.post("/api/order", json={"files": ids[::-1]}).status_code == 200
    assert [f["type"] for f in files()] == kinds[::-1]
    rows = [r.split(",") for r in c.get("/api/export/peaks.csv").text.lstrip("\ufeff").strip().splitlines()]
    i = rows[0].index("sample_type")
    assert {r[0]: r[i] for r in rows[1:]} == {f["name"]: f["type"] for f in files()}
    for bad in ({str(ids[0]): "Unknown"}, {"999": "QC"}):
        assert c.post("/api/order", json={"files": ids, "types": bad}).status_code == 400
    assert [f["type"] for f in files()] == kinds[::-1]
    saved = c.get("/api/project/save").content
    assert upload(tmp_path).status_code == 200; wait()
    assert [f["type"] for f in files()] == ["Sample"] * 5                 # 新しく読み込むと元に戻る
    assert open_project(saved).status_code == 200 and [f["type"] for f in files()] == kinds[::-1]

def test_fix_shift_of_one_chromatogram(tmp_path):
    """1つの波形だけ、RTのずれを直す。頂点の近くをクリックすれば、そのピークを取り直す。波形とRTは変えない"""
    t = np.arange(4, 6.5, 1 / 60)
    g = lambda h, c: h * np.exp(-0.5 * ((t - c) / .04) ** 2)
    shift = [0, 0, .3, 0, 0, 0]                     # 3番目だけ0.3分遅れ、元の位置には妨害の小さいピークがある
    for i, s in enumerate(shift):
        y = g(1e4, 5 + s) + (g(2e3, 5) if s else 0) + 200 + np.random.default_rng(i).normal(0, 30, len(t))
        write_mzml(tmp_path / f"s{i}.mzML", [(200, 100, t, y)])
    (tmp_path / "m.csv").write_text("name,q1,q3,rt\nA,200,100,5\n")
    assert upload(tmp_path, "m.csv").status_code == 200; wait()
    look = lambda: c.get("/api/molecule/1").json()
    before = look(); fid = before["files"][2]["file"]
    assert abs(before["files"][2]["peaks"][0]["rt"] - 5) < .02           # 自動では、違うピークを取っている
    send = lambda rt: c.post("/api/edit", json={"mol": 1, "file": fid, "action": "shift", "start": rt})
    assert send(5.9).status_code == 422 and look() == before              # 近くにピークがなければ、何も変えない
    assert send(5.27).status_code == 200
    now = look(); f = now["files"][2]; q = f["peaks"][0]
    assert abs(q["rt"] - 5.3) < .01 and abs(q["area"] / (1e4 * .04 * np.sqrt(2 * np.pi) * 60) - 1) < .03
    assert abs(f["shift"] - .3) < .01 and f["manual_shift"] and f["status"] == "manual" and "RTのずれ" not in f["flags"]
    assert f["y"] == before["files"][2]["y"] and f["t"] == before["files"][2]["t"]
    others = lambda m: [x for i, x in enumerate(m["files"]) if i != 2]
    assert others(now) == others(before) and now["slots"] == before["slots"]
    m = c.get("/api/rtmap").json()
    assert m["shifted"] and abs(m["molecules"][0]["shift"][2] - .3) < .02 and abs(m["molecules"][0]["rest"][2]) < .001
    # 計算し直しても残る。作業ファイルにも残る
    p = c.get("/api/params").json()["values"]
    saved = c.get("/api/project/save").content
    assert c.post("/api/params", json={"values": {**p, "min_sn": 6}}).status_code == 200; wait()
    assert look()["files"][2]["peaks"] == [q] and look()["files"][2]["shift"] == f["shift"]
    assert open_project(saved).status_code == 200 and look() == now
    # 元に戻す、自動検出に戻す、分子のリセット：どれでも、ずれの修正ごと元に戻る
    assert c.post("/api/undo", json={}).status_code == 200 and look() == before
    for how in ("auto", "reset", "params"):
        assert send(5.3).status_code == 200
        if how == "auto":
            assert c.post("/api/edit", json={"mol": 1, "file": fid, "action": "auto"}).status_code == 200
        elif how == "reset":
            assert c.post("/api/reset", json={"mol": 1}).status_code == 200
        else:
            assert c.post("/api/params", json={"values": p, "keep_manual": False}).status_code == 200; wait()
        assert look() == before, how
        if how != "params":
            assert c.post("/api/undo", json={}).status_code == 200
            assert look()["files"][2]["shift"] == f["shift"] and look()["files"][2]["peaks"] == [q], how
            assert c.post("/api/undo", json={}).status_code == 200 and look() == before

def test_view_settings(tmp_path):
    """クロマト表示設定：分子ごとに縦軸・横軸を決められる。ピークや面積は変わらない"""
    make_demo(tmp_path, 2, 3)
    assert upload(tmp_path).status_code == 200; wait()
    m = lambda i: c.get(f"/api/molecule/{i}").json()
    put = lambda mol, view: c.post("/api/view", json={"mol": mol, "view": view}).status_code
    areas = c.get("/api/export/areas.csv").text
    one, every = {"y": 2, "ymax": 5000, "x": 2, "a": 1.2, "b": 1.9}, {"y": 1, "x": 3, "w": 0.4}
    assert m(1)["view"] is None
    assert put(1, one) == 200
    assert m(1)["view"] == one and m(1)["view_own"] and m(2)["view"] is None
    assert c.get("/api/export/areas.csv").text == areas
    # 全分子に決めると、分子ごとの設定はなくなる。その後に、1分子だけ変えることもできる
    assert put(None, every) == 200 and m(1)["view"] == m(2)["view"] == every and not m(1)["view_own"]
    assert put(1, one) == 200 and m(1)["view"] == one and m(2)["view"] == every
    saved = c.get("/api/project/save").content
    assert put(1, None) == 200 and m(1)["view"] == every
    assert put(None, None) == 200 and m(1)["view"] is None
    for mol, bad in ((1, {"y": 2, "x": 0}), (1, {"y": 2, "ymax": 0, "x": 0}), (1, {"y": 0, "x": 2, "a": 3, "b": 2}), (1, {"y": 0, "x": 3, "w": 0}),
                     (1, {"y": 9, "x": 0}), (None, {"y": 0, "x": 2, "a": 1, "b": 2}), (99, every)):
        assert put(mol, bad) == 400, bad
    assert m(1)["view"] is None
    assert open_project(saved).status_code == 200 and m(1)["view"] == one and m(2)["view"] == every

def test_other_sites_cannot_change_data():
    # 別の名前でこのPCを指すサイト（DNSの細工）からは、読むこともできない
    assert c.get("/api/folders", headers={"Host": "evil.example"}).status_code == 403
    assert c.get("/api/state", headers={"Host": "localhost:8000"}).status_code == 200
    assert c.post("/api/demo", headers={"Origin": "https://example.com"}).status_code == 403

def test_one_failed_molecule_does_not_stop_others(tmp_path, monkeypatch):
    """1分子の計算が失敗しても、残りの分子は最後まで処理し、失敗した分子の名前を知らせる"""
    make_demo(tmp_path, 3, 4)
    real = main.pk.process_molecule
    def broken(traces, rt0, *a, **k):
        if rt0 == bad: raise IndexError("index 560 is out of bounds")
        return real(traces, rt0, *a, **k)
    bad = float((tmp_path / "molecules.csv").read_text(encoding="utf-8-sig").splitlines()[2].split(",")[3])
    monkeypatch.setattr(main.pk, "process_molecule", broken)
    assert upload(tmp_path).status_code == 200
    while c.get("/api/progress").json()["running"]: time.sleep(.05)
    ms = c.get("/api/state").json()["molecules"]
    lost = [m["name"] for m in ms if m["rt"] == bad]
    error = c.get("/api/progress").json()["error"]
    assert len(lost) == 1 and lost[0] in error and "index 560" in error
    for m in ms:
        files = c.get(f"/api/molecule/{m['id']}").json()["files"]
        assert len(files) == 3 and any(f["peaks"] for f in files) == (m["name"] not in lost)
    # 1分子だけの操作で失敗したら、その場で知らせる
    r = c.post("/api/params", json={"values": c.get("/api/params").json()["values"], "mol": next(m["id"] for m in ms if m["name"] in lost)})
    assert r.status_code == 400 and lost[0] in r.json()["detail"]
    # RT補正の見積もりも止まらない。直った後にやり直せば、その分子も出る
    assert c.post("/api/rtcorrect", json={"on": True}).status_code == 200
    while c.get("/api/progress").json()["running"]: time.sleep(.05)
    assert lost[0] in c.get("/api/progress").json()["error"]
    monkeypatch.setattr(main.pk, "process_molecule", real)
    assert c.post("/api/rtcorrect", json={"on": False}).status_code == 200
    wait()
    assert all(any(f["peaks"] for f in c.get(f"/api/molecule/{m['id']}").json()["files"]) for m in ms)
