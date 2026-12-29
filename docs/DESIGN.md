# 設計図：MRM Reader

対象の版：0.23.0。使い方は [README.md](../README.md)、開発の決まりは [CLAUDE.md](../CLAUDE.md) を参照。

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
| `app/align.py` | RT補正。サンプルごとのずれの曲線を作る。NumPyだけで計算する |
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
- 1分子の計算が失敗しても止めず、その分子を「ピークなし」にして残りを続ける。終わりに分子名を画面に出し、詳しい内容を `app.log` に残す
- 新しく読み込むと、前の `project.db` は `old` フォルダに移す（消さない）

## 4. ピークの計算

### 4.1 検出（`detect`、`detect_auto`）
1. ガウス関数の重みで平滑化し、山の頂点を探す。平滑化は検出だけに使い、面積には使わない
2. 谷が浅い山どうしは1本にまとめ、谷が深ければ2本に分ける
3. S/N比が基準より低い山を除く
4. ピークの外側でベースラインを測り、両端を決める。端は「頂点の1%」と「平滑化後のノイズの2.0倍」の高い方
5. **元の波形**からベースラインを引き、台形法で積分する（単位は強度×秒）

自動検出（`detect_auto`）は、登録RTの前後だけを探し、ベースラインと両端は波形全体から決める。

### 4.2 共通RT（`find_common`）
全ファイルの候補から、次の4つを掛けた点数が最も高いRTを選ぶ：見つかったファイルの割合、登録RTへの近さ、ガウス形状との一致度、RTのそろい具合。取るのは1分子につき1本で、条件を満たすのに選ばなかった候補はRTだけを残す（`others`）。

確認チャネルがある分子では、確認チャネルにも同じRT（±0.05分）にピークがある候補だけを残す（`channel_peaks`、`channel_match`）。確認チャネルが弱くて見えないはずのときは「判断できない」とし、除かない。どの候補も合わなければ、メインだけで決める。

### 4.2.1 RT補正（`align.py`、初期値はオフ）
1. 許す幅を±0.30分に広げて、全分子のピークを探す
2. S/N比15以上で、他の候補や肩がなく、半数以上のサンプルに出る分子のピークを目印にする
3. サンプルごとに、目印のずれ（RT − 共通RT）へ、外れ値に強いなめらかな曲線を引く。基準は全サンプルの真ん中
4. ずれを直した位置で、幅を±0.15分に狭めてもう一度見積もる
5. 最後に、ずれを直した位置で、普段の幅で検出する

直すのは探す位置だけで、波形の強度、面積、保存するRTは変えない。目印が10個未満のサンプルは補正しない。曲線は `settings` の `rt_correct` に入れる。分子ごとにも切り替えられ、全体の設定と違う分子を `rt_mols` に持つ。1分子だけで使うときも、ずれは全分子のピークから見積もる。

### 4.3 肩の分離（`find_shoulder`、`split_peak`、`split_shoulders`）
1. 波形の曲がり方（2次微分）で、頂点のない肩を探す
2. 肩があれば、同じ幅のガウス曲線2本を当てはめる
3. 登録RTに近い方を取り、**実際の波形から相手側のガウス曲線を引いて**積分する
4. 2割以上のファイルで見つかれば、全ファイルを同じ間隔の2本として分ける
5. 曲線が合わなければ縦に区切り、「肩を縦に区切り」と印を付ける
6. 全ファイルを同じ位置で分けるとき、ピークが肩の位置より手前で終わっているファイルでは、その位置にある別のピークを取る。なければピークなしとする

![Vertical split and two Gaussians](gauss_split.png)

上が縦に区切った場合、下がガウス曲線2本で分けた場合（人工データ）。

### 4.4 人による再検出（`redetect`、`integrate_exact`）

| 操作 | 取るピーク | ベースライン | 積分する範囲 |
|---|---|---|---|
| 幅の中を再検出 | 選んだ幅の中 | 波形全体から決める | 選んだ幅の中（肩のあるピークは、ピーク全体） |
| RTのずれを直す（拡大画面） | クリックした所にいちばん近い頂点 | 波形全体から決める | ピーク全体 |
| 幅のまま積分 | 選んだ幅を1本とみなす | 両端を結ぶ直線 | 選んだ幅 |

「全ファイル」を選ぶと、共通RTも選んだ幅の中で決め直す。結果は承認済みにしない。

### 4.5 要確認の印（`make_flags`）
波形なし、ピークなし、ピーク数の違い、RTのずれ、確認とRT不一致、低S/N、形状、幅、重なり、頭打ち、肩を分離、肩を縦に区切り。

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
- 保存先フォルダは、データではなくこのPCの設定なので `config.json` に入れる。保存は仮のファイルに書き終えてから名前を変えるので、途中で止まっても前のファイルは壊れない
- パラメーターのデフォルトも `config.json` に入れる。新しく読み込むときに `settings` の `params` へ写し、その後はデータの中の値を使う
- `.mrm` は `project.db` の写し。開くときは、表の形、数の列に数だけが入っているか、余計なトリガーがないかを確かめ、違えば開かない
- 1つの波形ごとに直したRTのずれは `settings` の `rt_manual` に入れ、RT補正の曲線より優先する。自動検出には使わない（いつでも自動の結果に戻せるようにするため）
- クロマト表示設定は `settings` の `view` に分子の番号ごとに入れ、全分子の設定は番号 0 に入れる。見え方だけに使う
- 不採用の分子は `settings` の `rejected` に番号で持つ。波形と結果は消さず、面積表、面積比、要確認の数、RT一覧、全分子表示から外す。内部標準なら、面積比の割り算には使い続ける
- 分子リストで変えた分子は、読み込んだときの値を `settings` の `original_list` に残す。メインを変えると、`traces` と `subtraces` の波形を入れ替える。前のメインでの修正は「元に戻す」の対象から外す（面積が混ざらないようにするため）
- サンプルの順番は `settings` の `file_order` に、ファイルの番号の並びとして入れる。種類（Blank、Standard、QC、Sample、Others）は `file_types` に番号で入れ、付けていないものは Sample とみなす。種類は表示とピーク詳細のCSVだけに使い、計算には使わない

## 6. 画面とのやりとり（API）

| 窓口 | 役割 |
|---|---|
| `POST /api/import`、`POST /api/demo` | 波形と分子リスト、または練習用データを読み込む |
| `GET /api/project/save` | 今の作業を1つのファイル（.mrm）にして渡す |
| `POST /api/project/save`、`POST /api/export/{kind}/save` | 作業ファイル、CSVを、選んだ保存先フォルダに書く |
| `GET /api/folders`、`POST /api/savefolder` | 保存先フォルダを選ぶ（フォルダの名前だけを返す） |
| `POST /api/project/open` | 保存したファイルを確かめて開く。今の作業は `old` に移す |
| `GET /api/progress` | 進み具合 |
| `GET /api/state` | ファイルと分子の一覧、要確認の数 |
| `GET /api/molecule/{id}` | 1分子の全ファイルの波形と結果 |
| `GET /api/overview/{file}` | 1ファイルの全分子のピーク |
| `GET /api/rtcheck/{id}` | 1分子の、全サンプルのRTと面積（RT確認の画面用） |
| `GET /api/rtmap` | 全分子×全サンプルの、共通RTからのずれ（RT一覧の画面用） |
| `GET /api/molecules`、`POST /api/molecules` | 分子リスト。登録RTとメインを変え、変えた分子だけ検出し直す |
| `POST /api/rtcorrect` | RT補正のオン・オフを、全分子または1分子だけ切り替えて検出し直す |
| `POST /api/view` | クロマト表示設定（縦軸・横軸）を、1分子または全分子に保存する |
| `POST /api/reject` | 分子を不採用にする、採用に戻す |
| `POST /api/order` | サンプルの順番と種類を保存する |
| `POST /api/edit` | 再検出、幅のまま積分、ピークなし、自動検出に戻す、承認。`all_files` で全ファイルに適用 |
| `POST /api/reset` | 1分子の修正を全部、自動検出に戻す |
| `POST /api/undo` | 直前の修正を戻す |
| `GET /api/params`、`POST /api/params` | パラメーターの確認と変更 |
| `POST /api/params/default` | パラメーターのデフォルトを保存する。空の値を送ると、最初のデフォルトに戻る |
| `GET /api/export/{kind}.csv` | `areas`、`ratios`、`peaks`、`history`、`params`、`molecules` |

他のWebサイトからデータを読み書きされないよう、このPC（localhost）以外の宛先名での要求と、送信元が違う書き込みは断る。単体ソフトと付属のDocker設定では、自分のPCの中からだけ開ける。ログイン機能はないので、ネットワークに公開しない。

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
- 谷のある2本の重なりは谷で縦に区切る。左右対称なら小さい方のずれは平均約1%だが、裾を引く2本が近いと、後ろが数%多く出る
- 肩の間隔が半値幅の約0.9倍以下だと見つからず、1本のまま面積が大きく出て、印も付かない
- 重なった2本の幅が違うと、合ったように見えても面積が10%以上ずれることがある
- numpress圧縮のmzMLは読めない
- データベースの表を変えるときの、移行の仕組みはない

## 9. 使っている部品

FastAPI、Uvicorn、python-multipart、NumPy。Windowsの単体ソフトでは、さらに pywebview、pythonnet、PyInstaller。版は `requirements-windows.txt` に固定している。
