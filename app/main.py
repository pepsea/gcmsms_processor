"""MRMピーク修正アプリの本体（FastAPI）"""
import csv, datetime, io, json, mimetypes, pathlib, shutil, tempfile, threading, time
from urllib.parse import urlsplit
import numpy as np
from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from . import db, peaks as pk
from .demo import make_demo
from .mzml import read_mrm
from .version import VERSION

# Windowsでは設定によって種類の判定が狂うことがあるため、明示する
mimetypes.add_type("text/css", ".css")
mimetypes.add_type("text/javascript", ".js")

app = FastAPI(title="MRM Peak Editor", version=VERSION)


@app.middleware("http")
async def same_site_only(request, call_next):
    """他のWebサイトから、このアプリのデータを書き換えられないようにする"""
    origin = request.headers.get("origin")
    if request.method != "GET" and origin and urlsplit(origin).netloc != request.headers.get("host"):
        return Response("forbidden", status_code=403)
    return await call_next(request)


STATIC = pathlib.Path(__file__).parent / "static"
job = {"running": False, "text": "", "done": 0, "total": 0, "error": ""}
lock = threading.Lock()          # 書き込みを1つずつ行うための鍵
MAIN_WORDS = {"main", "quantifier", "quant", "メイン", "定量"}
MZ_TOL = 0.3                     # Q1/Q3 を同じとみなす幅


# ---------- 小さな補助 ----------
def dumps(x):
    return json.dumps(x, ensure_ascii=False)


def common_params(con):
    row = con.execute("SELECT value FROM settings WHERE key='params'").fetchone()
    return {**pk.DEFAULT_PARAMS, **(json.loads(row[0]) if row else {})}


def params_of(con, mol):
    return {**common_params(con), **json.loads(mol["params"] or "{}")}


def load_traces(con, mol_id):
    return {r["file"]: (np.frombuffer(r["t"], "<f4").astype(float), np.frombuffer(r["y"], "<f4").astype(float))
            for r in con.execute("SELECT * FROM traces WHERE mol=?", (mol_id,))}


def get_mol(con, mol_id):
    mol = con.execute("SELECT * FROM molecules WHERE id=?", (mol_id,)).fetchone()
    if not mol:
        raise HTTPException(404, "分子が見つかりません")
    return mol


def search_range(mol, p):
    """探す範囲。同じQ1/Q3の異性体があるときは、隣の分子との中間で区切る"""
    return max(mol["rt"] - p["rt_window"], mol["lo"]), min(mol["rt"] + p["rt_window"], mol["hi"])


# ---------- 自動検出 ----------
def refresh_flags(con, mol_id, p, slots, trace_files):
    rows = con.execute("SELECT file, peaks FROM results WHERE mol=?", (mol_id,)).fetchall()
    allp = {r["file"]: json.loads(r["peaks"]) for r in rows}
    widths = {}
    for s in range(1, len(slots) + 1):
        w = [q["fwhm"] for ps in allp.values() for q in ps if q["slot"] == s]
        if len(w) >= 3:
            widths[s] = float(np.median(w))
    con.executemany("UPDATE results SET flags=? WHERE mol=? AND file=?",
                    [(dumps(pk.make_flags(ps, slots, widths, p, f in trace_files)), mol_id, f) for f, ps in allp.items()])


def run_molecule(con, mol, files, keep_manual):
    p = params_of(con, mol)
    traces = load_traces(con, mol["id"])
    lo, hi = search_range(mol, p)
    slots, results = pk.process_molecule([traces.get(f) for f in files], mol["rt"], p, lo, hi)
    con.execute("UPDATE molecules SET slots=? WHERE id=?", (dumps(slots), mol["id"]))
    for ps in results:
        for q in ps:
            q["version"] = VERSION
    old = {r["file"]: r for r in con.execute("SELECT * FROM results WHERE mol=?", (mol["id"],))}
    for f, ps in zip(files, results):
        o = old.get(f)
        if o and keep_manual and (o["status"] != "auto" or o["approved"]):
            con.execute("UPDATE results SET auto=? WHERE mol=? AND file=?", (dumps(ps), mol["id"], f))
            continue
        if o and (o["status"] != "auto" or o["approved"]):
            add_history(con, "", mol["id"], f, "パラメーター変更で自動検出に戻す", snapshot(o),
                        {"peaks": ps, "status": "auto", "approved": 0})
        con.execute("INSERT OR REPLACE INTO results(mol,file,auto,peaks,flags,status,approved) VALUES(?,?,?,?,'[]','auto',0)",
                    (mol["id"], f, dumps(ps), dumps(ps)))
    refresh_flags(con, mol["id"], p, slots, traces.keys())


def run_all(con, keep_manual=True):
    files = [r[0] for r in con.execute("SELECT id FROM files ORDER BY id")]
    mols = con.execute("SELECT * FROM molecules ORDER BY id").fetchall()
    job.update(text="ピークを検出中", done=0, total=len(mols))
    for m in mols:
        run_molecule(con, m, files, keep_manual)
        job["done"] += 1


# ---------- 読み込み ----------
def number(text):
    return float(str(text).strip().replace(",", ""))


def read_list(data):
    """分子リスト（CSV）を読む。必要な列は name, q1, q3, rt。is_name（内部標準の名前）と channel は任意。
    同じ name の行が複数あれば複数チャネルとみなす。channel に main と書いた行、なければ最初の行がメイン。
    戻り値は (name, q1, q3, rt, is_name, 確認チャネル[(q1, q3), ...]) のリスト"""
    for enc in ("utf-8-sig", "cp932"):
        try:
            text = data.decode(enc)
            break
        except UnicodeDecodeError:
            text = None
    if text is None:
        raise ValueError("分子リストの文字コードを読めません。UTF-8のCSVで保存してください")
    rows = list(csv.DictReader(io.StringIO(text), delimiter="\t" if "\t" in text.split("\n")[0] else ","))
    out, bad = [], []
    for i, r in enumerate(rows, 2):
        r = {(k or "").strip().lower(): v for k, v in r.items()}
        if not any((v or "").strip() for v in r.values() if isinstance(v, str)):
            continue
        try:
            name = r["name"].strip()
            if not name:
                raise ValueError
            rt = number(r["rt"]) if (r["rt"] or "").strip() else None     # 確認チャネルのRTは空欄でもよい
            out.append((name, number(r["q1"]), number(r["q3"]), rt, (r.get("is_name") or "").strip(),
                        (r.get("channel") or "").strip().lower() in MAIN_WORDS))
        except (KeyError, ValueError, AttributeError, TypeError):
            bad.append(str(i))
    if bad:
        raise ValueError(f"分子リストの {', '.join(bad[:5])} 行目を読めません。列名は name, q1, q3, rt です")
    if not out:
        raise ValueError("分子リストに分子がありません")
    groups = {}
    for row in out:
        groups.setdefault(row[0], []).append(row)
    mols = []
    for name, rs in groups.items():
        mains = [r for r in rs if r[5]]
        if len(mains) > 1:
            raise ValueError(f"「{name}」にメインのチャネルが2つ以上あります")
        main = mains[0] if mains else rs[0]
        if main[3] is None:
            raise ValueError(f"「{name}」のメインのチャネルに rt がありません")
        if any(r[3] is not None and abs(r[3] - main[3]) > 0.2 for r in rs):
            raise ValueError(f"「{name}」のチャネル間で rt が違います。別の分子なら名前を変えてください")
        std = main[4] or next((r[4] for r in rs if r[4]), "")
        mols.append((*main[:4], std, [(r[1], r[2]) for r in rs if r is not main]))
    missing = sorted({m[4] for m in mols if m[4]} - groups.keys())
    if missing:
        raise ValueError("内部標準の名前がリストにありません: " + ", ".join(missing[:5]))
    return mols


def pick(chroms, q1, q3, rt):
    """Q1/Q3 が合い、測定時間に rt を含む波形のうち、いちばん近いものを返す"""
    hit = [c for c in chroms if abs(c[0] - q1) <= MZ_TOL and abs(c[1] - q3) <= MZ_TOL and c[2][0] <= rt <= c[2][-1]]
    return min(hit, key=lambda c: (abs(c[0] - q1) + abs(c[1] - q3), abs((c[2][0] + c[2][-1]) / 2 - rt)), default=None)


def blobs(c):
    return c[2].astype("<f4").tobytes(), c[3].astype("<f4").tobytes()


def same_ion(a, b):
    return abs(a[1] - b[1]) <= 0.05 and abs(a[2] - b[2]) <= 0.05


def move(src, dst):
    """Windowsでは、ウイルス対策ソフトなどが一瞬ファイルをつかむことがあるため、少し待ってやり直す"""
    for i in range(20):
        try:
            return shutil.move(src, dst)
        except PermissionError:
            if i == 19:
                raise
            time.sleep(0.25)


def import_job(mols, paths, tmp):
    con = None
    try:
        with lock:
            # 前のデータは消さず、data/old に移して残す
            if db.DB.exists():
                c = db.connect(); c.execute("PRAGMA wal_checkpoint(TRUNCATE)"); c.close()
                (db.DATA / "old").mkdir(exist_ok=True)
                move(db.DB, db.DATA / "old" / f"project_{datetime.datetime.now():%Y%m%d_%H%M%S_%f}.db")
            for x in ("-wal", "-shm"):
                pathlib.Path(str(db.DB) + x).unlink(missing_ok=True)
            con = db.connect()
            for i, m in enumerate(mols, 1):
                near = [o[3] for o in mols if o is not m and same_ion(o, m) and o[3] != m[3]]
                lo = max([(r + m[3]) / 2 for r in near if r < m[3]], default=-1e9)
                hi = min([(r + m[3]) / 2 for r in near if r > m[3]], default=1e9)
                con.execute("INSERT INTO molecules(id,name,q1,q3,rt,is_name,lo,hi,subs) VALUES(?,?,?,?,?,?,?,?,?)", (i, *m[:5], lo, hi, dumps(m[5])))
            job.update(text="ファイルを読み込み中", done=0, total=len(paths))
            for fid, path in enumerate(paths, 1):
                error, found = "", 0
                try:
                    chroms = list(read_mrm(path))
                    for i, m in enumerate(mols, 1):
                        c = pick(chroms, m[1], m[2], m[3])
                        if c:
                            con.execute("INSERT INTO traces VALUES(?,?,?,?)", (i, fid, *blobs(c)))
                            found += 1
                        for ch, (q1, q3) in enumerate(m[5]):
                            c = pick(chroms, q1, q3, m[3])
                            if c:
                                con.execute("INSERT INTO subtraces VALUES(?,?,?,?,?)", (i, fid, ch, *blobs(c)))
                    if not chroms:
                        error = "MRMの波形が見つかりません"
                    elif not found:
                        error = "リストの分子と一致する波形がありません"
                except Exception as ex:
                    error = f"読み込み失敗: {ex}"
                con.execute("INSERT INTO files VALUES(?,?,?)", (fid, path.stem, error))
                con.commit()
                job["done"] += 1
            run_all(con)
            con.commit()
    except Exception as ex:
        job["error"] = str(ex)
    finally:
        if con:
            con.close()
        shutil.rmtree(tmp, ignore_errors=True)
        job["running"] = False


def start(target, *args):
    if job["running"]:
        raise HTTPException(409, "前の処理が終わるまでお待ちください")
    job.update(running=True, error="", text="準備中", done=0, total=0)
    threading.Thread(target=target, args=args, daemon=True).start()
    return {"ok": True}


@app.post("/api/import")
def import_files(files: list[UploadFile] = File(...), mol_list: UploadFile = File(...)):
    if job["running"]:
        raise HTTPException(409, "前の処理が終わるまでお待ちください")
    try:
        mols = read_list(mol_list.file.read())
    except ValueError as ex:
        raise HTTPException(400, str(ex))
    names = [pathlib.PurePath((f.filename or "").replace("\\", "/")).name for f in files]
    if any(not n.lower().endswith(".mzml") for n in names):
        raise HTTPException(400, "波形データは .mzML ファイルを選んでください")
    if len(set(names)) != len(names):
        raise HTTPException(400, "同じ名前のファイルが含まれています")
    tmp = pathlib.Path(tempfile.mkdtemp())
    paths = []
    for name, f in sorted(zip(names, files), key=lambda x: x[0]):
        with open(tmp / name, "wb") as out:
            shutil.copyfileobj(f.file, out)
        paths.append(tmp / name)
    return start(import_job, mols, paths, tmp)


@app.post("/api/demo")
def demo():
    if job["running"]:
        raise HTTPException(409, "前の処理が終わるまでお待ちください")
    tmp = pathlib.Path(tempfile.mkdtemp())
    make_demo(tmp)
    return start(import_job, read_list((tmp / "molecules.csv").read_bytes()), sorted(tmp.glob("*.mzML")), tmp)


# ---------- 表示 ----------
@app.get("/api/state")
def state():
    con = db.connect()
    files = [dict(r) for r in con.execute("SELECT * FROM files ORDER BY id")]
    mols = [dict(r) for r in con.execute(
        "SELECT m.id, m.name, m.q1, m.q3, m.rt, m.params IS NOT NULL AS own,"
        " COALESCE(SUM(r.flags!='[]' AND r.approved=0),0) AS todo, COALESCE(SUM(r.status!='auto'),0) AS edited"
        " FROM molecules m LEFT JOIN results r ON r.mol=m.id GROUP BY m.id ORDER BY m.id")]
    con.close()
    return {"files": files, "molecules": mols, "job": job, "version": VERSION, "folder": str(db.DATA)}


@app.get("/api/progress")
def progress():
    return job


@app.get("/api/molecule/{mol_id}")
def molecule(mol_id: int):
    con = db.connect()
    m = get_mol(con, mol_id)
    traces = load_traces(con, mol_id)
    p = params_of(con, m)
    subs = {}
    for r in con.execute("SELECT * FROM subtraces WHERE mol=? ORDER BY ch", (mol_id,)):
        subs.setdefault(r["file"], []).append({"ch": r["ch"], "t": np.round(np.frombuffer(r["t"], "<f4").astype(float), 4).tolist(),
                                               "y": np.round(np.frombuffer(r["y"], "<f4").astype(float), 1).tolist()})
    out = []
    for r in con.execute("SELECT r.*, f.name FROM results r JOIN files f ON f.id=r.file WHERE mol=? ORDER BY file", (mol_id,)):
        tr = traces.get(r["file"])
        out.append({"file": r["file"], "name": r["name"], "peaks": json.loads(r["peaks"]), "flags": json.loads(r["flags"]),
                    "status": r["status"], "approved": r["approved"], "subs": subs.get(r["file"], []),
                    "t": np.round(tr[0], 4).tolist() if tr else [], "y": np.round(tr[1], 1).tolist() if tr else []})
    con.close()
    return {"id": m["id"], "name": m["name"], "q1": m["q1"], "q3": m["q3"], "rt": m["rt"], "subs": json.loads(m["subs"]),
            "slots": json.loads(m["slots"]), "range": search_range(m, p), "files": out}


@app.get("/api/overview/{file_id}")
def overview(file_id: int):
    """1ファイルの全分子を1画面に出すためのデータ（ピークの周辺だけ）"""
    con = db.connect()
    out = []
    for r in con.execute("SELECT m.id, m.name, m.rt, r.peaks, r.flags, r.approved, t.t, t.y FROM molecules m"
                         " JOIN results r ON r.mol=m.id AND r.file=? JOIN traces t ON t.mol=m.id AND t.file=r.file", (file_id,)):
        ps = json.loads(r["peaks"])
        if not ps:
            continue
        t, y = np.frombuffer(r["t"], "<f4"), np.frombuffer(r["y"], "<f4")
        a, b = np.searchsorted(t, [ps[0]["start"] - 0.02, ps[-1]["end"] + 0.02])
        out.append({"id": r["id"], "name": r["name"], "peaks": ps, "flag": r["flags"] != "[]" and not r["approved"],
                    "t": np.round(t[a:b].astype(float), 4).tolist(), "y": np.round(y[a:b].astype(float), 1).tolist()})
    con.close()
    return out


# ---------- 修正 ----------
class Edit(BaseModel):
    mol: int
    file: int
    action: str              # redetect / exact / none / auto / approve
    start: float = 0
    end: float = 0
    user: str = ""
    all_files: bool = False  # True なら、同じ幅で全ファイルをやり直す（redetect / exact だけ）


ACTIONS = {"redetect": "幅の中を再検出", "exact": "幅のまま積分", "none": "ピークなし", "auto": "自動検出に戻す", "approve": "承認"}


def snapshot(r):
    return {"peaks": json.loads(r["peaks"]), "status": r["status"], "approved": r["approved"]}


def add_history(con, user, mol, file, action, before, after):
    con.execute("INSERT INTO edits(at,user,mol,file,action,before,after) VALUES(?,?,?,?,?,?,?)",
                (datetime.datetime.now().astimezone().isoformat(timespec="seconds"), user, mol, file, action, dumps(before), dumps(after)))


def save(con, mol, news):
    """news は {ファイル: 新しい結果}"""
    con.executemany("UPDATE results SET peaks=?, status=?, approved=? WHERE mol=? AND file=?",
                    [(dumps(new["peaks"]), new["status"], new["approved"], mol["id"], file) for file, new in news.items()])
    have = {r[0] for r in con.execute("SELECT file FROM traces WHERE mol=?", (mol["id"],))}
    refresh_flags(con, mol["id"], params_of(con, mol), json.loads(mol["slots"]), have)


def to_slots(found, slots):
    """再検出したピークを、近い共通RTの枠に入れる。枠が足りなければ増やす"""
    got, rest = pk.assign(found, slots, 1e9)
    for q in rest:
        got.append({**q, "slot": max([len(slots)] + [g["slot"] for g in got]) + 1})
    return sorted(got, key=lambda q: q["slot"])


def check_idle():
    if job["running"]:
        raise HTTPException(409, "処理中です。終わってから修正してください")


def edit_all(con, mol, e):
    """同じ幅で全ファイルをやり直す。見つからないファイルは変えない"""
    p, lo, hi = params_of(con, mol), min(e.start, e.end), max(e.start, e.end)
    rows = {r["file"]: r for r in con.execute("SELECT * FROM results WHERE mol=? ORDER BY file", (mol["id"],))}
    traces = {f: tr for f, tr in load_traces(con, mol["id"]).items() if f in rows}
    if e.action == "exact":
        ones = [pk.integrate_exact(*tr, p, lo, hi) for tr in traces.values()]
        found = [[{**q, "slot": 1}] if q else [] for q in ones]
        slots = [{"rt": float(np.median([q["rt"] for q in ones if q])), "main": True}] if any(ones) else []
    else:
        # 共通RTも、選んだ幅の中で決め直す。人が場所を示しているので、S/N比の基準は下げる
        near = min(max(mol["rt"], lo), hi)
        low = lambda t, y, p, lo, hi, min_sn=None: pk.redetect(t, y, p, lo, hi, min(2.0, p["min_sn"]))
        slots, found = pk.process_molecule(list(traces.values()), near, p, lo, hi, low)
    news = {f: {"peaks": [{**q, "version": VERSION} for q in ps], "status": "manual", "approved": 0}
            for f, ps in zip(traces, found) if ps}
    if not news:
        raise HTTPException(422, "この幅の中にピークが見つかりません。幅を広げるか「幅のまま積分」を使ってください")
    # まとめて元に戻せるよう、最初の履歴の番号と、前の共通RTを一緒に残す
    batch = con.execute("SELECT COALESCE(MAX(id),0)+1 FROM edits").fetchone()[0]
    for f, new in news.items():
        add_history(con, e.user, mol["id"], f, f"全ファイル：{ACTIONS[e.action]}（{lo:.3f}–{hi:.3f}分）", snapshot(rows[f]),
                    {**new, "batch": batch, "old_slots": json.loads(mol["slots"])})
    con.execute("UPDATE molecules SET slots=? WHERE id=?", (dumps(slots), mol["id"]))
    save(con, get_mol(con, mol["id"]), news)
    return {"ok": True, "changed": len(news), "missed": len(rows) - len(news)}


@app.post("/api/edit")
def edit(e: Edit):
    check_idle()
    if e.action not in ACTIONS or e.all_files and e.action not in ("redetect", "exact"):
        raise HTTPException(400, "不明な操作です")
    with lock:
        con = db.connect()
        try:
            mol = get_mol(con, e.mol)
            if e.all_files:
                done = edit_all(con, mol, e)
                con.commit()
                return done
            row = con.execute("SELECT * FROM results WHERE mol=? AND file=?", (e.mol, e.file)).fetchone()
            if not row:
                raise HTTPException(404, "結果が見つかりません")
            before = snapshot(row)
            new = {**before, "approved": 1}
            if e.action in ("redetect", "exact"):
                tr = load_traces(con, e.mol).get(e.file)
                if not tr:
                    raise HTTPException(400, "このファイルには波形がありません")
                p, lo, hi = params_of(con, mol), min(e.start, e.end), max(e.start, e.end)
                if e.action == "exact":
                    one = pk.integrate_exact(*tr, p, lo, hi)
                    found = [one] if one else []
                else:
                    # 人が場所を示しているので、S/N比の基準を下げて探す
                    found = pk.redetect(*tr, p, lo, hi, min_sn=min(2.0, p["min_sn"]), near=mol["rt"])
                    top = max([q["height"] for q in found], default=0)
                    found = [q for q in found if q["height"] >= p["second_ratio"] * top]
                    found = sorted(found, key=lambda q: -q["height"])[: int(p["max_peaks"])]
                    found.sort(key=lambda q: q["rt"])
                if not found:
                    raise HTTPException(422, "この幅の中にピークが見つかりません。幅を広げるか「幅のまま積分」を使ってください")
                for q in found:
                    q["version"] = VERSION
                new.update(peaks=to_slots(found, json.loads(mol["slots"])), status="manual")
            elif e.action == "none":
                new.update(peaks=[], status="none")
            elif e.action == "auto":
                new.update(peaks=json.loads(row["auto"]), status="auto", approved=0)
            detail = f"（{min(e.start, e.end):.3f}–{max(e.start, e.end):.3f}分）" if e.action in ("redetect", "exact") else ""
            add_history(con, e.user, e.mol, e.file, ACTIONS[e.action] + detail, before, new)
            save(con, mol, {e.file: new})
            con.commit()
        finally:
            con.close()
    return {"ok": True}


@app.post("/api/undo")
def undo(user: str = ""):
    """直前の修正を1つ元に戻す。全ファイルの再検出は、まとめて戻す。履歴の行は消さない"""
    check_idle()
    with lock:
        con = db.connect()
        try:
            r = con.execute("SELECT * FROM edits WHERE undone=0 ORDER BY id DESC LIMIT 1").fetchone()
            if not r:
                raise HTTPException(400, "元に戻す修正がありません")
            after, rows = json.loads(r["after"]), [r]
            if "batch" in after:
                rows = con.execute("SELECT * FROM edits WHERE undone=0 AND id>=? ORDER BY id", (after["batch"],)).fetchall()
                con.execute("UPDATE molecules SET slots=? WHERE id=?", (dumps(after["old_slots"]), r["mol"]))
            save(con, get_mol(con, r["mol"]), {q["file"]: json.loads(q["before"]) for q in rows})
            for q in rows:
                con.execute("UPDATE edits SET undone=1 WHERE id=?", (q["id"],))
                con.execute("INSERT INTO edits(at,user,mol,file,action,before,after,undone) VALUES(?,?,?,?,?,?,?,1)",
                            (datetime.datetime.now().astimezone().isoformat(timespec="seconds"), user, q["mol"], q["file"],
                             "元に戻す：" + q["action"], q["after"], q["before"]))
            con.commit()
            return {"mol": r["mol"], "file": r["file"], "count": len(rows)}
        finally:
            con.close()


# ---------- パラメーター ----------
class ParamsIn(BaseModel):
    values: dict[str, float]
    mol: int | None = None       # None なら全分子に適用
    keep_manual: bool = True


LIMITS = {"rt_window": (.02, 60), "common_tol": (.005, 5), "common_fraction": (0, 1), "max_peaks": (1, 5), "second_ratio": (0, 1),
          "split_depth": (.01, .95), "smooth_points": (1, 51), "min_sn": (1, 1000), "edge_fraction": (.001, .3),
          "flag_sn": (0, 10000), "flag_rt": (.001, 5), "flag_overlap": (0, 1), "flag_shape": (0, 1)}


@app.get("/api/params")
def get_params(mol: int | None = None):
    con = db.connect()
    p = params_of(con, get_mol(con, mol)) if mol else common_params(con)
    con.close()
    return {"values": p, "defaults": pk.DEFAULT_PARAMS, "limits": LIMITS}


def params_job(values, keep_manual):
    con = None
    try:
        with lock:
            con = db.connect()
            con.execute("INSERT OR REPLACE INTO settings VALUES('params',?)", (dumps(values),))
            con.execute("UPDATE molecules SET params=NULL")
            run_all(con, keep_manual)
            con.commit()
    except Exception as ex:
        job["error"] = str(ex)
    finally:
        if con:
            con.close()
        job["running"] = False


@app.post("/api/params")
def set_params(b: ParamsIn):
    check_idle()
    for k, v in b.values.items():
        if k not in LIMITS or not LIMITS[k][0] <= v <= LIMITS[k][1]:
            raise HTTPException(400, f"値が範囲外です: {k}")
    values = {k: int(v) if k in ("max_peaks", "smooth_points") else v for k, v in b.values.items()}
    if b.mol is None:
        return start(params_job, values, b.keep_manual)
    with lock:
        con = db.connect()
        try:
            con.execute("UPDATE molecules SET params=? WHERE id=?", (dumps(values), b.mol))
            run_molecule(con, get_mol(con, b.mol), [r[0] for r in con.execute("SELECT id FROM files ORDER BY id")], b.keep_manual)
            con.commit()
        finally:
            con.close()
    return {"ok": True}


# ---------- 出力 ----------
def safe(x):
    """表計算ソフトが数式として実行しないようにする"""
    return "'" + x if isinstance(x, str) and x[:1] in "=+-@" and x else x


@app.get("/api/export/{kind}.csv")
def export(kind: str):
    con = db.connect()
    files = con.execute("SELECT * FROM files ORDER BY id").fetchall()
    mols = con.execute("SELECT * FROM molecules ORDER BY id").fetchall()
    res = {(r["mol"], r["file"]): r for r in con.execute("SELECT * FROM results")}
    peaks = {k: {q["slot"]: q for q in json.loads(r["peaks"])} for k, r in res.items()}
    main = {m["id"]: next((i for i, s in enumerate(json.loads(m["slots"]), 1) if s["main"]), 1) for m in mols}
    slots = {m["id"]: sorted({s for f in files for s in peaks.get((m["id"], f["id"]), {})}) for m in mols}
    by_name = {m["name"]: m["id"] for m in mols}
    rows = []
    if kind in ("areas", "ratios"):
        cols = [(m, s) for m in mols for s in slots[m["id"]]]
        rows.append(["file"] + [m["name"] + (f"_P{s}" if len(slots[m["id"]]) > 1 else "") for m, s in cols])
        for f in files:
            row = [f["name"]]
            for m, s in cols:
                q, v = peaks.get((m["id"], f["id"]), {}).get(s), ""
                if q and kind == "areas":
                    v = round(q["area"], 2)
                elif q and m["is_name"]:
                    i = by_name[m["is_name"]]
                    std = peaks.get((i, f["id"]), {}).get(main[i])
                    v = round(q["area"] / std["area"], 6) if std and std["area"] > 0 else ""
                row.append(v)
            rows.append(row)
    elif kind == "peaks":
        rows.append("file molecule peak rt_min start_min end_min area_intensity_sec height sn fwhm_min gaussian_fit app_version status approved flags".split())
        for m in mols:
            for f in files:
                r = res.get((m["id"], f["id"]))
                if not r:
                    continue
                tail = [r["status"], r["approved"], " / ".join(json.loads(r["flags"]))]
                for s, q in sorted(peaks[(m["id"], f["id"])].items()):
                    rows.append([f["name"], m["name"], s, *[round(q[k], 4) for k in ("rt", "start", "end", "area", "height", "sn", "fwhm", "shape")], q.get("version", ""), *tail])
                if not peaks[(m["id"], f["id"])]:
                    rows.append([f["name"], m["name"], "", *[""] * 9, *tail])
    elif kind == "history":
        rows.append(["datetime", "user", "molecule", "file", "action", "before", "after"])
        short = lambda s: " / ".join(f"P{q['slot']} RT{q['rt']:.3f} area{q['area']:.1f}" for q in json.loads(s)["peaks"]) or "ピークなし"
        for r in con.execute("SELECT e.*, m.name mn, f.name fn FROM edits e JOIN molecules m ON m.id=e.mol JOIN files f ON f.id=e.file ORDER BY e.id"):
            rows.append([r["at"], r["user"], r["mn"], r["fn"], r["action"], short(r["before"]), short(r["after"])])
    elif kind == "params":
        rows.append(["app_version", "molecule", *pk.DEFAULT_PARAMS])
        for name, p in [("(all)", common_params(con))] + [(m["name"], params_of(con, m)) for m in mols if m["params"]]:
            rows.append([VERSION, name, *[p[k] for k in pk.DEFAULT_PARAMS]])
    else:
        raise HTTPException(404)
    con.close()
    buf = io.StringIO()
    csv.writer(buf).writerows([[safe(x) for x in r] for r in rows])
    return Response(buf.getvalue().encode("utf-8-sig"), media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="{kind}.csv"'})


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")


app.mount("/static", StaticFiles(directory=STATIC), name="static")
