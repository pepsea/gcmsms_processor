"""SQLiteへの保存。1つのファイル（data/project.db）に全部入る"""
import sqlite3, pathlib, os

DATA = pathlib.Path(os.environ.get("MRM_DATA", pathlib.Path(__file__).parents[1] / "data"))
DB = DATA / "project.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS files(id INTEGER PRIMARY KEY, name TEXT, error TEXT);
CREATE TABLE IF NOT EXISTS molecules(id INTEGER PRIMARY KEY, name TEXT, q1 REAL, q3 REAL, rt REAL,
    is_name TEXT, lo REAL, hi REAL, params TEXT, slots TEXT DEFAULT '[]', subs TEXT DEFAULT '[]');
CREATE TABLE IF NOT EXISTS traces(mol INTEGER, file INTEGER, t BLOB, y BLOB, PRIMARY KEY(mol, file));
-- 確認チャネルの波形（表示だけに使い、面積は出さない）
CREATE TABLE IF NOT EXISTS subtraces(mol INTEGER, file INTEGER, ch INTEGER, t BLOB, y BLOB, PRIMARY KEY(mol, file, ch));
-- auto: 自動検出の結果（人の修正では変わらない）  peaks: 現在の結果
CREATE TABLE IF NOT EXISTS results(mol INTEGER, file INTEGER, auto TEXT, peaks TEXT, flags TEXT,
    status TEXT, approved INTEGER DEFAULT 0, PRIMARY KEY(mol, file));
CREATE TABLE IF NOT EXISTS edits(id INTEGER PRIMARY KEY, at TEXT, user TEXT, mol INTEGER, file INTEGER,
    action TEXT, before TEXT, after TEXT, undone INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
"""


def connect():
    DATA.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DB, timeout=60)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.executescript(SCHEMA)
    return con
