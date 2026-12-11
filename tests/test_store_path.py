"""同梱の pydtcpip が、鍵を元の pydtcpip(typer.get_app_dir)と同じ場所に置くかを確かめる。

録画便のアプリ向けに typer を使わない形へ直してあるので、その直しで場所が変わっていないかを見張る。
Windows: %APPDATA%\\pydtcpip(m2ts-encoder のプラグイン・PC受信ソフトと共通) / macOS: ~/Library/Application Support/pydtcpip
"""
import importlib.util, os, sys, types
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
STORE = REPO / "app" / "src" / "main" / "python" / "pydtcpip" / "store.py"

# store.py が読みこむものだけ、空の代わりを用意する(ほかのライブラリが無くても調べられるように)
def stub(name, **attrs):
    module = types.ModuleType(name); module.__dict__.update(attrs); sys.modules[name] = module; return module
stub("pydantic_settings", BaseSettings=object, SettingsConfigDict=lambda **k: k)
stub("pydtcpip", __path__=[]); stub("pydtcpip.dtcp", __path__=[])
stub("pydtcpip.dtcp.crypto", DeviceCredentials=object); stub("pydtcpip.dtcp.srm", SRM=object)
stub("pydtcpip.errors", PyDTCPIPError=Exception)
spec = importlib.util.spec_from_file_location("pydtcpip.store", STORE); store = importlib.util.module_from_spec(spec)
try:
    spec.loader.exec_module(store)
except Exception as ex:   # 代わりが足りないときは、何が足りないかを出して失敗にする
    print("FAIL store.py could not be loaded:", type(ex).__name__, ex); sys.exit(1)

ok = True
def check(label, cond, extra=""):
    global ok; ok &= bool(cond); print(("PASS " if cond else "FAIL ") + label, "" if cond else extra)

real_platform, real_appdata = sys.platform, os.environ.get("APPDATA")
try:
    sys.platform = "win32"; os.environ["APPDATA"] = r"C:\Users\someone\AppData\Roaming"
    win = str(store.DeviceStore().data_dir).replace("\\", "/")
    sys.platform = "darwin"
    mac = store.DeviceStore().data_dir
finally:
    sys.platform = real_platform
    if real_appdata is None: os.environ.pop("APPDATA", None)
    else: os.environ["APPDATA"] = real_appdata
check("Windows: keys in %APPDATA%\\pydtcpip (same as the original pydtcpip)", win == "C:/Users/someone/AppData/Roaming/pydtcpip", win)
check("macOS: keys in ~/Library/Application Support/pydtcpip", mac == Path.home() / "Library" / "Application Support" / "pydtcpip", mac)
check("an explicit folder is used as given (the app passes its own)", store.DeviceStore(Path("/x/y")).data_dir == Path("/x/y"))
print("ALL PASS" if ok else "SOME FAILED"); sys.exit(0 if ok else 1)
