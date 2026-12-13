"""自宅PC経由の取得(PC受信ソフトの取得係)のテスト。レコーダー役は偽物。

実行: python tests/test_pc_agent.py  (標準ライブラリだけで動く。失敗があれば終了コード1)
"""
import asyncio, hashlib, importlib.util, json, os, shutil, sys, tempfile, threading, time, types
from importlib.machinery import SourceFileLoader
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent; PY = REPO / "app/src/main/python"
WORK = Path(tempfile.mkdtemp(prefix="rokuga-bin-agent-"))

# ---- pydtcpipの代役
class Container:
    def __init__(self, id, title): self.id, self.title, self.child_count = id, title, None
class Recording:
    def __init__(self, id, title, size):
        self.id, self.title, self.date, self.duration, self.channel_name = id, title, "2026-12-05T10:00:00", "0:00:10", "テストch"
        res = types.SimpleNamespace(cleartext_size=size, size=size, duration="0:00:10")
        self.resources = [res]; self.original_resource = res
        self.protection = types.SimpleNamespace(remaining_copy_count=types.SimpleNamespace(status="known", value=9))
class TransferProgressed:
    def __init__(self, n): self.written_bytes = n
class DTCPError(Exception): pass
FAKE = {"rate": 0.0, "sha": {}, "size": 3 * 1024 * 1024 + 99}
class DTCPClient:
    def __init__(self, *a, **k): pass
    async def __aenter__(self): return self
    async def __aexit__(self, *a): return False
    async def stream(self, target, on_data, *, on_event=None):
        h = hashlib.sha256(); sent = 0; total = target.size
        while sent < total:
            chunk = os.urandom(min(65536, total - sent)); h.update(chunk); sent += len(chunk)
            await on_data(chunk)
            if on_event: await on_event(TransferProgressed(sent))
            if FAKE["rate"]: await asyncio.sleep(len(chunk) / FAKE["rate"])
        FAKE["sha"][total] = h.hexdigest(); return sent
SIZES = {"r1": 3 * 1024 * 1024 + 1, "r2": 2 * 1024 * 1024 + 2, "r3": 4 * 1024 * 1024 + 3, "r4": 4 * 1024 * 1024 + 4, "r5": 4 * 1024 * 1024 + 5}
class DLNAClient:
    def __init__(self, *a, **k): pass
    async def __aenter__(self): return self
    async def __aexit__(self, *a): return False
    async def discover(self, timeout=5.0):
        return [types.SimpleNamespace(description=types.SimpleNamespace(friendly_name="偽レコーダー", manufacturer="Test", model_name="T-1", location="http://rec/desc.xml"),
                                      profile=types.SimpleNamespace(name="generic", is_unverified=False))]
    async def get_server(self, location):
        async def browse_all(object_id):
            if object_id == "0": return [Container("f1", "すべて")]
            return [Recording(rid, f"番組 {rid}: テスト/回", size) for rid, size in SIZES.items()]
        async def get_metadata(rid): return Recording(rid, f"番組 {rid}: テスト/回", SIZES[rid])
        return types.SimpleNamespace(browse_all=browse_all, get_metadata=get_metadata)
class DeviceStore:
    used = []                                   # 取得のときに、どの場所の鍵を使ったかの記録
    def __init__(self, *a):
        self.data_dir = Path(a[0]) if a else WORK / "standard_place" / "pydtcpip"   # 引数なしは「標準の場所」
        if a: DeviceStore.used.append(self.data_dir)
    def load_credentials(self, path=None):
        if path is not None and "PYDTCPIP_CERTIFICATE=aabb" not in Path(path).read_text(encoding="utf-8"): raise ValueError("bad")
        return object()
    def load_srm(self): return None
    def save_srm(self, *a): pass
spec = importlib.util.spec_from_file_location("pydtcpip.sinks", PY / "pydtcpip/sinks.py"); sinks = importlib.util.module_from_spec(spec); spec.loader.exec_module(sinks)
def mod(name, **attrs):
    m = types.ModuleType(name); m.__dict__.update(attrs); sys.modules[name] = m
mod("pydtcpip", Container=Container, DLNAClient=DLNAClient, DTCPClient=DTCPClient, Recording=Recording)
mod("pydtcpip.errors", DTCPError=DTCPError)
mod("pydtcpip.events", MediaInfoReceived=type("M", (), {}), TransferProgressed=TransferProgressed, TransferStarted=type("T", (), {}))
mod("pydtcpip.operations", ResourceSelectionError=type("R", (Exception,), {}), select_resource=lambda rec: rec.resources[0])
sys.modules["pydtcpip.sinks"] = sinks
mod("pydtcpip.store", DeviceStore=DeviceStore)

loader = SourceFileLoader("receiver_mod", str(REPO / "pc_receiver/diga_pc_receiver.pyw"))
spec = importlib.util.spec_from_loader("receiver_mod", loader); rm = importlib.util.module_from_spec(spec); loader.exec_module(rm)

ok = True
def check(label, cond, extra=""):
    global ok; ok &= bool(cond); print(("PASS " if cond else "FAIL ") + label, extra if not cond else "", flush=True)
def sha(p): return hashlib.sha256(Path(p).read_bytes()).hexdigest()

DEST = WORK / "pc_hdd"; DEST.mkdir(); PHONE_DATA = WORK / "phone_data"
PORT, TOKEN = 18795, "agenttoken2"
receiver = rm.Receiver({"folder": str(DEST), "port": PORT, "token": TOKEN, "listen": "all"})
agent = rm.Agent(receiver, data_dir=WORK / "pc_data"); agent.load()
check("agent core loads", agent.core is not None, agent.reason)
api = agent.core            # スマホ側の呼び出し関数(pc_agent)も同じファイルにある
server = rm.ReceiverServer(receiver, agent); server.start()
def call(method, path, payload=None, port=PORT, token=TOKEN):
    return json.loads(api.pc_agent(str(PHONE_DATA), "127.0.0.1", str(port), token, method, path, json.dumps(payload) if payload is not None else ""))
def wait_idle(limit=30):
    t = time.time()
    while time.time() - t < limit:
        st = call("GET", "/agent/status")
        if not st["active"]: return st
        time.sleep(0.2)
    return call("GET", "/agent/status")

r = call("GET", "/agent/info"); check("info: available, no key yet", r["ok"] and r["available"] and not r["credentials"] and r["folder_ok"], r)
r = call("GET", "/agent/info", token="wrong"); check("wrong token is refused", not r["ok"] and "合言葉" in r["error"]["message"], r)
r = call("POST", "/agent/fetch", {"items": [{"location": "http://rec/desc.xml", "id": "r1", "title": "x"}]}); check("fetch without key on the PC is refused with a clear message", not r["ok"] and "鍵" in r["error"]["message"], r)
bad = agent.import_credentials("nonsense"); good = agent.import_credentials("PYDTCPIP_CERTIFICATE=aabb\nPYDTCPIP_PRIVATE_KEY=ccdd\n")
check("key import on the PC: bad rejected, good accepted", not bad["ok"] and good["ok"] and agent.has_credentials())

r = call("POST", "/agent/discover"); check("discover through the PC", r["ok"] and r["servers"][0]["name"] == "偽レコーダー" and r["servers"][0]["location"] == "http://rec/desc.xml", r)
r = call("POST", "/agent/browse", {"location": "http://rec/desc.xml", "id": "0"}); check("browse root through the PC", r["ok"] and r["entries"][0]["kind"] == "container" and r["entries"][0]["child_count"] is None, r)
r = call("POST", "/agent/browse", {"location": "http://rec/desc.xml", "id": "f1"}); recs = r["entries"]
check("browse folder through the PC", r["ok"] and len(recs) == 5 and recs[0]["kind"] == "recording" and recs[0]["size"] == SIZES["r1"] and recs[0]["channel"] == "テストch", r)

items = [{"location": "http://rec/desc.xml", "id": x["id"], "title": x["title"], "date": x["date"], "size": x["size"]} for x in recs[:2]]
r = call("POST", "/agent/fetch", {"items": items, "sidecar": True}); check("fetch accepted", r["ok"] and r["added"] == 2, r)
st = wait_idle(); done = [i for i in st["items"] if i["state"] == "done"]
check("both fetched on the PC", len(done) == 2 and all(i["name"].endswith(".ts") for i in done), st)
check("files are in the PC folder with matching content and programme info", all((DEST / i["name"]).is_file() and sha(DEST / i["name"]) == FAKE["sha"][SIZES[i["id"]]] and (DEST / (i["name"] + ".diga.json")).is_file() for i in done))
check("file names are safe for Windows", all(not (set(i["name"]) & set('<>:"/\\|?*')) for i in done), [i["name"] for i in done])
check("no temporary files left", not [p.name for p in DEST.iterdir() if p.name.endswith(".part")], [p.name for p in DEST.iterdir()])
r = json.loads(api.history_note(str(PHONE_DATA), json.dumps(done[0]))); scan = json.loads(api.scan_saved(str(PHONE_DATA), str(WORK / "none")))
lib = json.loads(api.pc_library(str(PHONE_DATA), "127.0.0.1", str(PORT), TOKEN))
check("the PC reports the recordings already in its folder", lib["supported"] and lib["keys"] == sorted(f"{i['id']}|{i['title']}" for i in done), lib)
(DEST / "half.ts.part").write_bytes(b"x"); (DEST / "half.ts.diga.json").write_text(json.dumps({"recording_id": "zz", "title": "途中"}), encoding="utf-8")
(DEST / "broken.ts").write_bytes(b"x"); (DEST / "broken.ts.diga.json").write_text("{not json", encoding="utf-8")
lib2 = json.loads(api.pc_library(str(PHONE_DATA), "127.0.0.1", str(PORT), TOKEN))
check("unfinished or unreadable files are not counted", lib2["keys"] == lib["keys"], lib2)
for n in ("half.ts.part", "half.ts.diga.json", "broken.ts", "broken.ts.diga.json"): (DEST / n).unlink()
bad = json.loads(api.pc_library(str(PHONE_DATA), "127.0.0.1", "1", TOKEN))
check("PC unreachable -> no marks, no error", bad["ok"] and not bad["supported"] and bad["keys"] == [], bad)
keys = json.loads(api.fetched_keys(str(PHONE_DATA)))
check("a recording fetched by the PC is remembered as fetched", keys == [f"{done[0]['id']}|{done[0]['title']}"], keys)
check("phone records the PC fetch for its list and CSV", r["ok"] and scan["sent_rows"][0]["name"] == done[0]["name"] and scan["sent_rows"][0]["title"] == done[0]["title"], scan)
call("POST", "/agent/clear"); check("clear removes finished items", call("GET", "/agent/status")["items"] == [])

FAKE["rate"] = 4e6      # 1本あたり約1秒かかるようにして、途中で中断する
items = [{"location": "http://rec/desc.xml", "id": rid, "title": f"遅い {rid}"} for rid in ("r3", "r4", "r5")]
r = call("POST", "/agent/fetch", {"items": items}); r2 = call("POST", "/agent/fetch", {"items": items[:1]})
check("same recording requested twice is queued once", r["added"] == 3 and r2["added"] == 0, (r, r2))
time.sleep(0.5); st = call("GET", "/agent/status")
check("status while running: active, one running, progress reported", st["active"] and [i["state"] for i in st["items"]] == ["run", "wait", "wait"] and st["progress"].get("written", 0) > 0, st)
call("POST", "/agent/cancel"); st = wait_idle()
check("cancel stops the current one and the rest", [i["state"] for i in st["items"]] == ["fail", "fail", "fail"] and all("中断" in i["message"] for i in st["items"]), st)
check("cancelled recordings leave nothing behind", not [p.name for p in DEST.iterdir() if "遅い" in p.name], [p.name for p in DEST.iterdir()])
FAKE["rate"] = 0.0
r = call("POST", "/agent/retry"); st = wait_idle()
check("retry redoes only the failed ones, in place", r["ok"] and r["retried"] == 3 and len(st["items"]) == 3 and all(i["state"] == "done" and (DEST / i["name"]).is_file() for i in st["items"]), (r, st))
before = sorted(p.name for p in DEST.iterdir()); r = call("POST", "/agent/retry"); st = wait_idle()
check("retry with nothing failed does nothing", r["ok"] and r["retried"] == 0 and sorted(p.name for p in DEST.iterdir()) == before, r)
call("POST", "/agent/clear")
r = call("POST", "/agent/fetch", {"items": items[:1]}); st = wait_idle(); check("works again after a cancel", st["items"][0]["state"] == "done", st)

# ---- このPCに元からある鍵(pydtcpipの標準の場所)をそのまま使う
standard = WORK / "standard_place" / "pydtcpip"; standard.mkdir(parents=True)
fresh = rm.Agent(receiver, data_dir=WORK / "pc_data_fresh"); fresh.load()
check("no key anywhere -> not ready", not fresh.has_credentials() and fresh.info()["credentials_source"] == "")
(standard / "credentials.env").write_text("PYDTCPIP_CERTIFICATE=aabb\nPYDTCPIP_PRIVATE_KEY=ccdd\n", encoding="utf-8")
check("key in the standard place is found without loading it again", fresh.has_credentials() and fresh.info()["credentials_source"] == "shared" and fresh.key_source()[1] == standard)
DeviceStore.used.clear(); fresh.fetch(items[:1], True)
while fresh.status()["active"]: time.sleep(0.1)
check("fetch uses the key in the standard place and leaves it where it is", fresh.status()["items"][0]["state"] == "done" and DeviceStore.used[-1] == standard and not (WORK / "pc_data_fresh" / "pydtcpip" / "credentials.env").exists(), (fresh.status(), DeviceStore.used))
fresh.import_credentials("PYDTCPIP_CERTIFICATE=aabb\nPYDTCPIP_PRIVATE_KEY=ccdd\n"); fresh.clear(); DeviceStore.used.clear(); fresh.fetch(items[:1], True)
while fresh.status()["active"]: time.sleep(0.1)
check("a key loaded in this software takes priority", fresh.info()["credentials_source"] == "own" and DeviceStore.used[-1] == WORK / "pc_data_fresh" / "pydtcpip", DeviceStore.used)
api.CREDENTIALS_DIR = None

os.rename(DEST, WORK / "away")
r = call("POST", "/agent/fetch", {"items": items[1:2]}); check("PC folder missing -> refused before fetching", not r["ok"] and "外付けHDD" in r["error"]["message"], r)
os.rename(WORK / "away", DEST); server.stop()

lonely = rm.Agent(receiver, data_dir=WORK / "pc_data2"); lonely.reason = "必要なライブラリが入っていません(pydtcpip)"
server2 = rm.ReceiverServer(receiver, lonely); server2.start()
r = call("GET", "/agent/info"); r2 = call("POST", "/agent/discover")
check("libraries missing on the PC -> info says so, requests explain why", r["ok"] and not r["available"] and "pydtcpip" in r["reason"] and not r2["ok"] and "pydtcpip" in r2["error"]["message"], (r, r2))
server2.stop()
old = rm.ReceiverServer(receiver, None); old.start()
r = call("GET", "/agent/info"); check("old PC software without the agent -> asks to update it", not r["ok"] and "古く" in r["error"]["message"], r)
old.stop()
# ---- 自宅PCの保存先にある録画を、スマホに受け取る(外出先から)
PULL = WORK / "phone_rec"; PULL.mkdir()
pull_server = rm.ReceiverServer(receiver, agent); pull_server.start()
body = os.urandom(5 * 1024 * 1024 + 123)
(DEST / "取り寄せ_1.ts").write_bytes(body)
(DEST / "取り寄せ_1.ts.diga.json").write_text(json.dumps({"program_name": "取り寄せ番組", "recording_id": "rid-77", "channel": "テストch"}, ensure_ascii=False), encoding="utf-8")
def pull(name, out, **kw):
    return json.loads(api.pc_pull(str(PHONE_DATA), "127.0.0.1", str(PORT), TOKEN, name, str(out), **kw))
r = pull("取り寄せ_1.ts", PULL / "取り寄せ_1.ts")
check("pull: the recording arrives whole", r["ok"] and (PULL / "取り寄せ_1.ts").read_bytes() == body and not (PULL / "取り寄せ_1.ts.part").exists(), r)
check("pull: program info comes along", json.loads((PULL / "取り寄せ_1.ts.diga.json").read_text(encoding="utf-8"))["recording_id"] == "rid-77")
keys = json.loads(api.fetched_keys(str(PHONE_DATA)))
check("pull: recorded as fetched (title and id from the program info)", "rid-77|取り寄せ番組" in keys, keys)
r = pull("取り寄せ_1.ts", PULL / "取り寄せ_1.ts")
check("pull: an existing phone file is never overwritten", not r["ok"] and "同じ名前" in r["error"]["message"] and (PULL / "取り寄せ_1.ts").read_bytes() == body, r)

# 途中で切れても、受け取れた所から続ける
real_open, real_wait, offsets = api._pc_pull_open, api._pc_wait, []
class Cut:
    def __init__(self, resp, limit): self.resp, self.limit, self.n = resp, limit, 0
    def read(self, k):
        if self.n >= self.limit: raise ConnectionResetError("cut")
        block = self.resp.read(min(k, self.limit - self.n)); self.n += len(block); return block
def flaky(host, port, token, name, offset):
    offsets.append(offset); conn, resp = real_open(host, port, token, name, offset)
    return (conn, Cut(resp, 2 * 1024 * 1024 + 7)) if len(offsets) == 1 else (conn, resp)
api._pc_pull_open, api._pc_wait = flaky, (lambda root, seconds: None)
r = pull("取り寄せ_1.ts", PULL / "続き.ts", write_sidecar=False)
api._pc_pull_open = real_open
check("pull: resumes from where it was cut", r["ok"] and (PULL / "続き.ts").read_bytes() == body and offsets[:2] == [0, 2 * 1024 * 1024 + 7], (r, offsets))
check("pull: program info not written when switched off", not (PULL / "続き.ts.diga.json").exists())

# 中身がPCと合わないときは、確定しない
real_sha = receiver.pull_sha256
receiver.pull_sha256 = lambda name: {"ok": True, "name": name, "size": len(body), "sha256": "0" * 64}
r = pull("取り寄せ_1.ts", PULL / "不一致.ts")
receiver.pull_sha256 = real_sha
check("pull: a mismatch is refused and leaves nothing behind", not r["ok"] and "一致" in r["error"]["message"] and not (PULL / "不一致.ts").exists() and not (PULL / "不一致.ts.part").exists(), r)

# 中断
def stopper(host, port, token, name, offset):
    conn, resp = real_open(host, port, token, name, offset)
    class Stop:
        def read(self, k):
            (PHONE_DATA / "cancel.request").write_text("cancel"); return resp.read(min(k, 65536))
    return conn, Stop()
api._pc_pull_open = stopper
r = pull("取り寄せ_1.ts", PULL / "中断.ts")
api._pc_pull_open, api._pc_wait = real_open, real_wait
check("pull: cancel stops it and leaves nothing behind", not r["ok"] and r.get("cancelled") and not (PULL / "中断.ts").exists() and not (PULL / "中断.ts.part").exists(), r)

# 選んだ保存先フォルダ(記述子で書く)
fd = os.open(str(PULL / "記述子.ts.part"), os.O_WRONLY | os.O_CREAT | os.O_TRUNC)
r = pull("取り寄せ_1.ts", "記述子.ts", out_fd=fd)
check("pull: into a chosen folder (written through the descriptor, program info handed back)", r["ok"] and (PULL / "記述子.ts.part").read_bytes() == body and json.loads(r["sidecar_text"])["recording_id"] == "rid-77", r)

# 書きこみの途中で失敗したら、やり直さずに止める(一部だけ書けた所に同じデータを足さない)
class HalfWriter:
    """1回目の書きこみで半分だけ書いてから失敗する、書きこみ先の代わり."""
    def __init__(self, real): self.real, self.calls = real, 0
    def write(self, b):
        self.calls += 1
        if self.calls == 2:
            self.real.write(b[: len(b) // 2]); self.real.flush()
            raise OSError(28, "No space left on device")
        return self.real.write(b)
    def __getattr__(self, name): return getattr(self.real, name)
real_fdopen, opens = os.fdopen, []
def counting_open(host, port, token, name, offset):
    opens.append(offset); return real_open(host, port, token, name, offset)
os.fdopen = lambda fd, *a, **k: HalfWriter(real_fdopen(fd, *a, **k))
api._pc_pull_open, api._pc_wait = counting_open, (lambda root, seconds: None)
fd = os.open(str(PULL / "書きこみ失敗.ts.part"), os.O_WRONLY | os.O_CREAT | os.O_TRUNC)
r = pull("取り寄せ_1.ts", "書きこみ失敗.ts", out_fd=fd)
os.fdopen, api._pc_pull_open, api._pc_wait = real_fdopen, real_open, real_wait
check("pull: a failed write stops at once (no retry onto a half-written block)", not r["ok"] and "書きこめません" in r["error"]["message"] and opens == [0], (r, opens))

# ファイルの大きさが、受け取ったバイト数と合わなければ確定しない
class LossyWriter:
    """黙って一部を書かない、書きこみ先の代わり."""
    def __init__(self, real): self.real, self.calls = real, 0
    def write(self, b):
        self.calls += 1
        return self.real.write(b[:-10] if self.calls == 2 else b)
    def __getattr__(self, name): return getattr(self.real, name)
os.fdopen = lambda fd, *a, **k: LossyWriter(real_fdopen(fd, *a, **k))
fd = os.open(str(PULL / "大きさ違い.ts.part"), os.O_WRONLY | os.O_CREAT | os.O_TRUNC)
r = pull("取り寄せ_1.ts", "大きさ違い.ts", out_fd=fd)
os.fdopen = real_fdopen
check("pull: the file's real size is checked before it is accepted", not r["ok"] and "大きさが合いません" in r["error"]["message"], r)

# 渡してはいけないもの
(DEST / "メモ.txt").write_text("private", encoding="utf-8")
r = pull("メモ.txt", PULL / "メモ.txt"); check("pull: only recordings and program info can be taken", not r["ok"] and not (PULL / "メモ.txt").exists(), r)
r = pull("../diga_pc_receiver.json", PULL / "x.ts"); check("pull: paths outside the folder are refused", not r["ok"] and not (PULL / "x.ts").exists(), r)
r = pull("無い録画.ts", PULL / "無い.ts"); check("pull: a missing file gets a clear message", not r["ok"] and "ありません" in r["error"]["message"], r)
r = json.loads(api.pc_pull(str(PHONE_DATA), "127.0.0.1", str(PORT), "wrong", "取り寄せ_1.ts", str(PULL / "w.ts")))
check("pull: wrong token is refused", not r["ok"] and "合言葉" in r["error"]["message"] and not (PULL / "w.ts").exists(), r)
pull_server.stop()

# 使い回した接続が、PC側で閉じられていたとき(受け取りに数分かかると、照合の前にこうなる)
import socket as _socket
stale_port = PORT + 7; answered = []
def stale_server():
    srv = _socket.socket(); srv.setsockopt(_socket.SOL_SOCKET, _socket.SO_REUSEADDR, 1); srv.bind(("127.0.0.1", stale_port)); srv.listen(4)
    for _ in range(2):
        c, _a = srv.accept(); c.recv(65536)
        body_ = json.dumps({"ok": True, "n": len(answered)}).encode(); answered.append(1)
        c.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: " + str(len(body_)).encode() + b"\r\n\r\n" + body_)
        time.sleep(0.2); c.close()   # 応答のあと、何も言わずに閉じる(PC受信ソフトが30秒で閉じるのと同じ)
    srv.close()
threading.Thread(target=stale_server, daemon=True).start(); time.sleep(0.2)
link = api._PcLink("127.0.0.1", str(stale_port), TOKEN)
first = link.request("GET", "/ping", {}); time.sleep(0.6)
try:
    second = link.request("GET", "/ping", {}); stale_ok = second.get("n") == 1
except Exception as ex:
    stale_ok, second = False, repr(ex)
link.close()
check("a connection the PC closed while idle is reopened, and the request is sent again", first.get("n") == 0 and stale_ok, second)

shutil.rmtree(WORK, ignore_errors=True)
print("ALL PASS" if ok else "SOME FAILED"); sys.exit(0 if ok else 1)
