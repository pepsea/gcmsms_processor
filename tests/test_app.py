"""読み込み・修正・履歴・出力がつながって動くことを確かめる"""
import os, pathlib, sys, tempfile, time
os.environ["MRM_DATA"] = tempfile.mkdtemp()
sys.path.insert(0, str(pathlib.Path(__file__).parents[1]))
import numpy as np
from fastapi.testclient import TestClient
from app import db, main
from app.demo import make_demo, write_mzml
from app.mzml import read_mrm

c = TestClient(main.app)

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
    assert len(m["slots"]) == 2
    auto = m["files"][1]["peaks"]
    other = m["files"][2]["peaks"]
    r = {"mol": 4, "file": m["files"][1]["file"], "action": "redetect", "start": auto[0]["start"], "end": auto[0]["end"], "user": "a"}
    assert c.post("/api/edit", json=r).status_code == 200
    m = c.get("/api/molecule/4").json()
    assert len(m["files"][1]["peaks"]) == 1 and m["files"][2]["peaks"] == other      # 他のファイルは変わらない
    # パラメーターを変えても、人の修正は残る
    p = c.get("/api/params").json()["values"]
    assert c.post("/api/params", json={"values": {**p, "max_peaks": 1}}).status_code == 200
    wait()
    assert c.get("/api/molecule/4").json()["files"][1]["status"] == "manual"
    assert c.post("/api/undo", json={}).status_code == 200
    assert c.get("/api/molecule/4").json()["files"][1]["peaks"] == auto
    assert len(c.get("/api/export/history.csv").text.strip().splitlines()) == 3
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
    # 例4：後ろの1本だけを、1回の操作で全ファイルに残せる
    assert redo("Ex4", 17.2, 17.55).json()["changed"] == 20
    assert all(abs(f["peaks"][0]["rt"] - 17.35) < .08 and len(f["peaks"]) == 1 for f in get("Ex4"))

def test_other_sites_cannot_change_data():
    assert c.post("/api/demo", headers={"Origin": "https://example.com"}).status_code == 403
