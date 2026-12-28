"""MRMピーク修正アプリの本体（FastAPI）"""
import csv, datetime, io, json, mimetypes, os, pathlib, re, shutil, sqlite3, tempfile, threading, time
from urllib.parse import urlsplit
import numpy as np
from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from starlette.background import BackgroundTask
from . import align, db, peaks as pk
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


def rt_curves(con):
    """RT補正の設定と、サンプルごとのずれの曲線。オフなら None"""
    row = con.execute("SELECT value FROM settings WHERE key='rt_correct'").fetchone()
    return json.loads(row[0]) if row else None


def load_shifts(con, mol):
    """この分子のRTでの、サンプルごとのずれ（分）を {ファイル: ずれ} で返す。補正がオフなら、すべて 0"""
    curves = rt_curves(con)
    return {r[0]: align.shift_at(curves, r[0], mol["rt"]) for r in con.execute("SELECT id FROM files")}


def moved(peaks, s):
    """ピークの時間を s だけ動かす。ピークを探すときは補正した時間、保存と表示は元の時間を使うため"""
    return [{k: v + s if k in ("rt", "start", "end", "other_rt") else v for k, v in q.items()} for q in peaks] if s else peaks


def load_sub_peaks(con, mol, p, shift):
    """確認チャネルのピークを {ファイル: [チャネルごとのピークのリスト]} で返す。時間は補正した後の値"""
    lo, hi = search_range(mol, p)
    out = {}
    for r in con.execute("SELECT * FROM subtraces WHERE mol=? ORDER BY ch", (mol["id"],)):
        t, y = np.frombuffer(r["t"], "<f4").astype(float), np.frombuffer(r["y"], "<f4").astype(float)
        out.setdefault(r["file"], []).append(pk.channel_peaks(t - shift[r["file"]], y, p, lo, hi))
    return out


def list_files(con):
    """ファイルを、利用者が決めたサンプル順で返す。決めていなければ読み込んだ順"""
    files = con.execute("SELECT * FROM files ORDER BY id").fetchall()
    row = con.execute("SELECT value FROM settings WHERE key='file_order'").fetchone()
    place = {f: i for i, f in enumerate(json.loads(row[0]))} if row else {}
    return sorted(files, key=lambda f: place.get(f["id"], len(place) + f["id"]))


def get_mol(con, mol_id):
    mol = con.execute("SELECT * FROM molecules WHERE id=?", (mol_id,)).fetchone()
    if not mol:
        raise HTTPException(404, "分子が見つかりません")
    return mol


def search_range(mol, p):
    """探す範囲。同じQ1/Q3の異性体があるときは、隣の分子との中間で区切る"""
    return max(mol["rt"] - p["rt_window"], mol["lo"]), min(mol["rt"] + p["rt_window"], mol["hi"])


# ---------- 自動検出 ----------
def refresh_flags(con, mol, p, slots, trace_files, subs=None):
    mol_id = mol["id"]
    shift = load_shifts(con, mol)
    subs = load_sub_peaks(con, mol, p, shift) if subs is None else subs
    rows = con.execute("SELECT file, peaks FROM results WHERE mol=?", (mol_id,)).fetchall()
    allp = {r["file"]: json.loads(r["peaks"]) for r in rows}
    widths = {}
    for s in range(1, len(slots) + 1):
        w = [q["fwhm"] for ps in allp.values() for q in ps if q["slot"] == s]
        if len(w) >= 3:
            widths[s] = float(np.median(w))
    con.executemany("UPDATE results SET flags=? WHERE mol=? AND file=?",
                    [(dumps(pk.make_flags(moved(ps, -shift[f]), slots, widths, p, f in trace_files, subs.get(f, ()))), mol_id, f) for f, ps in allp.items()])


def shifted(traces, files, shift):
    """波形の時間軸を、サンプルのずれの分だけ戻す。強度は変えない"""
    return [(traces[f][0] - shift[f], traces[f][1]) if f in traces else None for f in files]


def measure_shifts(con, mols, files):
    """多くの分子のピークを目印に、サンプルごとのずれを見積もって保存する。広く探してから、幅を狭めてもう一度行う"""
    curves = None
    for n, tol in enumerate(align.STEPS, 1):
        job.update(text=f"RTのずれを測定中 {n}/{len(align.STEPS)}", done=0, total=len(mols))
        found = []
        for m in mols:
            p = params_of(con, m)
            shift = {f: align.shift_at(curves, f, m["rt"]) for f in files}
            slots, res = pk.process_molecule(shifted(load_traces(con, m["id"]), files, shift), m["rt"], {**p, "common_tol": max(tol, p["common_tol"])}, *search_range(m, p))
            if slots:
                k = next(i for i, s in enumerate(slots, 1) if s["main"])
                # 肩や頭打ちのピークは、RTが不正確になりやすいので目印にしない
                marks = {f: (q["rt"] + shift[f], q["sn"]) for f, ps in zip(files, res) for q in ps if q["slot"] == k and not q.get("shoulder") and not q["saturated"]}
                found.append((slots[k - 1]["rt"], len(slots) == 1 and not slots[0]["others"], marks))
            job["done"] += 1
        curves = align.estimate(found, files)
    con.execute("INSERT OR REPLACE INTO settings VALUES('rt_correct',?)", (dumps(curves),))


def run_molecule(con, mol, files, keep_manual):
    p = params_of(con, mol)
    traces = load_traces(con, mol["id"])
    lo, hi = search_range(mol, p)
    shift = load_shifts(con, mol)
    subs = load_sub_peaks(con, mol, p, shift)
    slots, results = pk.process_molecule(shifted(traces, files, shift), mol["rt"], p, lo, hi, subs=[subs.get(f, []) for f in files] if subs else None)
    results = [moved(ps, shift[f]) for f, ps in zip(files, results)]
    old = {r["file"]: r for r in con.execute("SELECT * FROM results WHERE mol=?", (mol["id"],))}
    # 半分以上のファイルを人が選び直した分子は、共通RTも人が選んだピークから決める
    picked = [q["rt"] - shift[f] for f, r in old.items() if r["status"] == "manual" for q in json.loads(r["peaks"])[:1]]
    if keep_manual and len(slots) <= 1 and len(picked) * 2 >= len(files):
        rt = float(np.median(picked))
        same = slots and abs(slots[0]["rt"] - rt) <= p["common_tol"]
        slots = [{"rt": rt, "main": True, "others": slots[0]["others"] if same else []}]
    con.execute("UPDATE molecules SET slots=? WHERE id=?", (dumps(slots), mol["id"]))
    for ps in results:
        for q in ps:
            q["version"] = VERSION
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
    refresh_flags(con, mol, p, slots, traces.keys(), subs)


def run_all(con, keep_manual=True):
    files = [r[0] for r in con.execute("SELECT id FROM files ORDER BY id")]
    mols = con.execute("SELECT * FROM molecules ORDER BY id").fetchall()
    if rt_curves(con):
        measure_shifts(con, mols, files)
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


def archive():
    """今のデータは消さず、data/old に移して残す。移した先を返す"""
    dst = None
    if db.DB.exists():
        c = db.connect(); c.execute("PRAGMA wal_checkpoint(TRUNCATE)"); c.close()
        (db.DATA / "old").mkdir(exist_ok=True)
        dst = db.DATA / "old" / f"project_{datetime.datetime.now():%Y%m%d_%H%M%S_%f}.db"
        move(db.DB, dst)
    for x in ("-wal", "-shm"):
        pathlib.Path(str(db.DB) + x).unlink(missing_ok=True)
    return dst


def set_ranges(con):
    """同じQ1/Q3の異性体があるときの、探す範囲の境目を決め直す。境目が変わった分子の番号を返す"""
    mols = [(m["name"], m["q1"], m["q3"], m["rt"], m["id"], m["lo"], m["hi"]) for m in con.execute("SELECT * FROM molecules ORDER BY id")]
    moved_ids = set()
    for m in mols:
        near = [o[3] for o in mols if o is not m and same_ion(o, m) and o[3] != m[3]]
        lo = max([(r + m[3]) / 2 for r in near if r < m[3]], default=-1e9)
        hi = min([(r + m[3]) / 2 for r in near if r > m[3]], default=1e9)
        if (lo, hi) != (m[5], m[6]):
            con.execute("UPDATE molecules SET lo=?, hi=? WHERE id=?", (lo, hi, m[4]))
            moved_ids.add(m[4])
    return moved_ids


def import_job(mols, paths, tmp):
    con = None
    try:
        with lock:
            archive()
            con = db.connect()
            for i, m in enumerate(mols, 1):
                con.execute("INSERT INTO molecules(id,name,q1,q3,rt,is_name,subs) VALUES(?,?,?,?,?,?,?)", (i, *m[:5], dumps(m[5])))
            set_ranges(con)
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


# ---------- 作業ファイル（.mrm）の保存と読み込み ----------
@app.get("/api/project/save")
def save_project(name: str = ""):
    """今の作業を全部、1つのファイルにして渡す。中身は project.db の写し。今の作業は変えない"""
    check_idle()
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", name).strip(" .")[:80] or f"MRM_{datetime.datetime.now():%Y%m%d_%H%M}"
    if not name.lower().endswith(".mrm"):
        name += ".mrm"
    handle, tmp = tempfile.mkstemp(suffix=".mrm")
    os.close(handle)
    with lock:
        con, out = db.connect(), sqlite3.connect(tmp)
        try:
            con.backup(out)
            out.execute("PRAGMA journal_mode=DELETE")
            out.execute("INSERT OR REPLACE INTO settings VALUES('project',?)",
                        (dumps({"saved": datetime.datetime.now().astimezone().isoformat(timespec="seconds"), "version": VERSION}),))
            out.commit()
        finally:
            out.close()
            con.close()
    return FileResponse(tmp, media_type="application/octet-stream", filename=name, background=BackgroundTask(os.unlink, tmp))


def only_numbers(x):
    """JSONの中身が、数だけでできているか"""
    if isinstance(x, (list, dict)):
        return all(only_numbers(v) for v in (x.values() if isinstance(x, dict) else x))
    return x is None or isinstance(x, (int, float))


def check_project(path):
    """開いてよい作業ファイルかを確かめる。だめなら ValueError。保存した情報（版など）を返す"""
    with open(path, "rb") as f:
        if f.read(16) != b"SQLite format 3\x00":
            raise ValueError("このソフトで保存したファイル（.mrm）ではありません")
    con, model = sqlite3.connect(path), sqlite3.connect(":memory:")
    try:
        if con.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise ValueError("ファイルが壊れています")
        # 表の形が、このソフトのものと同じかを見る。余計な仕掛け（トリガーなど）があれば開かない
        model.executescript(db.SCHEMA)
        if con.execute("SELECT 1 FROM sqlite_master WHERE type NOT IN ('table','index')").fetchone():
            raise ValueError("このソフトで保存したファイルではありません")
        for (table,) in model.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall():
            need, have = ({r[1] for r in x.execute(f"PRAGMA table_info({table})")} for x in (model, con))
            if not need <= have:
                raise ValueError("ファイルの形式が違います。別の版で保存した可能性があります")
        # 数であるはずの所に、文字などが入っていないか
        ok = not con.execute("SELECT 1 FROM molecules WHERE typeof(q1) NOT IN ('real','integer') OR typeof(q3) NOT IN ('real','integer') OR typeof(rt) NOT IN ('real','integer')").fetchone()
        ok = ok and all(only_numbers(json.loads(v or "null")) for r in con.execute("SELECT subs, slots, params FROM molecules") for v in r)
        ok = ok and all(only_numbers(json.loads(v)) for (v,) in con.execute("SELECT value FROM settings WHERE key!='project'"))
        ok = ok and all(only_numbers([q[k] for k in ("slot", "rt", "area", "start", "end")]) for r in con.execute("SELECT auto, peaks FROM results") for v in r for q in json.loads(v))
        if not ok:
            raise ValueError("ファイルの中身が正しくありません")
        row = con.execute("SELECT value FROM settings WHERE key='project'").fetchone()
        return json.loads(row[0]) if row else {}
    except (sqlite3.Error, json.JSONDecodeError, KeyError, TypeError):
        raise ValueError("ファイルが壊れているか、このソフトのファイルではありません")
    finally:
        con.close()
        model.close()


@app.post("/api/project/open")
def open_project(file: UploadFile = File(...)):
    """保存した作業ファイルを開く。今の作業は old フォルダに移して残す"""
    check_idle()
    handle, tmp = tempfile.mkstemp(suffix=".mrm")
    with os.fdopen(handle, "wb") as out:
        shutil.copyfileobj(file.file, out)
    try:
        info = check_project(tmp)
        info["name"] = pathlib.PurePath((file.filename or "").replace("\\", "/")).stem
        with lock:
            before = archive()
            try:
                move(tmp, db.DB)
                con = db.connect()
                con.execute("INSERT OR REPLACE INTO settings VALUES('project',?)", (dumps(info),))
                con.commit()
                con.close()
            except Exception:
                if before:           # 開けなければ、前の作業に戻す
                    shutil.copy(before, db.DB)
                raise
    except ValueError as ex:
        raise HTTPException(400, str(ex))
    finally:
        pathlib.Path(tmp).unlink(missing_ok=True)
    return info


# ---------- 表示 ----------
@app.get("/api/state")
def state():
    con = db.connect()
    files = [dict(r) for r in list_files(con)]
    mols = [dict(r) for r in con.execute(
        "SELECT m.id, m.name, m.q1, m.q3, m.rt, m.params IS NOT NULL AS own,"
        " COALESCE(SUM(r.flags!='[]' AND r.approved=0),0) AS todo, COALESCE(SUM(r.status!='auto'),0) AS edited"
        " FROM molecules m LEFT JOIN results r ON r.mol=m.id GROUP BY m.id ORDER BY m.id")]
    row = con.execute("SELECT value FROM settings WHERE key='project'").fetchone()
    project = json.loads(row[0]) if row else {}
    curves = rt_curves(con)
    correct = {"on": bool(curves), "corrected": len(curves["files"]) if curves else 0, "need": align.MIN_ANCHORS}
    con.close()
    return {"files": files, "molecules": mols, "rt_correct": correct, "project": project, "job": job, "version": VERSION, "folder": str(db.DATA)}


@app.get("/api/progress")
def progress():
    return job


@app.get("/api/molecule/{mol_id}")
def molecule(mol_id: int):
    con = db.connect()
    m = get_mol(con, mol_id)
    traces = load_traces(con, mol_id)
    p = params_of(con, m)
    shift = load_shifts(con, m)
    subs = {}
    for r in con.execute("SELECT * FROM subtraces WHERE mol=? ORDER BY ch", (mol_id,)):
        subs.setdefault(r["file"], []).append({"ch": r["ch"], "t": np.round(np.frombuffer(r["t"], "<f4").astype(float), 4).tolist(),
                                               "y": np.round(np.frombuffer(r["y"], "<f4").astype(float), 1).tolist()})
    out = []
    for r in con.execute("SELECT r.*, f.name FROM results r JOIN files f ON f.id=r.file WHERE mol=? ORDER BY file", (mol_id,)):
        tr = traces.get(r["file"])
        out.append({"file": r["file"], "name": r["name"], "peaks": json.loads(r["peaks"]), "flags": json.loads(r["flags"]),
                    "status": r["status"], "approved": r["approved"], "subs": subs.get(r["file"], []), "shift": shift[r["file"]],
                    "t": np.round(tr[0], 4).tolist() if tr else [], "y": np.round(tr[1], 1).tolist() if tr else []})
    place = {f["id"]: i for i, f in enumerate(list_files(con))}
    out.sort(key=lambda f: place[f["file"]])
    con.close()
    return {"id": m["id"], "name": m["name"], "q1": m["q1"], "q3": m["q3"], "rt": m["rt"], "subs": json.loads(m["subs"]),
            "slots": json.loads(m["slots"]), "range": search_range(m, p), "files": out}


@app.get("/api/rtcheck/{mol_id}")
def rtcheck(mol_id: int):
    """1分子の、全サンプルのRTと面積（RT確認の画面用）"""
    con = db.connect()
    m = get_mol(con, mol_id)
    p, slots = params_of(con, m), json.loads(m["slots"])
    shift = load_shifts(con, m)
    subs = load_sub_peaks(con, m, p, shift)
    res = {r["file"]: json.loads(r["peaks"]) for r in con.execute("SELECT file, peaks FROM results WHERE mol=?", (mol_id,))}
    main = next((i for i, s in enumerate(slots, 1) if s["main"]), 1)
    out = []
    for f in list_files(con):
        ps = res.get(f["id"], [])
        # 確認チャネルは、メインのピークにいちばん近いピークのRTを出す
        q = next((q for q in ps if q["slot"] == main), ps[0] if ps else None)
        near = [min((s["rt"] + shift[f["id"]] for s in ch), key=lambda r: abs(r - q["rt"]), default=None) if q else None for ch in subs.get(f["id"], [])]
        out.append({"file": f["id"], "name": f["name"], "subs": near, "shift": shift[f["id"]],
                    "peaks": [{k: q[k] for k in ("slot", "rt", "area")} for q in ps]})
    on = bool(rt_curves(con))
    con.close()
    return {"name": m["name"], "correct": on, "rt": m["rt"], "slots": slots, "main": main, "subs": json.loads(m["subs"]), "limit": p["flag_rt"], "files": out}


@app.get("/api/rtmap")
def rtmap():
    """全分子×全サンプルの、共通RTからのずれ（RT一覧の画面用）。ピークがなければ null"""
    con = db.connect()
    files = list_files(con)
    peaks = {(r["mol"], r["file"]): json.loads(r["peaks"]) for r in con.execute("SELECT mol, file, peaks FROM results")}
    mols, curves = [], rt_curves(con)
    for m in con.execute("SELECT * FROM molecules ORDER BY id"):
        slots = json.loads(m["slots"])
        main = next((i for i, s in enumerate(slots, 1) if s["main"]), 1)
        base = slots[main - 1]["rt"] if slots else m["rt"]       # 共通RTがなければ登録RTを基準にする
        s = {f["id"]: align.shift_at(curves, f["id"], m["rt"]) for f in files}
        rts = [next((q["rt"] for q in peaks.get((m["id"], f["id"]), []) if q["slot"] == main), None) for f in files]
        mols.append({"id": m["id"], "name": m["name"], "rt": base, "registered": m["rt"], "shift": [None if r is None else round(r - base, 4) for r in rts],
                     "rest": [None if r is None else round(r - base - s[f["id"]], 4) for f, r in zip(files, rts)]})
    limit = common_params(con)["flag_rt"]
    con.close()
    anchors = curves["anchors"] if curves else {}
    return {"files": [{"id": f["id"], "name": f["name"], "anchors": anchors.get(str(f["id"]), 0), "corrected": bool(curves) and str(f["id"]) in curves["files"]} for f in files],
            "molecules": mols, "limit": limit, "correct": bool(curves), "need": align.MIN_ANCHORS}


# ---------- 分子リスト ----------
def originals(con):
    """読み込んだときの登録RTとメイン。変更した分子だけを {番号: {"rt", "main"}} で持つ"""
    row = con.execute("SELECT value FROM settings WHERE key='original_list'").fetchone()
    return json.loads(row[0]) if row else {}


@app.get("/api/molecules")
def molecule_list():
    con = db.connect()
    first = originals(con)
    found = dict(con.execute("SELECT mol, SUM(peaks!='[]') FROM results GROUP BY mol").fetchall())
    fixed = dict(con.execute("SELECT mol, SUM(status!='auto' OR approved=1) FROM results GROUP BY mol").fetchall())
    out = []
    for m in con.execute("SELECT * FROM molecules ORDER BY id"):
        now = {"rt": m["rt"], "main": [m["q1"], m["q3"]]}
        slots = json.loads(m["slots"])
        out.append({"id": m["id"], "name": m["name"], "rt": m["rt"], "main": now["main"], "subs": json.loads(m["subs"]),
                    "common": next((s["rt"] for s in slots if s["main"]), None), "found": found.get(m["id"], 0), "fixed": fixed.get(m["id"], 0),
                    "original": first.get(str(m["id"]), now), "changed": str(m["id"]) in first})
    con.close()
    return {"molecules": out}


class Change(BaseModel):
    id: int
    rt: float | None = None
    main: list[float] | None = None      # 新しくメインにするチャネルの [Q1, Q3]


class Changes(BaseModel):
    changes: list[Change]


def swap_main(con, mol, main):
    """メインと確認チャネルを入れ替える。波形も入れ替え、前のメインは同じ位置の確認チャネルになる"""
    subs = json.loads(mol["subs"])
    ch = subs.index(main)
    subs[ch] = [mol["q1"], mol["q3"]]
    con.execute("UPDATE molecules SET q1=?, q3=?, subs=? WHERE id=?", (*main, dumps(subs), mol["id"]))
    old = con.execute("SELECT file, t, y FROM traces WHERE mol=?", (mol["id"],)).fetchall()
    new = con.execute("SELECT file, t, y FROM subtraces WHERE mol=? AND ch=?", (mol["id"], ch)).fetchall()
    con.execute("DELETE FROM traces WHERE mol=?", (mol["id"],))
    con.execute("DELETE FROM subtraces WHERE mol=? AND ch=?", (mol["id"], ch))
    con.executemany("INSERT INTO traces VALUES(?,?,?,?)", [(mol["id"], *r) for r in new])
    con.executemany("INSERT INTO subtraces VALUES(?,?,?,?,?)", [(mol["id"], r["file"], ch, r["t"], r["y"]) for r in old])


def list_job(changes):
    con = None
    try:
        with lock:
            con = db.connect()
            first, swapped = originals(con), set()
            for ch in changes:
                m = get_mol(con, ch.id)
                now = {"rt": m["rt"], "main": [m["q1"], m["q3"]]}
                orig = first.setdefault(str(ch.id), now)
                if ch.main and ch.main != now["main"]:
                    swap_main(con, m, ch.main)
                    swapped.add(ch.id)
                if ch.rt is not None:
                    con.execute("UPDATE molecules SET rt=? WHERE id=?", (ch.rt, ch.id))
                m = get_mol(con, ch.id)
                if {"rt": m["rt"], "main": [m["q1"], m["q3"]]} == orig:
                    del first[str(ch.id)]        # 元の値に戻ったら、変更なしとして扱う
            con.execute("INSERT OR REPLACE INTO settings VALUES('original_list',?)", (dumps(first),))
            todo = sorted({ch.id for ch in changes} | set_ranges(con))
            files = [r[0] for r in con.execute("SELECT id FROM files ORDER BY id")]
            job.update(text="変えた分子を検出中", done=0, total=len(todo))
            for i in todo:
                # メインが変わると、前のチャネルで直した面積は使えないので、自動検出に戻す（履歴は残す）
                run_molecule(con, get_mol(con, i), files, i not in swapped)
                if i in swapped:
                    con.execute("UPDATE edits SET undone=1 WHERE mol=?", (i,))
                job["done"] += 1
            con.commit()
    except Exception as ex:
        job["error"] = str(ex)
    finally:
        if con:
            con.close()
        job["running"] = False


@app.post("/api/molecules")
def change_molecules(b: Changes):
    """登録RTとメインを変える。読み込んだデータ（project.db）の中だけに保存し、元のCSVは変えない"""
    check_idle()
    con = db.connect()
    try:
        for ch in b.changes:
            m = con.execute("SELECT * FROM molecules WHERE id=?", (ch.id,)).fetchone()
            if not m:
                raise HTTPException(400, "分子が見つかりません")
            if ch.main and ch.main != [m["q1"], m["q3"]] and ch.main not in json.loads(m["subs"]):
                raise HTTPException(400, f"「{m['name']}」に、そのチャネルはありません")
            if ch.rt is not None:
                ends = [(tr[0][0], tr[0][-1]) for tr in load_traces(con, ch.id).values() if len(tr[0])]
                if not any(a <= ch.rt <= z for a, z in ends):
                    where = f"（測定した範囲は {min(a for a, _ in ends):.2f}〜{max(z for _, z in ends):.2f} 分）" if ends else ""
                    raise HTTPException(400, f"「{m['name']}」の登録RT {ch.rt} 分には、波形がありません{where}")
    finally:
        con.close()
    if not b.changes:
        raise HTTPException(400, "変更がありません")
    return start(list_job, b.changes)


class Correct(BaseModel):
    on: bool


def correct_job(on):
    con = None
    try:
        with lock:
            con = db.connect()
            con.execute("DELETE FROM settings WHERE key='rt_correct'")
            if on:
                con.execute("INSERT INTO settings VALUES('rt_correct',?)", (dumps({"grid": [], "files": {}, "anchors": {}}),))
            run_all(con)
            con.commit()
    except Exception as ex:
        job["error"] = str(ex)
    finally:
        if con:
            con.close()
        job["running"] = False


@app.post("/api/rtcorrect")
def set_correct(b: Correct):
    """RT補正のオン・オフを切り替え、全分子を検出し直す。人が修正・承認した結果は変えない"""
    check_idle()
    return start(correct_job, b.on)


class Order(BaseModel):
    files: list[int]


@app.post("/api/order")
def set_order(o: Order):
    """サンプルの順番を保存する"""
    check_idle()
    with lock:
        con = db.connect()
        try:
            if sorted(o.files) != [r[0] for r in con.execute("SELECT id FROM files ORDER BY id")]:
                raise HTTPException(400, "サンプルの数が合いません。画面を開き直してください")
            con.execute("INSERT OR REPLACE INTO settings VALUES('file_order',?)", (dumps(o.files),))
            con.commit()
        finally:
            con.close()
    return {"ok": True}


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
    refresh_flags(con, mol, params_of(con, mol), json.loads(mol["slots"]), have)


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
    detail = f"（{lo:.3f}–{hi:.3f}分）"
    # 選んだ幅は、クリックしたサンプルでの時間。他のサンプルでは、ずれの分だけ動かして使う
    shift = load_shifts(con, mol)
    lo, hi = lo - shift.get(e.file, 0), hi - shift.get(e.file, 0)
    traces = dict(zip(traces, shifted(traces, traces, shift)))
    if e.action == "exact":
        ones = [pk.integrate_exact(*tr, p, lo, hi) for tr in traces.values()]
        found = [[{**q, "slot": 1}] if q else [] for q in ones]
        slots = [{"rt": float(np.median([q["rt"] for q in ones if q])), "main": True}] if any(ones) else []
    else:
        # 共通RTも、選んだ幅の中で決め直す。人が場所を示しているので、S/N比の基準は下げる
        near = min(max(mol["rt"], lo), hi)
        low = lambda t, y, p, lo, hi, min_sn=None: pk.redetect(t, y, p, lo, hi, min(2.0, p["min_sn"]))
        slots, found = pk.process_molecule(list(traces.values()), near, p, lo, hi, low)
    news = {f: {"peaks": [{**q, "version": VERSION} for q in moved(ps, shift[f])], "status": "manual", "approved": 0}
            for f, ps in zip(traces, found) if ps}
    if not news:
        raise HTTPException(422, "この幅の中にピークが見つかりません。幅を広げるか「幅のまま積分」を使ってください")
    # まとめて元に戻せるよう、最初の履歴の番号と、前の共通RTを一緒に残す
    batch = con.execute("SELECT COALESCE(MAX(id),0)+1 FROM edits").fetchone()[0]
    for f, new in news.items():
        add_history(con, e.user, mol["id"], f, f"全ファイル：{ACTIONS[e.action]}{detail}", snapshot(rows[f]),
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
                shift = load_shifts(con, mol)[e.file]
                near = mol["rt"] + shift
                if e.action == "exact":
                    one = pk.integrate_exact(*tr, p, lo, hi)
                    found = [one] if one else []
                else:
                    # 人が場所を示しているので、S/N比の基準を下げて探す
                    found = pk.redetect(*tr, p, lo, hi, min_sn=min(2.0, p["min_sn"]), near=near)
                    # 複数あれば、自動検出と同じ決まり（登録RTへの近さ、形）で選ぶ
                    best = pk.find_common([found], min(max(near, lo), hi), 1, p)
                    found = [{k: v for k, v in q.items() if k != "slot"} for q in pk.assign(found, best, p["common_tol"])[0]]
                if not found:
                    raise HTTPException(422, "この幅の中にピークが見つかりません。幅を広げるか「幅のまま積分」を使ってください")
                for q in found:
                    q["version"] = VERSION
                new.update(peaks=moved(to_slots(moved(found, -shift), json.loads(mol["slots"])), shift), status="manual")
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
          "flag_sn": (0, 10000), "flag_rt": (.001, 5), "channel_tol": (.001, 5), "flag_overlap": (0, 1), "flag_shape": (0, 1)}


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
    files = list_files(con)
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
        rows.append(["app_version", "molecule", *pk.DEFAULT_PARAMS, "rt_correction"])
        on = "on" if rt_curves(con) else "off"
        for name, p in [("(all)", common_params(con))] + [(m["name"], params_of(con, m)) for m in mols if m["params"]]:
            rows.append([VERSION, name, *[p[k] for k in pk.DEFAULT_PARAMS], on])
    elif kind == "molecules":
        first = originals(con)
        rows.append("name q1 q3 rt is_name common_rt changed original_q1 original_q3 original_rt sub_channels".split())
        for m in mols:
            o = first.get(str(m["id"]), {"rt": m["rt"], "main": [m["q1"], m["q3"]]})
            common = next((round(s["rt"], 4) for s in json.loads(m["slots"]) if s["main"]), "")
            rows.append([m["name"], m["q1"], m["q3"], m["rt"], m["is_name"], common, "yes" if str(m["id"]) in first else "", *o["main"], o["rt"],
                         " / ".join(f"{a}>{b}" for a, b in json.loads(m["subs"]))])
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
