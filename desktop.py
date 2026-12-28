"""単体ソフトとしての入口。内部のサーバーを動かし、専用ウィンドウで画面を開く"""
import logging, os, pathlib, socket, sys, threading, time, webbrowser

NAME = "MRM Reader"
# 結果の保存フォルダ。前の名前のままにして、前の版の結果が見えなくならないようにする
FOLDER = "MRMPeakEditor"


def data_folder():
    """結果の保存場所。ソフトを入れ替えても消えないよう、ユーザー用のフォルダに置く"""
    if os.environ.get("MRM_DATA"):
        return pathlib.Path(os.environ["MRM_DATA"])
    base = os.environ.get("LOCALAPPDATA") or pathlib.Path.home() / ".local" / "share"
    return pathlib.Path(base) / FOLDER


def message(text):
    """OKが押されるまで待つお知らせ"""
    if os.environ.get("MRM_TEST_SECONDS"):           # 自動テスト用：表示せずに待つ
        time.sleep(float(os.environ["MRM_TEST_SECONDS"]))
    elif sys.platform == "win32":
        import ctypes
        ctypes.windll.user32.MessageBoxW(None, text, NAME, 0x40 | 0x10000)
    else:
        input(text + "\n")


def lock_or_none(path):
    """二重起動を防ぐ鍵。すでに別の画面が動いていれば None を返す"""
    f = open(path, "a+")
    try:
        if sys.platform == "win32":
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return f
    except OSError:
        f.close()
        return None


def free_socket():
    """このPCの中だけで使う通信口を用意する。いつもの番号がふさがっていれば空きを使う"""
    for port in (48765, 0):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            s.bind(("127.0.0.1", port))
            return s
        except OSError:
            s.close()
    raise OSError("通信口を用意できません")


def has_window_parts():
    """専用ウィンドウに必要なWindowsの部品（.NET 4.7.2以上とWebView2）があるか調べる。
    ない状態で部品を呼ぶとソフトごと落ちるため、必ず先に確認する"""
    import winreg

    def read(root, path, name):
        try:
            with winreg.OpenKey(root, path) as k:
                return winreg.QueryValueEx(k, name)[0]
        except OSError:
            return None

    net = read(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\NET Framework Setup\NDP\v4\Full", "Release")
    guid = r"Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"
    view = (read(winreg.HKEY_LOCAL_MACHINE, "SOFTWARE\\WOW6432Node\\" + guid, "pv")
            or read(winreg.HKEY_LOCAL_MACHINE, "SOFTWARE\\" + guid, "pv")
            or read(winreg.HKEY_CURRENT_USER, "SOFTWARE\\" + guid, "pv"))
    logging.info(".NET %s / WebView2 %s", net, view)
    return bool(net and net >= 461808 and view and view != "0.0.0.0")


def open_window(url, folder):
    """専用ウィンドウで開く。閉じるまで戻らない。使えない環境なら False を返す"""
    try:
        if sys.platform == "win32" and not has_window_parts():
            logging.warning("WebView2または.NETがないため、ブラウザで開きます")
            return False
        import webview
        webview.settings["ALLOW_DOWNLOADS"] = True       # CSVの保存を許可
        webview.create_window(NAME, url, width=1440, height=900, min_size=(900, 600))
        webview.start(private_mode=False, storage_path=str(folder / "window"))
        return True
    except Exception:
        logging.exception("専用ウィンドウを開けません")
        return False


def main():
    folder = data_folder()
    folder.mkdir(parents=True, exist_ok=True)
    os.environ["MRM_DATA"] = str(folder)
    # 画面のない.exeでは標準出力がないので、記録はファイルに残す
    log = open(folder / "app.log", "w", encoding="utf-8", buffering=1)
    sys.stdout, sys.stderr = sys.stdout or log, sys.stderr or log
    logging.basicConfig(stream=log, level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    key = lock_or_none(folder / "app.lock")
    if key is None:
        message("すでに起動しています。開いている画面をお使いください。")
        return 1

    import uvicorn
    from app import main as web
    from app.version import VERSION
    sock = free_socket()
    url = f"http://127.0.0.1:{sock.getsockname()[1]}"
    server = uvicorn.Server(uvicorn.Config(web.app, log_config=None, access_log=False, timeout_graceful_shutdown=3))
    worker = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    worker.start()
    for _ in range(300):
        if server.started or not worker.is_alive():
            break
        time.sleep(0.1)
    if not server.started:
        raise RuntimeError("内部サーバーを開始できません")
    logging.info("version %s  %s", VERSION, url)

    # 「--browser」を付けて起動すると、専用ウィンドウを使わない
    if "--browser" in sys.argv or not open_window(url, folder):
        if not os.environ.get("MRM_TEST_SECONDS"):
            webbrowser.open(url)
        message("ブラウザで画面を開きました。\n\n作業が終わったら、このOKを押すとソフトが終了します。")
    while web.job["running"]:         # 読み込みの途中で閉じられたら、終わるまで待つ
        time.sleep(0.3)
    server.should_exit = True
    worker.join(10)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as ex:
        logging.exception("起動に失敗しました")
        message(f"起動に失敗しました。\n{ex}\n\n記録：{data_folder() / 'app.log'}")
        sys.exit(1)
