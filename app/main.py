"""MRM Reader の本体（FastAPI）"""
import csv, datetime, io, json, logging, mimetypes, os, pathlib, re, shutil, sqlite3, tempfile, threading, time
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

app = FastAPI(title="MRM Reader", version=VERSION)


@app.middleware("http")
async def same_site_only(request, call_next):
    """他のWebサイトから、このアプリのデータを読んだり書き換えたりできないようにする"""
    if urlsplit("//" + request.headers.get("host", "")).hostname not in ("127.0.0.1", "localhost", "::1"):
        return Response("forbidden", status_code=403)
    origin = request.headers.get("origin")
    if request.method != "GET" and origin and urlsplit(origin).netloc != request.headers.get("host"):
        return Response("forbidden", status_code=403)
    return await call_next(request)


STATIC = pathlib.Path(__file__).parent / "static"
job = {"running": False, "text": "", "done": 0, "total": 0, "error": "", "failed": []}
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
    """サンプルごとのずれの曲線。どの分子でも使っていなければ None。"on" が 1 なら全分子で使う"""
    row = con.execute("SELECT value FROM settings WHERE key='rt_correct'").fetchone()
    return {"on": 1, **json.loads(row[0])} if row else None


def rt_exceptions(con):
    """全体の設定と違う分子 {番号: 1（使う）/ 0（使わない）}。番号は文字列"""
    row = con.execute("SELECT value FROM settings WHERE key='rt_mols'").fetchone()
    return json.loads(row[0]) if row else {}


def curves_for(con, mol_id, curves=None, exceptions=None):
    """この分子で使うずれの曲線。RT補正を使わない分子なら None"""
    curves = curves or rt_curves(con)
    exceptions = rt_exceptions(con) if exceptions is None else exceptions
    return curves if curves and exceptions.get(str(mol_id), curves["on"]) else None


def manual_shifts(con):
    """人が1つの波形ごとに直したずれ（分）。{分子: {ファイル: ずれ}} で、番号は文字列"""
    row = con.execute("SELECT value FROM settings WHERE key='rt_manual'").fetchone()
    return json.loads(row[0]) if row else {}


def set_manual_shift(con, mol_id, file, s):
    """1つの波形のずれを記録する。None なら消す"""
    got = manual_shifts(con)
    one = got.setdefault(str(mol_id), {})
    one.pop(str(file), None)
    if s is not None:
        one[str(file)] = s
    con.execute("INSERT OR REPLACE INTO settings VALUES('rt_manual',?)", (dumps({m: v for m, v in got.items() if v}),))


def load_shifts(con, mol, manual=True):
    """この分子のRTでの、サンプルごとのずれ（分）を {ファイル: ずれ} で返す。補正がオフなら、すべて 0。
    人が直したずれがあれば、それを優先する。自動検出では使わない（manual=False）"""
    curves = curves_for(con, mol["id"])
    fixed = manual_shifts(con).get(str(mol["id"]), {}) if manual else {}
    return {r[0]: fixed.get(str(r[0]), align.shift_at(curves, r[0], mol["rt"])) for r in con.execute("SELECT id FROM files")}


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


# サンプルの種類。並べる順番もこのとおり。保存するときは番号（0〜4）で持つ
SAMPLE_TYPES = ["Blank", "Standard", "QC", "Sample", "Others"]


def file_types(con):
    """サンプルの種類を {ファイル: 名前} で返す。付けていないものは Sample"""
    row = con.execute("SELECT value FROM settings WHERE key='file_types'").fetchone()
    got = json.loads(row[0]) if row else {}
    return {r[0]: SAMPLE_TYPES[got.get(str(r[0]), 3)] for r in con.execute("SELECT id FROM files")}


def list_files(con):
    """ファイルを、利用者が決めたサンプル順で返す。決めていなければ読み込んだ順"""
    files = con.execute("SELECT * FROM files ORDER BY id").fetchall()
    row = con.execute("SELECT value FROM settings WHERE key='file_order'").fetchone()
    place = {f: i for i, f in enumerate(json.loads(row[0]))} if row else {}
    return sorted(files, key=lambda f: place.get(f["id"], len(place) + f["id"]))


def rejected(con):
    """不採用にした分子の番号"""
    row = con.execute("SELECT value FROM settings WHERE key='rejected'").fetchone()
    return set(json.loads(row[0])) if row else set()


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


def note_failure(mol, ex):
    """1分子の計算が失敗したことを記録し、処理の終わりに画面で知らせる。残りの分子の処理は続ける"""
    logging.exception("計算に失敗: %s", mol["name"])
    if not job["running"]:
        # 1分子だけの操作なら、元の結果を残したまま、その場で知らせる
        raise HTTPException(400, f"「{mol['name']}」の計算に失敗しました：{ex}")
    if mol["id"] not in job["failed"]:
        job["failed"].append(mol["id"])
        n = len(job["failed"])
        if n == 1:
            job["first"] = f"{mol['name']}（{ex}）"
        job["error"] = f"{n}分子の計算に失敗し、ピークなしにしました：{job['first']}" + (f" ほか{n - 1}分子" if n > 1 else "")


def measure_shifts(con, mols, files):
    """多くの分子のピークを目印に、サンプルごとのずれを見積もって保存する。広く探してから、幅を狭めてもう一度行う"""
    curves, on = None, rt_curves(con)["on"]
    for n, tol in enumerate(align.STEPS, 1):
        job.update(text=f"RTのずれを測定中 {n}/{len(align.STEPS)}", done=0, total=len(mols))
        found = []
        for m in mols:
            p = params_of(con, m)
            shift = {f: align.shift_at(curves, f, m["rt"]) for f in files}
            try:
                slots, res = pk.process_molecule(shifted(load_traces(con, m["id"]), files, shift), m["rt"], {**p, "common_tol": max(tol, p["common_tol"])}, *search_range(m, p))
            except Exception:
                slots = []           # 計算できない分子は目印にしない。失敗は、この後の本番の検出で知らせる
            if slots:
                k = next(i for i, s in enumerate(slots, 1) if s["main"])
                # 肩や頭打ちのピークは、RTが不正確になりやすいので目印にしない
                marks = {f: (q["rt"] + shift[f], q["sn"]) for f, ps in zip(files, res) for q in ps if q["slot"] == k and not q.get("shoulder") and not q["saturated"]}
                found.append((slots[k - 1]["rt"], len(slots) == 1 and not slots[0]["others"], marks))
            job["done"] += 1
        curves = align.estimate(found, files)
    con.execute("INSERT OR REPLACE INTO settings VALUES('rt_correct',?)", (dumps({**curves, "on": on}),))


def run_molecule(con, mol, files, keep_manual):
    p = params_of(con, mol)
    traces = load_traces(con, mol["id"])
    lo, hi = search_range(mol, p)
    shift = load_shifts(con, mol, manual=False)
    subs = {}
    try:
        subs = load_sub_peaks(con, mol, p, shift)
        slots, results = pk.process_molecule(shifted(traces, files, shift), mol["rt"], p, lo, hi, subs=[subs.get(f, []) for f in files] if subs else None)
    except Exception as ex:
        note_failure(mol, ex)
        slots, results = [], [[] for _ in files]
    results = [moved(ps, shift[f]) for f, ps in zip(files, results)]
    old = {r["file"]: r for r in con.execute("SELECT * FROM results WHERE mol=?", (mol["id"],))}
    # 半分以上のファイルを人が選び直した分子は、共通RTも人が選んだピークから決める
    fixed = load_shifts(con, mol)
    picked = [q["rt"] - fixed[f] for f, r in old.items() if r["status"] == "manual" for q in json.loads(r["peaks"])[:1]]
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
        set_manual_shift(con, mol["id"], f, None) if fixed[f] != shift[f] else None
        if o and (o["status"] != "auto" or o["approved"]):
            add_history(con, "", mol["id"], f, "パラメーター変更で自動検出に戻す", snapshot(o),
                        {"peaks": ps, "status": "auto", "approved": 0})
        con.execute("INSERT OR REPLACE INTO results(mol,file,auto,peaks,flags,status,approved) VALUES(?,?,?,?,'[]','auto',0)",
                    (mol["id"], f, dumps(ps), dumps(ps)))
    # 人が直したずれがあれば、確認チャネルの照合もそのずれでやり直す
    refresh_flags(con, mol, p, slots, traces.keys(), subs if fixed == shift or not subs else None)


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
            saved = saved_params()
            if saved:
                # 後でデフォルトを変えても、このデータの設定が変わらないよう、データの中に書いておく
                con.execute("INSERT INTO settings VALUES('params',?)", (dumps(saved),))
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
        logging.exception("処理が止まりました")
        job["error"] = str(ex)
    finally:
        if con:
            con.close()
        shutil.rmtree(tmp, ignore_errors=True)
        job["running"] = False


def start(target, *args):
    if job["running"]:
        raise HTTPException(409, "前の処理が終わるまでお待ちください")
    job.update(running=True, error="", failed=[], text="準備中", done=0, total=0)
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
def safe_name(name):
    """ファイル名に使えない文字を置き換える。空なら日時の名前にする"""
    return re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", name).strip(" .")[:80] or f"MRM_{datetime.datetime.now():%Y%m%d_%H%M}"


def project_name(name):
    name = safe_name(name)
    return name if name.lower().endswith(".mrm") else name + ".mrm"


def config_file():
    # 保存先は、読み込んだデータではなくこのPCの設定なので、project.db とは別に持つ
    return db.DATA / "config.json"


def read_config():
    try:
        got = json.loads(config_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        got = {}
    return {"save_folder": "", "cols": 8, "rt_percent": 2, "params": {}, **(got if isinstance(got, dict) else {})}


def write_config(**new):
    db.DATA.mkdir(parents=True, exist_ok=True)
    config_file().write_text(dumps({**read_config(), **new}), encoding="utf-8")


def save_folder():
    return read_config()["save_folder"]


def target_folder():
    """保存先フォルダ。使えなければ、理由を付けて断る"""
    folder = save_folder()
    if not folder:
        raise HTTPException(400, "保存先フォルダが選ばれていません")
    if not os.path.isdir(folder):
        raise HTTPException(400, f"保存先フォルダが見つかりません：{folder}")
    return pathlib.Path(folder)


def write_into(path, make):
    """同じフォルダの仮のファイルに書き終えてから、正しい名前にする。途中で止まっても、前のファイルを壊さない"""
    tmp = None
    try:
        handle, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
        os.close(handle)
        make(tmp)
        os.chmod(tmp, 0o644)         # 仮のファイルは本人しか読めない設定なので、普通のファイルに直す
        os.replace(tmp, path)
    except OSError as ex:
        raise HTTPException(400, f"保存できません。フォルダに書き込めるか確かめてください（{ex.strerror or ex}）")
    finally:
        if tmp:
            pathlib.Path(tmp).unlink(missing_ok=True)


@app.get("/api/folders")
def folders(path: str = ""):
    """フォルダを選ぶ画面用に、中のフォルダの一覧を返す。ファイルの名前は返さない"""
    home = pathlib.Path.home()
    here = pathlib.Path(path) if path else pathlib.Path(save_folder() or home)
    if not path and not here.is_dir():
        here = home
    if not here.is_absolute() or not here.is_dir():
        raise HTTPException(400, "フォルダが見つかりません")
    try:
        inside = sorted((d.name for d in os.scandir(here) if not d.name.startswith((".", "$")) and d.is_dir()), key=str.lower)
    except OSError:
        raise HTTPException(400, "このフォルダを開く権限がありません")
    places = [(n, home / p) for n, p in (("ホーム", ""), ("デスクトップ", "Desktop"), ("書類", "Documents"), ("ダウンロード", "Downloads"))]
    places += [(d, pathlib.Path(d)) for d in (os.listdrives() if hasattr(os, "listdrives") else [])]
    return {"path": str(here), "parent": str(here.parent) if here.parent != here else "", "writable": os.access(here, os.W_OK),
            "folders": [{"name": n, "path": str(here / n)} for n in inside],
            "places": [{"name": n, "path": str(p)} for n, p in places if p.is_dir()]}


class Folder(BaseModel):
    path: str


@app.post("/api/savefolder")
def set_folder(b: Folder):
    """保存先フォルダを決める。空なら、ダウンロードの場所に戻す"""
    if b.path:
        p = pathlib.Path(b.path)
        if not p.is_absolute() or not p.is_dir():
            raise HTTPException(400, "フォルダが見つかりません")
        if not os.access(p, os.W_OK):
            raise HTTPException(400, "このフォルダには書き込めません")
    write_config(save_folder=b.path)
    return {"ok": True}


class Cols(BaseModel):
    cols: int


@app.post("/api/cols")
def set_cols(b: Cols):
    """波形を横に並べる数を覚える"""
    if not 1 <= b.cols <= 20:
        raise HTTPException(400, "列は1〜20で選んでください")
    write_config(cols=b.cols)
    return {"ok": True}


class Percent(BaseModel):
    percent: float


@app.post("/api/rtpercent")
def set_percent(b: Percent):
    """RT一覧で赤く示す、ずれの割合（%）を覚える"""
    if not 0 < b.percent <= 100:
        raise HTTPException(400, "割合は0より大きく100以下にしてください")
    write_config(rt_percent=b.percent)
    return {"ok": True}


class SaveAs(BaseModel):
    name: str = ""
    overwrite: bool = False


@app.post("/api/project/save")
def save_project_to_folder(b: SaveAs):
    """今の作業を、選んだフォルダに保存する"""
    check_idle()
    path = target_folder() / project_name(b.name)
    if path.exists() and not b.overwrite:
        raise HTTPException(409, f"同じ名前のファイルがあります：{path.name}")
    write_into(path, copy_project)
    return {"path": str(path)}


@app.get("/api/project/save")
def save_project(name: str = ""):
    """今の作業を、ダウンロードとして渡す（保存先フォルダを選んでいないとき）"""
    check_idle()
    handle, tmp = tempfile.mkstemp(suffix=".mrm")
    os.close(handle)
    copy_project(tmp)
    return FileResponse(tmp, media_type="application/octet-stream", filename=project_name(name), background=BackgroundTask(os.unlink, tmp))


def copy_project(tmp):
    """今の作業を全部、1つのファイルに写す。中身は project.db の写し。今の作業は変えない"""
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
        kinds = con.execute("SELECT value FROM settings WHERE key='file_types'").fetchone()
        ok = ok and (not kinds or all(v in range(len(SAMPLE_TYPES)) for v in json.loads(kinds[0]).values()))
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
    kinds = file_types(con)
    files = [{**dict(r), "type": kinds[r["id"]]} for r in list_files(con)]
    mols = [dict(r) for r in con.execute(
        "SELECT m.id, m.name, m.q1, m.q3, m.rt, m.params IS NOT NULL AS own,"
        " COALESCE(SUM(r.flags!='[]' AND r.approved=0),0) AS todo, COALESCE(SUM(r.status!='auto'),0) AS edited"
        " FROM molecules m LEFT JOIN results r ON r.mol=m.id GROUP BY m.id ORDER BY m.id")]
    out = rejected(con)
    standards = {r[0] for r in con.execute("SELECT DISTINCT is_name FROM molecules")}
    for m in mols:
        m["rejected"] = m["id"] in out
        m["standard"] = m["name"] in standards
    row = con.execute("SELECT value FROM settings WHERE key='project'").fetchone()
    project = json.loads(row[0]) if row else {}
    curves, exceptions = rt_curves(con), rt_exceptions(con)
    for m in mols:
        m["rt_on"] = bool(curves_for(con, m["id"], curves, exceptions))
    # on は全分子での設定。only は、全体の設定と違う分子の数
    correct = {"on": bool(curves and curves["on"]), "only": len(exceptions), "corrected": len(curves["files"]) if curves else 0, "need": align.MIN_ANCHORS}
    con.close()
    return {"files": files, "molecules": mols, "rt_correct": correct, "project": project, "save_folder": save_folder(), "cols": read_config()["cols"], "rt_percent": read_config()["rt_percent"], "job": job, "version": VERSION, "folder": str(db.DATA)}


@app.get("/api/progress")
def progress():
    return job


@app.get("/api/molecule/{mol_id}")
def molecule(mol_id: int):
    con = db.connect()
    m = get_mol(con, mol_id)
    traces = load_traces(con, mol_id)
    p = params_of(con, m)
    shift, fixed = load_shifts(con, m), manual_shifts(con).get(str(mol_id), {})
    subs = {}
    for r in con.execute("SELECT * FROM subtraces WHERE mol=? ORDER BY ch", (mol_id,)):
        subs.setdefault(r["file"], []).append({"ch": r["ch"], "t": np.round(np.frombuffer(r["t"], "<f4").astype(float), 4).tolist(),
                                               "y": np.round(np.frombuffer(r["y"], "<f4").astype(float), 1).tolist()})
    out = []
    for r in con.execute("SELECT r.*, f.name FROM results r JOIN files f ON f.id=r.file WHERE mol=? ORDER BY file", (mol_id,)):
        tr = traces.get(r["file"])
        out.append({"file": r["file"], "name": r["name"], "peaks": json.loads(r["peaks"]), "flags": json.loads(r["flags"]),
                    "status": r["status"], "approved": r["approved"], "subs": subs.get(r["file"], []), "shift": shift[r["file"]], "manual_shift": str(r["file"]) in fixed,
                    "t": np.round(tr[0], 4).tolist() if tr else [], "y": np.round(tr[1], 1).tolist() if tr else []})
    views = view_settings(con)
    place = {f["id"]: i for i, f in enumerate(list_files(con))}
    out.sort(key=lambda f: place[f["file"]])
    con.close()
    return {"id": m["id"], "name": m["name"], "q1": m["q1"], "q3": m["q3"], "rt": m["rt"], "subs": json.loads(m["subs"]),
            "slots": json.loads(m["slots"]), "range": search_range(m, p), "view": views.get(str(mol_id), views.get("0")), "view_own": str(mol_id) in views, "files": out}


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
    on, use = any(shift.values()), bool(curves_for(con, mol_id))
    con.close()
    return {"name": m["name"], "correct": on, "rt_on": use, "rt": m["rt"], "slots": slots, "main": main, "subs": json.loads(m["subs"]), "limit": p["flag_rt"], "files": out}


@app.get("/api/rtmap")
def rtmap():
    """全分子×全サンプルの、共通RTからのずれ（RT一覧の画面用）。ピークがなければ null"""
    con = db.connect()
    files = list_files(con)
    peaks = {(r["mol"], r["file"]): json.loads(r["peaks"]) for r in con.execute("SELECT mol, file, peaks FROM results")}
    mols, curves, out, fixed = [], rt_curves(con), rejected(con), manual_shifts(con)
    exceptions = rt_exceptions(con)
    for m in con.execute("SELECT * FROM molecules ORDER BY id"):
        if m["id"] in out:
            continue
        slots = json.loads(m["slots"])
        main = next((i for i, s in enumerate(slots, 1) if s["main"]), 1)
        base = slots[main - 1]["rt"] if slots else m["rt"]       # 共通RTがなければ登録RTを基準にする
        one = fixed.get(str(m["id"]), {})
        use = curves_for(con, m["id"], curves, exceptions) if curves else None
        s = {f["id"]: one.get(str(f["id"]), align.shift_at(use, f["id"], m["rt"])) for f in files}
        rts = [next((q["rt"] for q in peaks.get((m["id"], f["id"]), []) if q["slot"] == main), None) for f in files]
        mols.append({"id": m["id"], "name": m["name"], "rt": base, "registered": m["rt"], "shift": [None if r is None else round(r - base, 4) for r in rts],
                     "rest": [None if r is None else round(r - base - s[f["id"]], 4) for f, r in zip(files, rts)]})
    limit = common_params(con)["flag_rt"]
    con.close()
    anchors = curves["anchors"] if curves else {}
    return {"files": [{"id": f["id"], "name": f["name"], "anchors": anchors.get(str(f["id"]), 0), "corrected": bool(curves) and str(f["id"]) in curves["files"]} for f in files],
            "molecules": mols, "limit": limit, "correct": bool(curves and curves["on"]), "shifted": bool(curves or fixed), "need": align.MIN_ANCHORS}


# ---------- 分子リスト ----------
def originals(con):
    """読み込んだときの登録RTとメイン。変更した分子だけを {番号: {"rt", "main"}} で持つ"""
    row = con.execute("SELECT value FROM settings WHERE key='original_list'").fetchone()
    return json.loads(row[0]) if row else {}


@app.get("/api/molecules")
def molecule_list():
    con = db.connect()
    first, no_use = originals(con), rejected(con)
    found = dict(con.execute("SELECT mol, SUM(peaks!='[]') FROM results GROUP BY mol").fetchall())
    fixed = dict(con.execute("SELECT mol, SUM(status!='auto' OR approved=1) FROM results GROUP BY mol").fetchall())
    out = []
    for m in con.execute("SELECT * FROM molecules ORDER BY id"):
        now = {"rt": m["rt"], "main": [m["q1"], m["q3"]]}
        slots = json.loads(m["slots"])
        out.append({"id": m["id"], "name": m["name"], "rt": m["rt"], "main": now["main"], "subs": json.loads(m["subs"]),
                    "common": next((s["rt"] for s in slots if s["main"]), None), "found": found.get(m["id"], 0), "fixed": fixed.get(m["id"], 0),
                    "original": first.get(str(m["id"]), now), "changed": str(m["id"]) in first, "rejected": m["id"] in no_use})
    con.close()
    return {"molecules": out}


# ---------- クロマト表示設定 ----------
def view_settings(con):
    """縦軸・横軸の設定 {分子の番号: 設定}。"0" は全分子の設定。見え方だけに使い、計算には使わない"""
    row = con.execute("SELECT value FROM settings WHERE key='view'").fetchone()
    return json.loads(row[0]) if row else {}


class ViewIn(BaseModel):
    y: int                       # 縦軸 0：全サンプルでそろえる　1：サンプルごと　2：上限 ymax を決める
    x: int                       # 横軸 0：標準　1：全時間　2：a〜b 分　3：RT ± w 分
    ymax: float | None = None
    a: float | None = None
    b: float | None = None
    w: float | None = None


class ViewSet(BaseModel):
    mol: int | None = None       # None なら全分子
    view: ViewIn | None = None   # None なら標準に戻す


@app.post("/api/view")
def set_view(b: ViewSet):
    """縦軸・横軸の設定を保存する。全分子に決めると、分子ごとの設定は消す"""
    check_idle()
    v = b.view
    if v:
        if v.y not in (0, 1, 2) or v.x not in (0, 1, 2, 3):
            raise HTTPException(400, "表示設定が正しくありません")
        if v.y == 2 and not (v.ymax or 0) > 0:
            raise HTTPException(400, "縦軸の上限は、0より大きい数にしてください")
        if v.x == 2 and (v.a is None or v.b is None or not v.a < v.b):
            raise HTTPException(400, "横軸は、開始より終了を大きくしてください")
        if v.x == 3 and not (v.w or 0) > 0:
            raise HTTPException(400, "横軸の幅は、0より大きい数にしてください")
        if v.x == 2 and b.mol is None:
            raise HTTPException(400, "分子によってRTが違うので、開始〜終了は全分子には使えません。「RT ± 分」を選んでください")
    keep = {"y": True, "x": True, "ymax": v and v.y == 2, "a": v and v.x == 2, "b": v and v.x == 2, "w": v and v.x == 3}
    one = {k: getattr(v, k) for k, use in keep.items() if use} if v else None
    with lock:
        con = db.connect()
        try:
            if b.mol is not None and not con.execute("SELECT 1 FROM molecules WHERE id=?", (b.mol,)).fetchone():
                raise HTTPException(400, "分子が見つかりません")
            now = {} if b.mol is None else view_settings(con)
            now.pop(str(b.mol or 0), None)
            if one:
                now[str(b.mol or 0)] = one
            con.execute("INSERT OR REPLACE INTO settings VALUES('view',?)", (dumps(now),))
            con.commit()
        finally:
            con.close()
    return {"ok": True}


class Reject(BaseModel):
    mols: list[int]
    on: bool


@app.post("/api/reject")
def set_rejected(b: Reject):
    """分子を不採用にする、または採用に戻す。波形と結果は消さない"""
    check_idle()
    with lock:
        con = db.connect()
        try:
            if not set(b.mols) <= {r[0] for r in con.execute("SELECT id FROM molecules")}:
                raise HTTPException(400, "分子が見つかりません")
            now = rejected(con) | set(b.mols) if b.on else rejected(con) - set(b.mols)
            con.execute("INSERT OR REPLACE INTO settings VALUES('rejected',?)", (dumps(sorted(now)),))
            con.commit()
        finally:
            con.close()
    return {"ok": True}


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
        logging.exception("処理が止まりました")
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
    mol: int | None = None       # None なら全分子


def correct_one_job(on, mol_id):
    """1分子だけ、RT補正を使うかを切り替える。ずれの見積もりがまだなければ、全分子のピークから作る"""
    con = None
    try:
        with lock:
            con = db.connect()
            mol = get_mol(con, mol_id)
            files = [r[0] for r in con.execute("SELECT id FROM files ORDER BY id")]
            if not rt_curves(con):
                con.execute("INSERT INTO settings VALUES('rt_correct',?)", (dumps({"on": 0, "grid": [], "files": {}, "anchors": {}}),))
                if on:
                    measure_shifts(con, con.execute("SELECT * FROM molecules ORDER BY id").fetchall(), files)
            all_on, now = rt_curves(con)["on"], rt_exceptions(con)
            now.pop(str(mol_id), None)
            if on != bool(all_on):
                now[str(mol_id)] = int(on)
            con.execute("INSERT OR REPLACE INTO settings VALUES('rt_mols',?)", (dumps(now),))
            if not all_on and not now:
                con.execute("DELETE FROM settings WHERE key='rt_correct'")
            job.update(text="ピークを検出中", done=0, total=1)
            run_molecule(con, mol, files, True)
            con.commit()
    except Exception as ex:
        logging.exception("処理が止まりました")
        job["error"] = str(ex)
    finally:
        if con:
            con.close()
        job["running"] = False


def correct_job(on):
    con = None
    try:
        with lock:
            con = db.connect()
            con.execute("DELETE FROM settings WHERE key IN ('rt_correct', 'rt_mols')")
            if on:
                con.execute("INSERT INTO settings VALUES('rt_correct',?)", (dumps({"on": 1, "grid": [], "files": {}, "anchors": {}}),))
            run_all(con)
            con.commit()
    except Exception as ex:
        logging.exception("処理が止まりました")
        job["error"] = str(ex)
    finally:
        if con:
            con.close()
        job["running"] = False


@app.post("/api/rtcorrect")
def set_correct(b: Correct):
    """RT補正のオン・オフを切り替えて検出し直す。mol があれば、その分子だけ。人が修正・承認した結果は変えない"""
    check_idle()
    if b.mol is not None:
        con = db.connect()
        try:
            get_mol(con, b.mol)
        finally:
            con.close()
        return start(correct_one_job, b.on, b.mol)
    return start(correct_job, b.on)


class Order(BaseModel):
    files: list[int]
    types: dict[int, str] | None = None      # {ファイル: 種類}。なければ、今の種類のまま


@app.post("/api/order")
def set_order(o: Order):
    """サンプルの順番と種類を保存する"""
    check_idle()
    with lock:
        con = db.connect()
        try:
            if sorted(o.files) != [r[0] for r in con.execute("SELECT id FROM files ORDER BY id")]:
                raise HTTPException(400, "サンプルの数が合いません。画面を開き直してください")
            if o.types is not None:
                if not set(o.types) <= set(o.files) or not set(o.types.values()) <= set(SAMPLE_TYPES):
                    raise HTTPException(400, "サンプルの種類が正しくありません")
                now = {**file_types(con), **o.types}
                con.execute("INSERT OR REPLACE INTO settings VALUES('file_types',?)", (dumps({str(f): SAMPLE_TYPES.index(k) for f, k in now.items()}),))
            con.execute("INSERT OR REPLACE INTO settings VALUES('file_order',?)", (dumps(o.files),))
            con.commit()
        finally:
            con.close()
    return {"ok": True}


@app.get("/api/overview/{file_id}")
def overview(file_id: int):
    """1ファイルの全分子を1画面に出すためのデータ（ピークの周辺だけ）"""
    con = db.connect()
    out, no_use = [], rejected(con)
    for r in con.execute("SELECT m.id, m.name, m.rt, r.peaks, r.flags, r.approved, r.status, t.t, t.y FROM molecules m"
                         " JOIN results r ON r.mol=m.id AND r.file=? JOIN traces t ON t.mol=m.id AND t.file=r.file", (file_id,)):
        ps = json.loads(r["peaks"])
        if not ps or r["id"] in no_use:
            continue
        t, y = np.frombuffer(r["t"], "<f4"), np.frombuffer(r["y"], "<f4")
        a, b = np.searchsorted(t, [ps[0]["start"] - 0.02, ps[-1]["end"] + 0.02])
        out.append({"id": r["id"], "name": r["name"], "peaks": ps, "flag": r["flags"] != "[]" and not r["approved"], "edited": r["status"] != "auto",
                    "t": np.round(t[a:b].astype(float), 4).tolist(), "y": np.round(y[a:b].astype(float), 1).tolist()})
    con.close()
    return out


# ---------- 修正 ----------
class Edit(BaseModel):
    mol: int
    file: int
    action: str              # redetect / exact / none / auto / approve / shift（start に、正しいピークの時間を入れる）
    start: float = 0
    end: float = 0
    user: str = ""
    all_files: bool = False  # True なら、同じ幅で全ファイルをやり直す（redetect / exact だけ）


ACTIONS = {"shift": "RTのずれを修正", "redetect": "幅の中を再検出", "exact": "幅のまま積分", "none": "ピークなし", "auto": "自動検出に戻す", "approve": "承認"}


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
            elif e.action == "shift":
                tr = load_traces(con, e.mol).get(e.file)
                if not tr:
                    raise HTTPException(400, "このファイルには波形がありません")
                p = params_of(con, mol)
                q = pk.pick_at(*tr, p, e.start, p["common_tol"])
                if not q:
                    raise HTTPException(422, "指した所の近くにピークが見つかりません。頂点の近くをクリックしてください")
                slots = json.loads(mol["slots"])
                k = next((i for i, s in enumerate(slots) if s["main"]), None)
                # ずれは、取ったピークの頂点と共通RT（なければ登録RT）の差にする
                moved_by = round(q["rt"] - (mol["rt"] if k is None else slots[k]["rt"]), 5)
                old_shift = manual_shifts(con).get(str(e.mol), {}).get(str(e.file))
                set_manual_shift(con, e.mol, e.file, moved_by)
                new.update(peaks=[{**q, "slot": (k or 0) + 1, "version": VERSION}], status="manual")
            elif e.action == "none":
                new.update(peaks=[], status="none")
            elif e.action == "auto":
                new.update(peaks=json.loads(row["auto"]), status="auto", approved=0)
                old_shift = manual_shifts(con).get(str(e.mol), {}).get(str(e.file))
                set_manual_shift(con, e.mol, e.file, None)
            detail = f"（{moved_by:+.3f}分）" if e.action == "shift" else f"（{min(e.start, e.end):.3f}–{max(e.start, e.end):.3f}分）" if e.action in ("redetect", "exact") else ""
            # ずれの修正が変わる操作では、前のずれも残し、「元に戻す」で一緒に戻す
            add_history(con, e.user, e.mol, e.file, ACTIONS[e.action] + detail, before, {**new, "old_shift": old_shift} if e.action in ("shift", "auto") else new)
            save(con, mol, {e.file: new})
            con.commit()
        finally:
            con.close()
    return {"ok": True}


class Reset(BaseModel):
    mol: int
    user: str = ""


@app.post("/api/reset")
def reset_molecule(b: Reset):
    """1分子の修正を全部、自動検出に戻す。自動のまま承認した結果と、他の分子は変えない"""
    check_idle()
    with lock:
        con = db.connect()
        try:
            mol = get_mol(con, b.mol)
            query = "SELECT * FROM results WHERE mol=? AND status!='auto' ORDER BY file"
            rows = con.execute(query, (b.mol,)).fetchall()
            if not rows:
                raise HTTPException(400, "この分子に、修正した波形はありません")
            before = {r["file"]: snapshot(r) for r in rows}
            fixed = manual_shifts(con).get(str(b.mol), {})
            for f in before:
                set_manual_shift(con, b.mol, f, None)
            con.executemany("UPDATE results SET peaks=auto, status='auto', approved=0 WHERE mol=? AND file=?", [(b.mol, f) for f in before])
            # 全ファイルの修正で変わった共通RTも、自動の値に決め直す
            run_molecule(con, mol, [r[0] for r in con.execute("SELECT id FROM files ORDER BY id")], True)
            after = {r["file"]: snapshot(r) for r in con.execute("SELECT * FROM results WHERE mol=?", (b.mol,))}
            batch = con.execute("SELECT COALESCE(MAX(id),0)+1 FROM edits").fetchone()[0]
            for f in before:
                add_history(con, b.user, b.mol, f, "修正をリセット", before[f], {**after[f], "batch": batch, "old_slots": json.loads(mol["slots"]), "old_shift": fixed.get(str(f))})
            con.commit()
        finally:
            con.close()
    return {"changed": len(before)}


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
            for q in rows:
                was = json.loads(q["after"])
                if "old_shift" in was:
                    set_manual_shift(con, q["mol"], q["file"], was["old_shift"])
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


def check_params(values):
    """範囲外の値があれば知らせる。点数や本数は整数にそろえる"""
    for k, v in values.items():
        if k not in LIMITS or not LIMITS[k][0] <= v <= LIMITS[k][1]:
            raise HTTPException(400, f"値が範囲外です: {k}")
    return {k: int(v) if k in ("max_peaks", "smooth_points") else v for k, v in values.items()}


def saved_params():
    """このPCに保存したパラメーターのデフォルト。保存していないか、設定ファイルが壊れていれば空"""
    try:
        return check_params(read_config()["params"])
    except (HTTPException, AttributeError, TypeError):
        return {}


@app.get("/api/params")
def get_params(mol: int | None = None):
    con = db.connect()
    p = params_of(con, get_mol(con, mol)) if mol else common_params(con)
    con.close()
    return {"values": p, "defaults": {**pk.DEFAULT_PARAMS, **saved_params()}, "saved": bool(saved_params()), "limits": LIMITS}


class DefaultParams(BaseModel):
    values: dict[str, float]     # 空なら、最初のデフォルトに戻す


@app.post("/api/params/default")
def set_default_params(b: DefaultParams):
    """パラメーターのデフォルトを保存する。次に新しく読み込むデータから使い、今のデータは変えない"""
    write_config(params=check_params(b.values))
    return {"ok": True}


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
        logging.exception("処理が止まりました")
        job["error"] = str(ex)
    finally:
        if con:
            con.close()
        job["running"] = False


@app.post("/api/params")
def set_params(b: ParamsIn):
    check_idle()
    values = check_params(b.values)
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
    return Response(csv_data(kind), media_type="text/csv", headers={"Content-Disposition": f'attachment; filename="{kind}.csv"'})


@app.post("/api/export/{kind}/save")
def export_to_folder(kind: str):
    """CSVを、選んだフォルダに保存する。同じ名前があれば番号を付け、前のファイルは消さない"""
    data, folder = csv_data(kind), target_folder()
    con = db.connect()
    row = con.execute("SELECT value FROM settings WHERE key='project'").fetchone()
    con.close()
    title = safe_name(json.loads(row[0]).get("name") or "MRM") if row else "MRM"
    base = f"{title}_{kind}_{datetime.datetime.now():%Y%m%d_%H%M}"
    path, n = folder / f"{base}.csv", 2
    while path.exists():
        path, n = folder / f"{base}_{n}.csv", n + 1
    write_into(path, lambda tmp: pathlib.Path(tmp).write_bytes(data))
    return {"path": str(path)}


def csv_data(kind):
    if kind not in ("areas", "ratios", "peaks", "history", "params", "molecules"):
        raise HTTPException(404, "その出力はありません")
    con = db.connect()
    files = list_files(con)
    mols = con.execute("SELECT * FROM molecules ORDER BY id").fetchall()
    res = {(r["mol"], r["file"]): r for r in con.execute("SELECT * FROM results")}
    peaks = {k: {q["slot"]: q for q in json.loads(r["peaks"])} for k, r in res.items()}
    main = {m["id"]: next((i for i, s in enumerate(json.loads(m["slots"]), 1) if s["main"]), 1) for m in mols}
    slots = {m["id"]: sorted({s for f in files for s in peaks.get((m["id"], f["id"]), {})}) for m in mols}
    by_name = {m["name"]: m["id"] for m in mols}
    no_use, kinds = rejected(con), file_types(con)
    rows = []
    if kind in ("areas", "ratios"):
        # 不採用の分子は列に出さない。内部標準としての割り算には使う
        cols = [(m, s) for m in mols if m["id"] not in no_use for s in slots[m["id"]]]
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
        rows.append("file molecule peak rt_min start_min end_min area_intensity_sec height sn fwhm_min gaussian_fit app_version status approved flags rejected sample_type".split())
        for m in mols:
            for f in files:
                r = res.get((m["id"], f["id"]))
                if not r:
                    continue
                tail = [r["status"], r["approved"], " / ".join(json.loads(r["flags"])), "yes" if m["id"] in no_use else "", kinds[f["id"]]]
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
        on = "on" if (rt_curves(con) or {}).get("on") else "off"
        for name, p in [("(all)", common_params(con))] + [(m["name"], params_of(con, m)) for m in mols if m["params"]]:
            rows.append([VERSION, name, *[p[k] for k in pk.DEFAULT_PARAMS], on])
    elif kind == "molecules":
        first = originals(con)
        rows.append("name q1 q3 rt is_name common_rt changed original_q1 original_q3 original_rt sub_channels rejected rt_correction".split())
        for m in mols:
            o = first.get(str(m["id"]), {"rt": m["rt"], "main": [m["q1"], m["q3"]]})
            common = next((round(s["rt"], 4) for s in json.loads(m["slots"]) if s["main"]), "")
            rows.append([m["name"], m["q1"], m["q3"], m["rt"], m["is_name"], common, "yes" if str(m["id"]) in first else "", *o["main"], o["rt"],
                         " / ".join(f"{a}>{b}" for a, b in json.loads(m["subs"])), "yes" if m["id"] in no_use else "", "on" if curves_for(con, m["id"]) else "off"])
    con.close()
    buf = io.StringIO()
    csv.writer(buf).writerows([[safe(x) for x in r] for r in rows])
    return buf.getvalue().encode("utf-8-sig")


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")


app.mount("/static", StaticFiles(directory=STATIC), name="static")
