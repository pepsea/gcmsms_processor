# 設計図：MRM ピーク修正アプリ

対象の版：0.7.1。使い方は [README.md](../README.md)、開発の決まりは [CLAUDE.md](../CLAUDE.md) を参照。

## 1. 目的

LC-MS/MSのMRM波形（約500分子×100ファイル）からピークを自動で検出し、人が画面で確認・修正して、面積表を出す。手作業のピーク修正を減らすことが目的。データはPCの外に出さない。

## 2. 全体の構成

1台のPCの中で、画面と計算の両方が動く。外部のサーバーは使わない。

```mermaid
flowchart LR
  subgraph PC["User PC"]
    D["desktop.py<br/>window / single instance"] --> A
    B["Browser screen<br/>app/static"] <-->|"HTTP on localhost"| A["FastAPI<br/>app/main.py"]
    A --> P["Peak calculation<br/>app/peaks.py"]
    A --> Z["mzML reader<br/>app/mzml.py"]
    A <--> S[("SQLite<br/>project.db")]
  end
```

| ファイル | 役割 |
|---|---|
| `app/peaks.py` | ピーク検出、共通RT、肩の分離、面積、要確認の判定。NumPyだけで計算し、画面やデータベースには触れない |
| `app/main.py` | 読み込み、修正、履歴、CSV出力の窓口（API） |
| `app/mzml.py` | mzMLからMRMの波形を読む。Python標準機能とNumPyだけを使う |
| `app/db.py` | SQLiteの表と保存場所 |
| `app/demo.py` | 練習・検証用の人工データ |
| `app/static/` | 画面。外部ライブラリなしのHTML/JavaScript。波形はcanvasに描く |
| `desktop.py` | 単体ソフトの入口。二重起動を防ぎ、専用ウィンドウを開く |
| `mrm.spec`、`build_windows.bat` | Windows用 .exe の作成 |

## 3. 処理の流れ

```mermaid
flowchart TD
  I["mzML files + molecule list (CSV)"] --> M["Match by Q1/Q3 (±0.3) and RT"]
  M --> C["Find peak candidates in each file"]
  C --> R["Choose common RT across files"]
  R --> H{"Shoulder?"}
  H -->|"No"| F["Area from baseline"]
  H -->|"Yes"| G["Split into two Gaussians, take one"]
  G --> F2["Area = wave - other Gaussian"]
  F --> K["Set review flags"]
  F2 --> K
  K --> U["User checks and corrects"]
  U --> E["Export CSV"]
```

- 読み込みと全分子の再計算は裏で動き、画面は `/api/progress` で進み具合を聞く
- 壊れたファイルがあっても止めず、そのファイルだけにエラーを記録する
- 新しく読み込むと、前の `project.db` は `old` フォルダに移す（消さない）

## 4. ピークの計算

### 4.1 検出（`detect`）
1. ガウス関数の重みで平滑化し、山の頂点を探す。平滑化は検出だけに使い、面積には使わない
2. 谷が浅い山どうしは1本にまとめ、谷が深ければ2本に分ける
3. S/N比が基準より低い山を除く
4. ピークの外側でベースラインを測り、両端を決める。端は「頂点の1%」と「平滑化後のノイズの2.0倍」の高い方
5. **元の波形**からベースラインを引き、台形法で積分する（単位は強度×秒）

### 4.2 共通RT（`find_common`）
全ファイルの候補から、次の4つを掛けた点数が最も高いRTを選ぶ：見つかったファイルの割合、登録RTへの近さ、ガウス形状との一致度、RTのそろい具合。

### 4.3 肩の分離（`find_shoulder`、`split_peak`、`split_shoulders`）
1. 波形の曲がり方（2次微分）で、頂点のない肩を探す
2. 肩があれば、同じ幅のガウス曲線2本を当てはめる
3. 登録RTに近い方を取り、**実際の波形から相手側のガウス曲線を引いて**積分する
4. 2割以上のファイルで見つかれば、全ファイルを同じ間隔の2本として分ける
5. 曲線が合わなければ縦に区切り、「肩を縦に区切り」と印を付ける

![Vertical split and two Gaussians](gauss_split.png)

上が縦に区切った場合、下がガウス曲線2本で分けた場合（人工データ）。

### 4.4 人による再検出（`redetect`、`integrate_exact`）

| 操作 | 取るピーク | ベースライン | 積分する範囲 |
|---|---|---|---|
| 幅の中を再検出 | 選んだ幅の中 | 波形全体から決める | 選んだ幅の中（肩のあるピークは、ピーク全体） |
| 幅のまま積分 | 選んだ幅を1本とみなす | 両端を結ぶ直線 | 選んだ幅 |

「全ファイル」を選ぶと、共通RTも選んだ幅の中で決め直す。結果は承認済みにしない。

### 4.5 要確認の印（`make_flags`）
波形なし、ピークなし、ピーク数の違い、RTのずれ、低S/N、形状、幅、重なり、頭打ち、肩を分離、肩を縦に区切り。

## 5. データの持ち方

すべて1つのSQLiteファイル `project.db` に入る。図には主な列だけを示す。

```mermaid
erDiagram
  molecules ||--o{ traces : has
  molecules ||--o{ subtraces : has
  molecules ||--o{ results : has
  files ||--o{ traces : has
  files ||--o{ subtraces : has
  files ||--o{ results : has
  results ||--o{ edits : "history of"
  molecules {
    int id PK
    text name
    real q1
    real q3
    real rt
    text is_name
    text params
    text slots
  }
  files {
    int id PK
    text name
    text error
  }
  traces {
    int mol
    int file
    blob t
    blob y
  }
  subtraces {
    int mol
    int file
    int ch
    blob t
    blob y
  }
  results {
    int mol
    int file
    text auto
    text peaks
    text flags
    text status
    int approved
  }
  edits {
    int id PK
    text at
    text user
    text action
    text before
    text after
    int undone
  }
  settings {
    text key PK
    text value
  }
```

- `results.auto` は自動検出の結果、`results.peaks` は今の結果。人が直しても `auto` は変えない
- `edits` に修正の前後を残す。「元に戻す」も新しい行として残し、行は消さない
- 全ファイルの再検出は、`edits.after` の中に共通の番号（`batch`）と前の共通RTを入れ、1回でまとめて戻す
- ピークごとに、計算したアプリの版を残す

## 6. 画面とのやりとり（API）

| 窓口 | 役割 |
|---|---|
| `POST /api/import`、`POST /api/demo` | 波形と分子リスト、または練習用データを読み込む |
| `GET /api/progress` | 進み具合 |
| `GET /api/state` | ファイルと分子の一覧、要確認の数 |
| `GET /api/molecule/{id}` | 1分子の全ファイルの波形と結果 |
| `GET /api/overview/{file}` | 1ファイルの全分子のピーク |
| `POST /api/edit` | 再検出、幅のまま積分、ピークなし、自動検出に戻す、承認。`all_files` で全ファイルに適用 |
| `POST /api/undo` | 直前の修正を戻す |
| `GET /api/params`、`POST /api/params` | パラメーターの確認と変更 |
| `GET /api/export/{kind}.csv` | `areas`、`ratios`、`peaks`、`history`、`params` |

他のWebサイトからデータを書き換えられないよう、送信元が違う書き込みは断る。単体ソフトと付属のDocker設定では、自分のPCの中からだけ開ける。ログイン機能はないので、ネットワークに公開しない。

## 7. 主な設計の判断

| 判断 | 理由 |
|---|---|
| 質量分析用の既存ライブラリを使わない | 利用者が決めた仕様 |
| 面積はガウス曲線の面積にしない | 裾引きなど、実際の形を反映するため。肩のあるピークで相手側を引くときだけ曲線を使う |
| 端の基準はノイズの2.0倍 | 0.5倍では、S/N比10の面積が平均約4%大きく出た。3.0倍では裾引きが小さく出た |
| 手動のベースラインは波形全体から決める | 幅の中だけで決めると、±3σの幅で約16%小さく出た |
| 2本のガウス曲線は同じ幅にする | 別々の幅にすると、裾引きで大きく外れた |
| 曲線の合い具合で肩の有無を決めない | 肩のない裾引きも2本と判定した |

## 8. 確認できていることと、限界

数値はすべて人工データによる。**実データと本物のWindowsでは未確認。**

- S/N比30で93%、S/N比10で49%が、誤差5%以内
- 谷のある2本の重なりは谷で縦に区切るので、小さい方が平均約5%少なく出る
- 肩の間隔が半値幅の約0.9倍以下だと見つからず、1本のまま面積が大きく出て、印も付かない
- 重なった2本の幅が違うと、合ったように見えても面積が10%以上ずれることがある
- numpress圧縮のmzMLは読めない
- データベースの表を変えるときの、移行の仕組みはない

## 9. 使っている部品

FastAPI、Uvicorn、python-multipart、NumPy。Windowsの単体ソフトでは、さらに pywebview、pythonnet、PyInstaller。版は `requirements-windows.txt` に固定している。
