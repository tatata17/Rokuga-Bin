"""PC受信ソフトと、保存済みファイルの送信(pc_send)のテスト。

実行: python tests/test_pc_send.py  (標準ライブラリだけで動く。失敗があれば終了コード1)
"""
import hashlib, http.client, json, os, shutil, socket, subprocess, sys, threading, time, types
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
import tempfile
WORK = Path(tempfile.mkdtemp(prefix="rokuga-bin-test-"))
# pydtcpip本体は別ライブラリが要るので、送信処理のテストでは空の代役に差し替える
for name, attrs in {"pydtcpip": ["Container", "DLNAClient", "DTCPClient", "Recording"], "pydtcpip.errors": ["DTCPError"],
                    "pydtcpip.events": ["MediaInfoReceived", "TransferProgressed", "TransferStarted"],
                    "pydtcpip.operations": ["ResourceSelectionError", "select_resource"], "pydtcpip.sinks": ["FileSink"],
                    "pydtcpip.store": ["DeviceStore"]}.items():
    m = types.ModuleType(name)
    for a in attrs: setattr(m, a, type(a, (Exception,), {}))
    sys.modules[name] = m
sys.path.insert(0, str(REPO / "app/src/main/python"))
import android_api as api

RECV = WORK / "recv"; RECV.mkdir(); shutil.copy(REPO / "pc_receiver/diga_pc_receiver.pyw", RECV / "r.pyw")
DEST = WORK / "外付けHDD" / "DIGA"; DEST.mkdir(parents=True)
PORT, TOKEN = 18765, "testtoken23"
(RECV / "diga_pc_receiver.json").write_text(json.dumps({"folder": str(DEST), "port": PORT, "token": TOKEN, "listen": "all"}))
DATA = WORK / "data"; SRC = WORK / "src"; SRC.mkdir()
proc = None
def start():
    global proc
    proc = subprocess.Popen([sys.executable, "-I", str(RECV / "r.pyw"), "--nogui"], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    for _ in range(50):
        try: socket.create_connection(("127.0.0.1", PORT), 0.2).close(); return
        except OSError: time.sleep(0.1)
    raise SystemExit("server did not start: " + proc.stderr.read().decode())
def stop():
    proc.terminate(); proc.wait()
def sha(p): return hashlib.sha256(Path(p).read_bytes()).hexdigest()
def mk(name, mb, sidecar=True):
    p = SRC / name; p.write_bytes(os.urandom(mb * 1024 * 1024 + 12345))
    if sidecar: Path(str(p) + ".diga.json").write_text('{"title":"テスト"}', encoding="utf-8")
    return p
def send(p, port=PORT, token=TOKEN): return json.loads(api.pc_send(str(DATA), "127.0.0.1", str(port), token, str(p)))
ok = True
def check(label, cond, extra=""):
    global ok; ok &= bool(cond); print(("PASS " if cond else "FAIL ") + label, extra if not cond else "")

start()
r = json.loads(api.pc_ping(str(DATA), "127.0.0.1", str(PORT), TOKEN)); check("ping", r["ok"] and r["folder_ok"] and r["free"] > 0, r)
r = json.loads(api.pc_ping(str(DATA), "127.0.0.1", str(PORT), "wrong")); check("ping wrong token rejected", not r["ok"] and "合言葉" in r["error"]["message"], r)
r = json.loads(api.pc_ping(str(DATA), "127.0.0.1", "1", TOKEN)); check("ping closed port -> friendly error", not r["ok"] and "Tailscale" in r["error"]["message"], r)

a = mk("番組A_1733395200000.ts", 25)
r = send(a); check("send new file", r["ok"] and not r["already"], r)
check("content identical", sha(a) == sha(DEST / a.name)); check("sidecar arrived", (DEST / (a.name + ".diga.json")).read_text(encoding="utf-8") == '{"title":"テスト"}')
check("no .part left", not list(DEST.glob("*.part")))
check("progress done", json.loads((DATA / "transfer_progress.json").read_text()).get("done") is True)
r = send(a); check("resend -> already", r["ok"] and r["already"], r)
r = send(a, token="wrong"); check("send wrong token", not r["ok"] and "合言葉" in r["error"]["message"], r)

b = mk("resume.ts", 20, sidecar=False)
(DEST / "resume.ts.part").write_bytes(b.read_bytes()[:5 * 1024 * 1024 + 77])
r = send(b); check("resume from existing .part", r["ok"] and sha(b) == sha(DEST / b.name), r)

c = mk("corrupt.ts", 6, sidecar=False)
(DEST / "corrupt.ts.part").write_bytes(b"x" * (3 * 1024 * 1024))
r = send(c); check("corrupt .part detected", not r["ok"] and "一致しません" in r["error"]["message"] and not (DEST / "corrupt.ts").exists() and not (DEST / "corrupt.ts.part").exists(), r)
r = send(c); check("resend after corruption", r["ok"] and sha(c) == sha(DEST / c.name), r)

d = mk("big.ts", 3, sidecar=False); (DEST / "big.ts.part").write_bytes(b"y" * (9 * 1024 * 1024))
r = send(d); check(".part longer than file is reset", r["ok"] and sha(d) == sha(DEST / d.name), r)

e = mk("other.ts", 2, sidecar=False); (DEST / "other.ts").write_bytes(b"different")
r = send(e); check("existing different file not overwritten", not r["ok"] and (DEST / "other.ts").read_bytes() == b"different", r)

# 通信が途中で切れる回線を再現する中継: 最初の接続だけ7MB流したところで切る
def flaky_proxy(listen_port, cut_after):
    srv = socket.socket(); srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1); srv.bind(("127.0.0.1", listen_port)); srv.listen()
    state = {"first": True}
    def pump(src, dst, limit):
        n = 0
        try:
            while True:
                data = src.recv(65536)
                if not data: break
                if limit is not None and n + len(data) > limit:
                    dst.sendall(data[:limit - n]); break
                dst.sendall(data); n += len(data)
        except OSError: pass
        for s in (src, dst):
            try: s.shutdown(socket.SHUT_RDWR)
            except OSError: pass
            try: s.close()
            except OSError: pass
    def loop():
        while True:
            c, _ = srv.accept(); u = socket.create_connection(("127.0.0.1", PORT))
            limit = cut_after if state["first"] else None; state["first"] = False
            threading.Thread(target=pump, args=(c, u, limit), daemon=True).start()
            threading.Thread(target=pump, args=(u, c, None), daemon=True).start()
    threading.Thread(target=loop, daemon=True).start()
flaky_proxy(18766, 7 * 1024 * 1024 + 999)
f = mk("flaky.ts", 18, sidecar=False)
t = time.time(); r = send(f, port=18766); check("connection cut mid-chunk -> auto resume", r["ok"] and sha(f) == sha(DEST / f.name), r); print("   took %.1fs" % (time.time() - t))

# 回線が黙って止まった接続(切断の通知なし)が残っていても、送り直しが進むこと
st = mk("stall.ts", 5, sidecar=False)
z = socket.create_connection(("127.0.0.1", PORT))
z.sendall(("PUT /chunk?name=stall.ts&offset=0 HTTP/1.1\r\nHost: x\r\nX-Diga-Token: %s\r\nContent-Length: 2097152\r\n\r\n" % TOKEN).encode() + st.read_bytes()[:100000])
time.sleep(0.5)
t = time.time(); r = send(st); check("stalled connection does not block resume", r["ok"] and sha(st) == sha(DEST / st.name), r); print("   took %.1fs" % (time.time() - t)); z.close()

# PCが落ちている間に送り始め、途中でPCが復帰する
g = mk("late.ts", 4, sidecar=False); stop()
threading.Timer(4.0, start).start()
r = send(g); check("server down then back -> retried", r["ok"] and sha(g) == sha(DEST / g.name), r)

# 再試行待ちの間に中断
h = mk("cancel.ts", 2, sidecar=False); stop()
threading.Timer(1.0, lambda: (DATA / "cancel.request").write_text("cancel")).start()
t = time.time(); r = send(h); check("cancel while retrying", not r["ok"] and r.get("cancelled") and time.time() - t < 6, r)
check("cancel marker cleared", not (DATA / "cancel.request").exists())
start()

# 外付けHDDが外れている状態
os.rename(DEST, DEST.with_name("DIGA_away"))
r = send(h); check("folder missing -> clear message, nothing written elsewhere", not r["ok"] and "外付けHDD" in r["error"]["message"] and not DEST.exists(), r)
r = json.loads(api.pc_ping(str(DATA), "127.0.0.1", str(PORT), TOKEN)); check("ping reports folder missing", r["ok"] and not r["folder_ok"], r)
os.rename(DEST.with_name("DIGA_away"), DEST)

# フォルダの外へ書こうとする名前は拒否
def raw(method, path, body=b""):
    c = http.client.HTTPConnection("127.0.0.1", PORT, timeout=10); c.request(method, path, body=body, headers={"X-Diga-Token": TOKEN, "Content-Length": str(len(body))})
    resp = c.getresponse(); out = (resp.status, json.loads(resp.read())); c.close(); return out
from urllib.parse import quote
for bad in ["../evil.ts", "..\\evil.ts", "sub/evil.ts", "C:evil.ts", ".hidden", "x.part", "CON.ts", ""]:
    s, p = raw("PUT", "/chunk?name=%s&offset=0" % quote(bad, safe=""), b"data"); check("reject name %r" % bad, s == 400, (s, p))
check("nothing escaped the folder", not (WORK / "外付けHDD" / "evil.ts").exists() and not list(WORK.rglob("evil.ts")))
s, p = raw("GET", "/nope"); check("unknown route 404", s == 404)
c = http.client.HTTPConnection("127.0.0.1", PORT, timeout=10); c.request("GET", "/ping"); check("no token -> 401", c.getresponse().status == 401); c.close()
stop()

# ---- 設定ファイル: 壊れても合言葉が変わらない / 待ち受け範囲 / 同時接続の上限
import importlib.util
from importlib.machinery import SourceFileLoader
loader = SourceFileLoader("receiver_mod", str(REPO / "pc_receiver/diga_pc_receiver.pyw"))
spec = importlib.util.spec_from_loader("receiver_mod", loader); rm = importlib.util.module_from_spec(spec); loader.exec_module(rm)
cfgp = WORK / "cfg" / "c.json"; cfgp.parent.mkdir()
c1 = rm.load_config(cfgp); check("config: token generated and saved", len(c1["token"]) == 10 and cfgp.is_file() and c1["listen"] == "tailscale")
cfgp.write_text("{ broken", encoding="utf-8"); c2 = rm.load_config(cfgp); check("config: corrupted file -> token restored from backup", c2["token"] == c1["token"], (c1, c2))
c2["folder"] = "X"; rm.save_config(c2, cfgp); check("config: saved atomically, no temp left", json.loads(cfgp.read_text(encoding="utf-8"))["folder"] == "X" and not cfgp.with_name("c.json.tmp").exists())
rm.tailscale_address = lambda: ""
srv = rm.ReceiverServer(rm.Receiver({"folder": str(DEST), "port": 18790, "token": "t", "listen": "tailscale"}))
check("listen=tailscale without Tailscale -> does not start", srv.start() is False and srv.httpd is None)
rm.tailscale_address = lambda: "127.0.0.1"
check("listen=tailscale -> binds only that address", srv.start() is True and srv.httpd.server_address[0] == "127.0.0.1")
held = [socket.create_connection(("127.0.0.1", 18790)) for _ in range(rm.MAX_CONNECTIONS)]
time.sleep(0.3); extra = socket.create_connection(("127.0.0.1", 18790)); extra.settimeout(3)
extra.sendall(b"GET /ping HTTP/1.1\r\nHost: x\r\nX-Diga-Token: t\r\nContent-Length: 0\r\n\r\n")
try: refused = extra.recv(100) == b""
except OSError: refused = True
check("connection limit: extra connection is dropped", refused)
for h in held: h.close()
extra.close(); time.sleep(0.5)
c = http.client.HTTPConnection("127.0.0.1", 18790, timeout=5); c.request("GET", "/ping", headers={"X-Diga-Token": "t"}); check("connection limit: works again after others close", c.getresponse().status == 200); c.close()
def bad():
    k = http.client.HTTPConnection("127.0.0.1", 18790, timeout=10); k.request("GET", "/ping", headers={"X-Diga-Token": "no"}); k.getresponse().read(); k.close()
t0 = time.time(); ths = [threading.Thread(target=bad) for _ in range(3)]; [t.start() for t in ths]; [t.join() for t in ths]
check("wrong token: parallel guesses are answered one per second", time.time() - t0 >= 2.8, time.time() - t0)
srv.stop()

# ---- このソフト自身の更新
import io, zipfile
check("version compare", rm.is_newer("v0.6.2", "0.6.1") and rm.is_newer("v0.10.0", "0.9.9") and not rm.is_newer("v0.6.1", "0.6.1") and not rm.is_newer("v0.6.0", "0.6.1") and rm.is_newer("v0.0.1", "dev"))
def fake_fetch(assets, tag="v9.9.9"):
    return lambda url, limit, accept="": json.dumps({"tag_name": tag, "body": "notes", "assets": assets}).encode()
good_assets = [{"name": "Rokuga-Bin-9.9.9.apk", "browser_download_url": "https://x/apk"}, {"name": "Rokuga-Bin-PC.zip", "browser_download_url": "https://x/pc.zip"}, {"name": "diga_pc_receiver.pyw", "browser_download_url": "https://x/pyw"}]
u = rm.find_update(fake_fetch(good_assets), current="0.6.1"); check("update check: newer release found, PC zip chosen by name", u["newer"] and u["tag"] == "v9.9.9" and u["url"] == "https://x/pc.zip", u)
u = rm.find_update(fake_fetch(good_assets, tag="v0.6.1"), current="0.6.1"); check("update check: same version is not offered", not u["newer"])
u = rm.find_update(fake_fetch(good_assets[:1]), current="0.6.1"); check("update check: release without the PC zip has no url", u["newer"] and u["url"] == "")
def make_zip(files):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, text in files.items(): z.writestr(name, text)
    return buf.getvalue()
inst = WORK / "installed"; inst.mkdir(); script = inst / "diga_pc_receiver.pyw"
script.write_text('APP_VERSION = "0.6.1"\nprint("old")\n', encoding="utf-8"); (inst / "diga_pc_receiver.json").write_text('{"token": "keepme"}', encoding="utf-8")
(inst / "rokuga_data").mkdir(); (inst / "rokuga_data" / "key").write_text("secret", encoding="utf-8")
new_main = 'APP_VERSION = "9.9.9"\nprint("new")\n'
written = rm.apply_update(make_zip({"Rokuga-Bin-PC/diga_pc_receiver.pyw": new_main, "Rokuga-Bin-PC/rokuga_core.py": "x = 1\n", "Rokuga-Bin-PC/README.md": "readme", "Rokuga-Bin-PC/requirements.txt": "pydtcpip\n", "Rokuga-Bin-PC/extra.exe": "nope", "../../evil.py": "nope"}), script)
check("update: files replaced", written == ["README.md", "diga_pc_receiver.pyw", "requirements.txt", "rokuga_core.py"] and script.read_text(encoding="utf-8") == new_main and (inst / "rokuga_core.py").read_text() == "x = 1\n", written)
check("update: old program kept as .bak, settings and key untouched", 'print("old")' in (inst / "diga_pc_receiver.pyw.bak").read_text(encoding="utf-8") and (inst / "diga_pc_receiver.json").read_text(encoding="utf-8") == '{"token": "keepme"}' and (inst / "rokuga_data" / "key").read_text(encoding="utf-8") == "secret")
check("update: unexpected files and paths outside the folder are ignored", not (inst / "extra.exe").exists() and not (WORK / "evil.py").exists() and not (WORK.parent / "evil.py").exists() and not list(inst.glob("*.new")))
def refused(data, label):
    before = {p.name: p.read_bytes() for p in inst.iterdir() if p.is_file()}
    try: rm.apply_update(data, script); raised = False
    except rm.UpdateError: raised = True
    check("update refused, nothing changed: " + label, raised and before == {p.name: p.read_bytes() for p in inst.iterdir() if p.is_file()})
refused(b"this is not a zip", "not a zip")
refused(make_zip({"Rokuga-Bin-PC/README.md": "only readme"}), "program missing")
refused(make_zip({"Rokuga-Bin-PC/diga_pc_receiver.pyw": 'APP_VERSION = "9"\ndef broken(:\n'}), "program does not parse")
refused(make_zip({"Rokuga-Bin-PC/diga_pc_receiver.pyw": 'print("some other program")\n'}), "not this software")
refused(make_zip({"Rokuga-Bin-PC/diga_pc_receiver.pyw": new_main, "Rokuga-Bin-PC/rokuga_core.py": "def broken(:\n"}), "core does not parse")
# ---- 同梱の pydtcpip も、更新で入れ替わる
pkg = {"Rokuga-Bin-PC/pydtcpip/__init__.py": "VERSION = 2\n", "Rokuga-Bin-PC/pydtcpip/dlna/client.py": "x = 2\n",
       "Rokuga-Bin-PC/pydtcpip/README.md": "must not replace the top README", "Rokuga-Bin-PC/pydtcpip/../../evil2.py": "nope",
       "Rokuga-Bin-PC/pydtcpip/__pycache__/a.cpython-313.pyc": "nope", "Rokuga-Bin-PC/PYDTCPIP_LICENSE.txt": "MIT"}
(inst / "pydtcpip").mkdir(); (inst / "pydtcpip" / "__init__.py").write_text("VERSION = 1\n", encoding="utf-8"); (inst / "pydtcpip" / "old_only.py").write_text("old", encoding="utf-8")
written = rm.apply_update(make_zip({"Rokuga-Bin-PC/diga_pc_receiver.pyw": new_main, "Rokuga-Bin-PC/README.md": "readme2", **pkg}), script)
check("update: bundled pydtcpip replaced as a whole, previous kept as pydtcpip.bak", "pydtcpip/" in written and (inst / "pydtcpip" / "__init__.py").read_text() == "VERSION = 2\n" and (inst / "pydtcpip" / "dlna" / "client.py").is_file() and not (inst / "pydtcpip" / "old_only.py").exists() and (inst / "pydtcpip.bak" / "old_only.py").is_file() and not (inst / "pydtcpip.new").exists(), written)
check("update: files inside pydtcpip never replace the program's own files; odd paths ignored", (inst / "README.md").read_text() == "readme2" and (inst / "PYDTCPIP_LICENSE.txt").read_text() == "MIT" and not (inst / "pydtcpip" / "README.md").exists() and not (inst / "pydtcpip" / "__pycache__").exists() and not (WORK / "evil2.py").exists() and not (inst / "evil2.py").exists())
check("bundled pydtcpip is detected next to the program", rm.bundled_package_present(inst) and not rm.bundled_package_present(WORK))
refused(make_zip({"Rokuga-Bin-PC/diga_pc_receiver.pyw": new_main, "Rokuga-Bin-PC/pydtcpip/__init__.py": "def broken(:\n"}), "bundled pydtcpip does not parse")
refused(make_zip({"Rokuga-Bin-PC/diga_pc_receiver.pyw": new_main, "Rokuga-Bin-PC/pydtcpip/client.py": "x = 1\n"}), "bundled pydtcpip incomplete")
check("update: pydtcpip untouched after refused updates", (inst / "pydtcpip" / "__init__.py").read_text() == "VERSION = 2\n" and not (inst / "pydtcpip.new").exists())
check("update: development checkout is recognised (no self-update there)", rm.is_dev_checkout(REPO / "pc_receiver" / "diga_pc_receiver.pyw") and not rm.is_dev_checkout(script))
# ---- 取得係に必要なライブラリのインストール(pip の役は偽物)
import subprocess as _sp, types as _types
seen = {}
def fake_run(command, **kw):
    seen["command"] = command; seen["kw"] = kw
    return _types.SimpleNamespace(returncode=seen.get("code", 0), stdout="ok", stderr="line1\nERROR: no network")
good, text = rm.install_libraries(run=fake_run, version_info=(3, 13, 0))
check("library install: runs pip for the libraries pydtcpip needs (not pydtcpip itself, which is bundled)", good and seen["command"][1:4] == ["-m", "pip", "install"] and tuple(seen["command"][-len(rm.LIBRARY_REQUIREMENTS):]) == rm.LIBRARY_REQUIREMENTS and not any(c.split("=")[0].split(">")[0] == "pydtcpip" for c in seen["command"]) and "aiohttp>=3.14.5" in seen["command"] and seen["command"][0] == rm.python_for_pip() and seen["kw"].get("timeout"), seen)
seen["code"] = 1; good, text = rm.install_libraries(run=fake_run, version_info=(3, 13, 0)); check("library install: pip failure is reported with its last lines", not good and "ERROR: no network" in text, text)
seen.pop("command"); good, text = rm.install_libraries(run=fake_run, version_info=(3, 12, 4)); check("library install: old Python is refused before running pip", not good and "3.13" in text and "3.12" in text and "command" not in seen, text)
def slow_run(command, **kw): raise _sp.TimeoutExpired(command, 1)
good, text = rm.install_libraries(run=slow_run, version_info=(3, 13, 0)); check("library install: timeout is reported", not good and "時間" in text, text)
r = rm.Receiver({"folder": str(DEST), "port": 1, "token": "t", "listen": "all"}).ping(); check("ping reports the software version", r.get("version") == rm.APP_VERSION, r)
shutil.rmtree(WORK, ignore_errors=True)
print("ALL PASS" if ok else "SOME FAILED"); sys.exit(0 if ok else 1)
