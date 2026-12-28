# PyInstallerの設定。build_windows.bat から使う
from PyInstaller.utils.hooks import collect_submodules
a = Analysis(["desktop.py"], pathex=["."], datas=[("app/static", "app/static")],
             hiddenimports=collect_submodules("uvicorn") + ["app.main", "clr"],
             excludes=["tkinter", "matplotlib", "PIL", "IPython", "pytest", "setuptools"])
exe = EXE(PYZ(a.pure), a.scripts, exclude_binaries=True, name="MRMPeakEditor", console=False, upx=False, icon="app.ico")
COLLECT(exe, a.binaries, a.datas, upx=False, name="MRMPeakEditor")
