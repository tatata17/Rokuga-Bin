"""録画便 PC受信ソフト.

スマホの「録画便」アプリから送られてくる録画ファイル(.ts と .ts.diga.json)を受け取り、
指定したフォルダ(外付けHDDでも可)に保存する。Python標準ライブラリだけで動く。

使い方: このファイルをダブルクリックして起動する。
        コンソールで動かす場合は  python diga_pc_receiver.pyw --nogui
"""
from __future__ import annotations

import collections
import hashlib
import hmac
import importlib
import io
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit

APP_TITLE = "録画便 PC受信"
APP_VERSION = "dev"   # 公開するときに、GitHub Actions が版番号(例: 0.6.2)に書き換える
UPDATE_API = "https://api.github.com/repos/tatata17/Rokuga-Bin/releases/latest"
UPDATE_ASSET = "Rokuga-Bin-PC.zip"
UPDATE_FILES = ("diga_pc_receiver.pyw", "rokuga_core.py", "README.md", "requirements.txt", "PYDTCPIP_LICENSE.txt")
BUNDLED_PACKAGE = "pydtcpip"   # 取得に使うライブラリ本体。PyPI から消えたので、PC用一式に同梱している(1.0.3、MIT)
# 取得係に必要な、pydtcpip 以外のライブラリ(pydtcpip 1.0.3 が求めるもの)。これは PyPI から入れる
LIBRARY_REQUIREMENTS = (
    "aiohttp>=3.14.5",
    "cryptography>=50.0.2",
    "ecdsa>=0.19.2,<1.0.0",
    "ifaddr>=0.2.0",
    "pydantic>=2.14.3",
    "pydantic-settings>=2.16.2",
    "rich>=15.0.0",
    "typer>=0.29.1",
)
LIBRARY_MIN_PYTHON = (3, 13)
DEFAULT_PORT = 8765
MAX_CHUNK = 64 * 1024 * 1024
MAX_CONNECTIONS = 8
PART_SUFFIX = ".part"
# このソフトの置き場所。単体で起動したときは起動したファイル、ほかのソフト(m2ts-encoderのプラグインなど)に
# 読み込まれたときはこのファイル自身。設定・鍵・更新は、すべてこの場所を基準にする。
SCRIPT_PATH = Path(os.path.abspath(sys.argv[0] if (__name__ == "__main__" and sys.argv and sys.argv[0]) else __file__))
CONFIG_PATH = SCRIPT_PATH.with_name("diga_pc_receiver.json")
_FORBIDDEN_CHARS = set('<>:"/\\|?*')
_RESERVED_NAMES = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}


# ---------------------------------------------------------------- 設定

def new_token() -> str:
    """スマホで打ちやすい、紛らわしい文字を除いた10文字の合言葉を作る."""
    alphabet = "abcdefghjkmnpqrstuvwxyz23456789"
    return "".join(secrets.choice(alphabet) for _ in range(10))


def _read_config_file(path: Path) -> dict | None:
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return loaded if isinstance(loaded, dict) else None


def load_config(path: Path = CONFIG_PATH) -> dict:
    """設定を読む。本体が壊れていたら控え(.bak)から戻すので、合言葉が勝手に変わらない."""
    config = {"folder": "", "port": DEFAULT_PORT, "token": "", "listen": "tailscale"}
    loaded = _read_config_file(path)
    if loaded is None:
        loaded = _read_config_file(path.with_name(path.name + ".bak"))
    if loaded is not None:
        config.update({k: loaded[k] for k in config if k in loaded})
    try:
        config["port"] = int(config["port"])
    except (TypeError, ValueError):
        config["port"] = DEFAULT_PORT
    if not (1024 <= config["port"] <= 65535):
        config["port"] = DEFAULT_PORT
    config["folder"] = str(config["folder"] or "")
    config["token"] = str(config["token"] or "")
    if config["listen"] not in ("tailscale", "all"):
        config["listen"] = "tailscale"
    if not config["token"]:
        config["token"] = new_token()
        save_config(config, path)
    return config


def save_config(config: dict, path: Path = CONFIG_PATH) -> None:
    """一時ファイルに書いてから入れ替える(書いている途中で落ちても元の設定が壊れない)."""
    text = json.dumps(config, ensure_ascii=False, indent=2)
    try:
        temp = path.with_name(path.name + ".tmp")
        temp.write_text(text, encoding="utf-8")
        os.replace(temp, path)
        path.with_name(path.name + ".bak").write_text(text, encoding="utf-8")
    except OSError:
        pass


# ---------------------------------------------------------------- 受信処理(GUIなしで動く部分)

class ReceiverError(Exception):
    def __init__(self, status: int, code: str, message: str, **extra):
        super().__init__(message)
        self.status, self.code, self.message, self.extra = status, code, message, extra


def safe_name(name: str) -> str:
    """フォルダの外へ出られない、Windowsで使えるファイル名だけを通す."""
    name = (name or "").strip()
    if not name or len(name) > 200 or name.startswith(".") or name.endswith((".", " ")):
        raise ReceiverError(400, "bad_name", "ファイル名が不正です")
    if any(c in _FORBIDDEN_CHARS or ord(c) < 32 for c in name):
        raise ReceiverError(400, "bad_name", "ファイル名に使えない文字があります")
    if name.split(".")[0].upper() in _RESERVED_NAMES or name.lower().endswith(PART_SUFFIX):
        raise ReceiverError(400, "bad_name", "このファイル名は使えません")
    return name


class Receiver:
    def __init__(self, config: dict, log=None):
        self.config = config
        self.log = log or (lambda message: None)
        self.lock = threading.Lock()
        self.last_activity = 0.0    # 最後に録画のデータを受け取った時刻(更新してよいかの判断に使う)
        self._library_cache: dict = {}   # 番組情報ファイルの名前 → (更新時刻, サイズ, 目印)。毎回ぜんぶ読み直さないため
        self._sha_cache: dict = {}       # 受け渡したファイルの名前 → (サイズ, 更新時刻, SHA-256)

    # -- 保存先
    def folder(self) -> Path:
        raw = self.config.get("folder") or ""
        path = Path(raw)
        if not raw or not path.is_dir():
            raise ReceiverError(503, "folder_unavailable",
                                "PC側の保存先フォルダが見つかりません(外付けHDDが接続されているか確認してください)")
        return path

    def free_bytes(self) -> int:
        return shutil.disk_usage(self.folder()).free

    # -- API
    def ping(self) -> dict:
        try:
            folder = self.folder()
            return {"ok": True, "folder_ok": True, "folder": str(folder), "free": shutil.disk_usage(folder).free, "version": APP_VERSION}
        except ReceiverError as ex:
            return {"ok": True, "folder_ok": False, "folder": str(self.config.get("folder") or ""), "free": 0,
                    "message": ex.message}

    def library(self) -> dict:
        """保存先フォルダにすでにある録画の目印(「録画のID|タイトル」)の一覧。

        スマホが、同じ録画をもう一度取得・送信しないために使う。録画(.ts)と番組情報(.ts.diga.json)が
        そろっているものだけを数える(受け取り途中の .part や、番組情報の無い録画は数えない)。
        """
        folder = self.folder()
        keys, cache = set(), {}
        try:
            names = [entry.name for entry in os.scandir(folder) if entry.name.endswith(".ts.diga.json")][:20000]
        except OSError:
            raise ReceiverError(503, "folder_unavailable", "PC側の保存先フォルダを読めません(外付けHDDが接続されているか確認してください)")
        for name in names:
            side = folder / name
            try:
                stat = side.stat()
                if not (folder / name[:-len(".diga.json")]).is_file() or stat.st_size > 256 * 1024:
                    continue
                stamp = (stat.st_mtime, stat.st_size)
                old = self._library_cache.get(name)
                if old and old[:2] == stamp:
                    key = old[2]
                else:
                    info = json.loads(side.read_text(encoding="utf-8"))
                    rid = str(info.get("recording_id") or "") if isinstance(info, dict) else ""
                    key = f"{rid}|{info.get('title') or info.get('program_name') or ''}" if rid else ""
                cache[name] = (stamp[0], stamp[1], key)
                if key:
                    keys.add(key)
            except (OSError, ValueError):
                continue
        self._library_cache = cache
        return {"ok": True, "keys": sorted(keys)}

    def status(self, name: str, size: int | None) -> dict:
        folder = self.folder()
        name = safe_name(name)
        final, part = folder / name, folder / (name + PART_SUFFIX)
        final_size = final.stat().st_size if final.is_file() else None
        received = part.stat().st_size if part.is_file() else 0
        return {"ok": True, "received": received, "final_size": final_size,
                "done": final_size is not None and size is not None and final_size == size,
                "free": shutil.disk_usage(folder).free}

    def reset(self, name: str) -> dict:
        folder = self.folder()
        name = safe_name(name)
        with self.lock:
            (folder / (name + PART_SUFFIX)).unlink(missing_ok=True)
        return {"ok": True, "received": 0}

    def write_chunk(self, name: str, offset: int, stream, length: int) -> dict:
        folder = self.folder()
        name = safe_name(name)
        part = folder / (name + PART_SUFFIX)
        self.last_activity = time.time()
        with self.lock:
            current = part.stat().st_size if part.is_file() else 0
            if offset != current:
                _drain(stream, length)
                raise ReceiverError(409, "offset_mismatch", "送信位置がPC側の受信済みサイズと合いません", received=current)
            if (folder / name).exists():
                _drain(stream, length)
                raise ReceiverError(409, "exists", "同じ名前のファイルがPC側に既にあります")
            if shutil.disk_usage(folder).free < length + 16 * 1024 * 1024:
                _drain(stream, length)
                raise ReceiverError(507, "disk_full", "PC側の保存先の空き容量が足りません")
            if current == 0:
                self.log(f"受信開始: {name}")
            remaining = length
            with open(part, "ab") as fh:
                while remaining > 0:
                    block = stream.read(min(1024 * 1024, remaining))
                    if not block:
                        break  # 通信が途中で切れた。書けた分は残し、続きから再開させる
                    fh.write(block)
                    remaining -= len(block)
                fh.flush()
            received = part.stat().st_size
        if remaining:
            raise ReceiverError(400, "short_body", "通信が途中で切れました", received=received)
        return {"ok": True, "received": received}

    # -- スマホへの受け渡し(自宅PCが取得した録画を、外出先のスマホが受け取る)
    PULL_SUFFIXES = (".ts", ".m2ts", ".mts", ".diga.json")   # 受け渡すのは、録画と番組情報だけ

    def pull_path(self, name: str) -> Path:
        """スマホへ渡してよいファイルの場所。保存先フォルダの直下にある、録画か番組情報だけ."""
        name = safe_name(name)
        if not name.lower().endswith(self.PULL_SUFFIXES):
            raise ReceiverError(403, "not_allowed", "このファイルは受け渡しできません")
        path = self.folder() / name
        if not path.is_file():
            raise ReceiverError(404, "no_file", "PC側にそのファイルがありません(消したか、名前を変えた可能性があります)")
        return path

    def pull_info(self, name: str) -> dict:
        path = self.pull_path(name)
        stat = path.stat()
        return {"ok": True, "name": path.name, "size": stat.st_size, "modified": stat.st_mtime}

    def pull_sha256(self, name: str) -> dict:
        """受け渡したファイルの SHA-256(スマホ側で、受け取った中身と照らし合わせる)."""
        path = self.pull_path(name)
        stat = path.stat()
        key = (stat.st_size, stat.st_mtime)
        cached = self._sha_cache.get(path.name)
        if cached and cached[:2] == key:
            return {"ok": True, "name": path.name, "size": stat.st_size, "sha256": cached[2]}
        digest = hashlib.sha256()
        with open(path, "rb") as fh:
            for block in iter(lambda: fh.read(4 * 1024 * 1024), b""):
                digest.update(block)
                self.last_activity = time.time()
        self._sha_cache[path.name] = (key[0], key[1], digest.hexdigest())
        return {"ok": True, "name": path.name, "size": stat.st_size, "sha256": digest.hexdigest()}

    def finish(self, name: str, size: int, sha256: str) -> dict:
        folder = self.folder()
        name = safe_name(name)
        final, part = folder / name, folder / (name + PART_SUFFIX)
        with self.lock:
            if not part.is_file():
                if final.is_file() and final.stat().st_size == size:
                    return {"ok": True, "name": name, "already": True}
                raise ReceiverError(404, "no_part", "PC側に受信途中のファイルがありません")
            received = part.stat().st_size
            if received != size:
                raise ReceiverError(409, "size_mismatch", "受信サイズが元のファイルと合いません", received=received)
            digest = hashlib.sha256()
            with open(part, "rb") as fh:
                for block in iter(lambda: fh.read(4 * 1024 * 1024), b""):
                    digest.update(block)
            if not hmac.compare_digest(digest.hexdigest(), (sha256 or "").lower()):
                part.unlink(missing_ok=True)
                self.log(f"検証失敗(破棄しました): {name}")
                raise ReceiverError(422, "hash_mismatch", "受信したファイルの内容が元と一致しませんでした。送り直してください")
            if final.exists():
                raise ReceiverError(409, "exists", "同じ名前のファイルがPC側に既にあります")
            os.replace(part, final)
        self.log(f"保存完了: {name} ({size / (1024 ** 3):.2f} GB)")
        return {"ok": True, "name": name}


def _drain(stream, length: int) -> None:
    remaining = length
    while remaining > 0:
        block = stream.read(min(1024 * 1024, remaining))
        if not block:
            return
        remaining -= len(block)


# ---------------------------------------------------------------- HTTPサーバー

# ---------------------------------------------------------------- QRコード(スマホの設定用。標準ライブラリだけで作る)

_QR_VERSIONS = {   # 版: (データの語数, 誤り訂正の語数/ブロック, ブロック数, 位置合わせパターンの中心)  誤り訂正レベルM
    1: (16, 10, 1, []), 2: (28, 16, 1, [6, 18]), 3: (44, 26, 1, [6, 22]),
    4: (64, 18, 2, [6, 26]), 5: (86, 24, 2, [6, 30]), 6: (108, 16, 4, [6, 34]),
}
_QR_EXP = [0] * 512
_QR_LOG = [0] * 256
_value = 1
for _i in range(255):
    _QR_EXP[_i] = _value
    _QR_LOG[_value] = _i
    _value <<= 1
    if _value & 0x100:
        _value ^= 0x11D
for _i in range(255, 512):
    _QR_EXP[_i] = _QR_EXP[_i - 255]


def _qr_ec_codewords(data: list[int], count: int) -> list[int]:
    """リード・ソロモン符号の誤り訂正語を求める."""
    generator = [1]
    for i in range(count):
        following = [0] * (len(generator) + 1)
        for j, coefficient in enumerate(generator):
            following[j] ^= coefficient
            following[j + 1] ^= _QR_EXP[_QR_LOG[coefficient] + i] if coefficient else 0
        generator = following
    remainder = [0] * count
    for byte in data:
        factor = byte ^ remainder[0]
        remainder = remainder[1:] + [0]
        if factor:
            for j in range(count):
                if generator[j + 1]:
                    remainder[j] ^= _QR_EXP[_QR_LOG[generator[j + 1]] + _QR_LOG[factor]]
    return remainder


def _qr_penalty(grid: list[list[bool]]) -> int:
    """読み取りにくい模様ほど大きくなる点数(マスクを選ぶのに使う)."""
    size = len(grid)
    score = 0
    lines = [row for row in grid] + [[grid[r][c] for r in range(size)] for c in range(size)]
    for line in lines:
        run = 1
        for i in range(1, size):
            if line[i] == line[i - 1]:
                run += 1
            else:
                if run >= 5:
                    score += run - 2
                run = 1
        if run >= 5:
            score += run - 2
        bits = "".join("1" if cell else "0" for cell in line)
        score += 40 * (bits.count("10111010000") + bits.count("00001011101"))
    for r in range(size - 1):
        for c in range(size - 1):
            if grid[r][c] == grid[r][c + 1] == grid[r + 1][c] == grid[r + 1][c + 1]:
                score += 3
    dark = sum(cell for row in grid for cell in row)
    score += 10 * (abs(dark * 20 - size * size * 10) // (size * size))
    return score


def qr_matrix(data: bytes) -> list[list[bool]]:
    """データをQRコードの白黒の升目(True が黒)にする。106バイトまで."""
    version = next((v for v, spec in _QR_VERSIONS.items() if len(data) + 2 <= spec[0]), None)
    if version is None:
        raise ValueError("QRコードに入れるには長すぎます")
    data_count, ec_count, block_count, align = _QR_VERSIONS[version]
    size = 17 + 4 * version

    # データをビット列にする(バイトモード)
    bits = [0, 1, 0, 0] + [(len(data) >> i) & 1 for i in range(7, -1, -1)]
    for byte in data:
        bits += [(byte >> i) & 1 for i in range(7, -1, -1)]
    bits += [0] * min(4, data_count * 8 - len(bits))
    bits += [0] * (-len(bits) % 8)
    words = [int("".join(map(str, bits[i:i + 8])), 2) for i in range(0, len(bits), 8)]
    pad = 0
    while len(words) < data_count:
        words.append((0xEC, 0x11)[pad % 2])
        pad += 1

    # ブロックに分け、誤り訂正語を付けて、互い違いに並べる
    block_size = data_count // block_count
    blocks = [words[i * block_size:(i + 1) * block_size] for i in range(block_count)]
    ec_blocks = [_qr_ec_codewords(block, ec_count) for block in blocks]
    sequence = [block[i] for i in range(block_size) for block in blocks] + [block[i] for i in range(ec_count) for block in ec_blocks]
    stream = [(word >> i) & 1 for word in sequence for i in range(7, -1, -1)]
    stream += [0] * (7 if version >= 2 else 0)

    # 決まった模様(位置検出・タイミング・位置合わせ)を置く
    grid = [[False] * size for _ in range(size)]
    fixed = [[False] * size for _ in range(size)]

    def put(r: int, c: int, dark: bool) -> None:
        if 0 <= r < size and 0 <= c < size:
            grid[r][c] = dark
            fixed[r][c] = True

    for top, left in ((0, 0), (0, size - 7), (size - 7, 0)):
        for r in range(-1, 8):
            for c in range(-1, 8):
                inside = 0 <= r <= 6 and 0 <= c <= 6
                put(top + r, left + c, inside and (r in (0, 6) or c in (0, 6) or (2 <= r <= 4 and 2 <= c <= 4)))
    for i in range(8, size - 8):
        put(6, i, i % 2 == 0)
        put(i, 6, i % 2 == 0)
    for cr in align:
        for cc in align:
            if fixed[cr][cc]:
                continue    # 位置検出パターンと重なる場所には置かない
            for r in range(-2, 3):
                for c in range(-2, 3):
                    put(cr + r, cc + c, max(abs(r), abs(c)) != 1)
    put(size - 8, 8, True)
    format_cells = [(8, i) for i in (0, 1, 2, 3, 4, 5, 7, 8)] + [(i, 8) for i in (7, 5, 4, 3, 2, 1, 0)]
    format_copy = [(size - 1 - i, 8) for i in range(7)] + [(8, size - 8 + i) for i in range(8)]
    for r, c in format_cells + format_copy:
        fixed[r][c] = True

    # データを右下からジグザグに置く
    cells = []
    column = size - 1
    upward = True
    while column > 0:
        if column == 6:
            column -= 1
        for r in (range(size - 1, -1, -1) if upward else range(size)):
            for c in (column, column - 1):
                if not fixed[r][c]:
                    cells.append((r, c))
        upward = not upward
        column -= 2
    assert len(cells) == len(stream), (len(cells), len(stream))

    masks = [lambda r, c: (r + c) % 2 == 0, lambda r, c: r % 2 == 0, lambda r, c: c % 3 == 0, lambda r, c: (r + c) % 3 == 0,
             lambda r, c: (r // 2 + c // 3) % 2 == 0, lambda r, c: (r * c) % 2 + (r * c) % 3 == 0,
             lambda r, c: ((r * c) % 2 + (r * c) % 3) % 2 == 0, lambda r, c: ((r + c) % 2 + (r * c) % 3) % 2 == 0]
    best = None
    for index, mask in enumerate(masks):
        trial = [row[:] for row in grid]
        for (r, c), bit in zip(cells, stream):
            trial[r][c] = bool(bit) != mask(r, c)
        # 形式情報(誤り訂正レベルMとマスク番号)を15ビットにして2か所に書く
        info = index            # レベルMは 00 なので、上位2ビットは0
        remainder = info << 10
        for i in range(14, 9, -1):
            if remainder & (1 << i):
                remainder ^= 0x537 << (i - 10)
        code = ((info << 10) | remainder) ^ 0x5412
        for i in range(15):
            bit = bool((code >> (14 - i)) & 1)
            r, c = format_cells[i]
            trial[r][c] = bit
            r, c = format_copy[i]
            trial[r][c] = bit
        score = _qr_penalty(trial)
        if best is None or score < best[0]:
            best = (score, trial)
    return best[1]


def lan_address() -> str:
    """このPCの、家のLANでのアドレス。分からなければ空文字."""
    try:
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            probe.connect(("192.0.2.1", 9))     # 実際には何も送らない。どの口から外へ出るかを調べるだけ
            return probe.getsockname()[0]
        finally:
            probe.close()
    except OSError:
        return ""


def pairing_address(config: dict) -> str:
    """スマホに教えるこのPCのアドレス。Tailscaleのアドレスを優先し、LANも受け付ける設定ならLANのアドレスも使う."""
    return tailscale_address() or (lan_address() if config.get("listen") == "all" else "")


def pairing_text(config: dict, address: str) -> str:
    """スマホのアプリが読み取る設定(アドレス・ポート・合言葉)を1行にまとめたもの."""
    return "rokugabin://pc?h=" + quote(address, safe="") + "&p=" + str(int(config["port"])) + "&t=" + quote(str(config["token"]), safe="") + "&v=1"


# ---------------------------------------------------------------- このソフト自身の更新(GitHubの公開版から)

class UpdateError(Exception):
    pass


def version_numbers(text: str) -> tuple[int, int, int]:
    digits = "".join(c if c.isdigit() else " " for c in str(text)).split()[:3]
    numbers = [int(d) for d in digits] + [0, 0, 0]
    return numbers[0], numbers[1], numbers[2]


def is_newer(candidate: str, current: str) -> bool:
    return version_numbers(candidate) > version_numbers(current)


def _http_get(url: str, limit: int, accept: str = "application/octet-stream") -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": "Rokuga-Bin-PC", "Accept": accept})
    with urllib.request.urlopen(request, timeout=30) as response:
        data = response.read(limit + 1)
    if len(data) > limit:
        raise UpdateError("ダウンロードしたファイルが大きすぎます")
    return data


def find_update(fetch=_http_get, current: str = "") -> dict:
    """公開中の最新版を調べる。戻り値は {"newer", "tag", "url", "notes"}."""
    current = current or APP_VERSION
    release = json.loads(fetch(UPDATE_API, 2 * 1024 * 1024, "application/vnd.github+json").decode("utf-8"))
    tag = str(release.get("tag_name") or "")
    url = ""
    for asset in release.get("assets") or []:
        if asset.get("name") == UPDATE_ASSET:   # 名前で1つに決める
            url = str(asset.get("browser_download_url") or "")
    return {"newer": bool(tag) and is_newer(tag, current), "tag": tag, "url": url, "notes": str(release.get("body") or "")[:2000]}


def apply_update(data: bytes, script_path: Path) -> list[str]:
    """ダウンロードしたzipの中身を確かめてから、このソフトのファイルを入れ替える。

    確かめるのは、zipとして読めること、本体が入っていること、Pythonとして読めること。
    だめなら何も書き換えない。設定ファイルや鍵には触らない。入れ替える前の本体は .bak に残す。
    """
    folder = script_path.parent
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise UpdateError("ダウンロードしたファイルが壊れています") from None
    contents: dict[str, bytes] = {}
    package: dict[str, bytes] = {}   # 同梱の pydtcpip(「pydtcpip/」より下の相対パス → 中身)
    for member in archive.infolist():
        path = member.filename.replace("\\", "/")
        name = path.rsplit("/", 1)[-1]   # フォルダ部分は捨て、決まった名前だけを使う
        if member.is_dir():
            continue
        if member.file_size > 5 * 1024 * 1024:
            raise UpdateError("更新ファイルの大きさが不自然です")
        if BUNDLED_PACKAGE in [p for p in path.split("/") if p]:
            relative = _bundled_relative(path)   # pydtcpip の中のものは、決まった形のものだけを受け取る
            if relative is not None and relative not in package:
                package[relative] = archive.read(member)
            continue
        if name not in UPDATE_FILES or name in contents:
            continue
        contents[name] = archive.read(member)
    main_name = UPDATE_FILES[0]
    if main_name not in contents:
        raise UpdateError("更新ファイルに本体が入っていません")
    for name in (main_name, "rokuga_core.py"):
        if name in contents:
            try:
                source = contents[name].decode("utf-8")
                compile(source, name, "exec")
            except (UnicodeDecodeError, SyntaxError, ValueError):
                raise UpdateError(f"更新ファイル({name})を読み込めません") from None
    if "APP_VERSION" not in contents[main_name].decode("utf-8"):
        raise UpdateError("更新ファイルが、このソフトのものではないようです")
    if package:
        if "__init__.py" not in package or len(package) > 400 or sum(len(v) for v in package.values()) > 20 * 1024 * 1024:
            raise UpdateError("更新ファイルの pydtcpip が不完全です")
        for relative, data_bytes in package.items():
            if relative.endswith(".py"):
                try:
                    compile(data_bytes.decode("utf-8"), relative, "exec")
                except (UnicodeDecodeError, SyntaxError, ValueError):
                    raise UpdateError(f"更新ファイル(pydtcpip/{relative})を読み込めません") from None
    targets = {name: (script_path if name == main_name else folder / name) for name in contents}
    for name, target in targets.items():      # まず全部を一時ファイルに書き、そろってから入れ替える
        target.with_name(target.name + ".new").write_bytes(contents[name])
    staged = folder / (BUNDLED_PACKAGE + ".new")
    if package:
        shutil.rmtree(staged, ignore_errors=True)
        for relative, data_bytes in package.items():
            out = staged.joinpath(*relative.split("/"))
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(data_bytes)
    if script_path.is_file():
        shutil.copyfile(script_path, script_path.with_name(script_path.name + ".bak"))
    for name, target in targets.items():
        os.replace(target.with_name(target.name + ".new"), target)
    written = sorted(targets)
    if package:
        current, old = folder / BUNDLED_PACKAGE, folder / (BUNDLED_PACKAGE + ".bak")
        shutil.rmtree(old, ignore_errors=True)
        if current.is_dir():
            os.replace(current, old)          # 前の版は pydtcpip.bak に残す
        os.replace(staged, current)
        written.append(BUNDLED_PACKAGE + "/")
    return written


def _bundled_relative(path: str) -> str | None:
    """zip の中のパスが同梱の pydtcpip のものなら、「pydtcpip/」より下の相対パスを返す。違えば None.

    「../」や絶対パス、ドライブ名、__pycache__ は受け付けない(None を返して無視する)。
    """
    parts = [p for p in path.split("/") if p]
    if BUNDLED_PACKAGE not in parts:
        return None
    rest = parts[parts.index(BUNDLED_PACKAGE) + 1:]
    if not rest or path.startswith("/") or ":" in path:
        return None
    if any(p in ("..", ".", "__pycache__") or p.startswith(".") for p in rest):
        return None
    if not rest[-1].endswith((".py", ".typed", ".json", ".txt", ".tcss", ".csv")):
        return None
    return "/".join(rest)


def bundled_package_present(folder: Path | None = None) -> bool:
    """同梱の pydtcpip が、このソフトと同じフォルダにあるか."""
    return ((folder or SCRIPT_DIR) / BUNDLED_PACKAGE / "__init__.py").is_file()


def is_dev_checkout(script_path: Path) -> bool:
    """開発用のフォルダ(リポジトリ)から起動しているか。そこでは自動更新でファイルを書き換えない."""
    return (script_path.parent.parent / "app" / "src" / "main" / "python" / "android_api.py").is_file()


# ---------------------------------------------------------------- 取得係(スマホの指示で、このPCがレコーダーから取得する)

SCRIPT_DIR = CONFIG_PATH.parent
AGENT_DATA_DIR = SCRIPT_DIR / "rokuga_data"
_NAME_BAD = set('<>:"/\\|?*')


def python_for_pip() -> str:
    """pip を動かすのに使うPython。ウィンドウなし版(pythonw.exe)で起動していたら、隣の python.exe を使う."""
    exe = Path(sys.executable)
    if exe.name.lower() == "pythonw.exe" and exe.with_name("python.exe").is_file():
        return str(exe.with_name("python.exe"))
    return str(exe)


def install_libraries(run=subprocess.run, version_info=None) -> tuple[bool, str]:
    """取得係に必要なライブラリを、このソフトを動かしているPythonに入れる。戻り値は (成功したか, 説明)."""
    version = tuple((version_info or sys.version_info)[:2])
    if version < LIBRARY_MIN_PYTHON:
        return False, (f"Python {LIBRARY_MIN_PYTHON[0]}.{LIBRARY_MIN_PYTHON[1]} 以降が必要です(今のPythonは {version[0]}.{version[1]})。"
                       "新しいPythonを入れて、そのPythonでこのソフトを起動してください。")
    # pydtcpip 本体は同梱しているので、入れるのはそれ以外(PyPI に残っているもの)だけ
    command = [python_for_pip(), "-m", "pip", "install", "--disable-pip-version-check", *LIBRARY_REQUIREMENTS]
    try:
        done = run(command, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=900,
                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except subprocess.TimeoutExpired:
        return False, "時間がかかりすぎたため中止しました。インターネット接続を確認して、もう一度試してください。"
    except OSError as ex:
        return False, f"pip を起動できませんでした({type(ex).__name__})。"
    if done.returncode != 0:
        tail = "\n".join((done.stderr or done.stdout or "").strip().splitlines()[-6:])
        return False, "pip がエラーで終わりました。\n" + tail
    return True, "インストールできました。"


def load_core():
    """取得の処理本体(スマホのアプリと同じもの)を読み込む。戻り値は (モジュール, 使えない理由)."""
    importlib.invalidate_caches()   # ライブラリを入れた直後でも見つけられるようにする
    for folder, module_name in ((SCRIPT_DIR, "rokuga_core"), (SCRIPT_DIR.parent / "app" / "src" / "main" / "python", "android_api")):
        if not (folder / f"{module_name}.py").is_file():
            continue
        if str(folder) not in sys.path:
            sys.path.insert(0, str(folder))
        try:
            return importlib.import_module(module_name), ""
        except ImportError as ex:
            missing = str(ex.name or ex)
            if missing.split(".")[0] == BUNDLED_PACKAGE and not bundled_package_present(folder):
                return None, ("pydtcpip がこのソフトと同じフォルダにありません。「アップデートを確認」で入れ直すか、"
                              "PC用一式(Rokuga-Bin-PC.zip)を展開し直してください")
            return None, f"必要なライブラリが入っていません({missing})。「ライブラリを入れる」ボタンを押してください"
        except Exception as ex:
            return None, f"取得の処理を読み込めませんでした({type(ex).__name__}: {ex})"
    return None, "rokuga_core.py が見つかりません。配布のzipに入っているファイルを、このソフトと同じフォルダに置いてください"


def _file_title(title: str) -> str:
    cleaned = "".join("_" if (c in _NAME_BAD or ord(c) < 32) else c for c in (title or "")).strip(" .")[:70]
    return cleaned or "recording"


class Agent:
    """取得係。スマホから頼まれた録画を、順番にレコーダーから取得して保存先フォルダに置く."""

    def __init__(self, receiver: Receiver, data_dir: Path = AGENT_DATA_DIR):
        self.receiver = receiver
        self.data_dir = data_dir
        self.core = None
        self.reason = "読み込み中です"
        self.items: list[dict] = []
        self.lock = threading.Lock()
        self.thread: threading.Thread | None = None
        self.cancelling = False

    def load(self) -> None:
        self.core, self.reason = load_core()

    # -- 状態
    def shared_key_dir(self) -> Path | None:
        """pydtcpipの標準の鍵置き場(Windowsでは %APPDATA%\\pydtcpip)。m2ts-encoderのDIGAプラグインなどと共通."""
        try:
            return Path(self.core.DeviceStore().data_dir)
        except Exception:
            return None

    def key_source(self) -> tuple[str, Path | None]:
        """使う鍵の場所。このソフトで読み込んだ鍵があればそれを、無ければ標準の場所の鍵を使う."""
        own = self.data_dir / "pydtcpip"
        if (own / "credentials.env").is_file():
            return "own", own
        shared = self.shared_key_dir() if self.core is not None else None
        if shared is not None and (shared / "credentials.env").is_file():
            return "shared", shared
        return "", None

    def has_credentials(self) -> bool:
        return self.key_source()[0] != ""

    def info(self) -> dict:
        ping = self.receiver.ping()
        source = self.key_source()[0]
        return {"ok": True, "available": self.core is not None, "reason": "" if self.core is not None else self.reason,
                "credentials": source != "", "credentials_source": source,
                "folder_ok": ping["folder_ok"], "folder": ping["folder"], "free": ping["free"]}

    def _need_core(self):
        if self.core is None:
            raise ReceiverError(200, "agent_unavailable", "自宅PCの取得係が使えません: " + self.reason)
        return self.core

    def import_credentials(self, text: str) -> dict:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        return json.loads(self._need_core().import_credentials(str(self.data_dir), text))

    # -- レコーダーを見る
    def discover(self) -> dict:
        return json.loads(self._need_core().discover(str(self.data_dir)))

    def browse(self, location: str, object_id: str) -> dict:
        return json.loads(self._need_core().browse(str(self.data_dir), location, object_id))

    # -- 取得
    def fetch(self, items: list, sidecar: bool) -> dict:
        self._need_core()
        source, key_dir = self.key_source()
        if not source:
            raise ReceiverError(200, "no_credentials", "自宅PC側に鍵(credentials.env)がありません。PC受信ソフトの「鍵を読み込む」で読み込んでください")
        # 標準の場所の鍵を使うときは、取得の処理にその場所を教える(鍵を写したり動かしたりはしない)
        self.core.CREDENTIALS_DIR = key_dir if source == "shared" else None
        self.receiver.folder()  # 保存先が無ければ、ここで理由つきで断る
        added = 0
        with self.lock:
            for raw in items if isinstance(items, list) else []:
                location, object_id = str(raw.get("location") or ""), str(raw.get("id") or "")
                if not location or not object_id:
                    continue
                if any(i["location"] == location and i["id"] == object_id and i["state"] in ("wait", "run") for i in self.items):
                    continue  # 同じ録画を二重に頼まれても1回だけ取得する
                self.items.append({"location": location, "id": object_id, "title": str(raw.get("title") or "録画"),
                                   "date": str(raw.get("date") or ""), "size": int(raw.get("size") or 0),
                                   "channel": str(raw.get("channel") or ""), "duration": str(raw.get("duration") or ""),
                                   "sidecar": bool(sidecar), "state": "wait", "message": "", "name": ""})
                added += 1
            if added and (self.thread is None or not self.thread.is_alive()):
                self.cancelling = False
                self.thread = threading.Thread(target=self._run, daemon=True)
                self.thread.start()
        return {"ok": True, "added": added}

    def retry(self) -> dict:
        """失敗した(中断したものを含む)録画だけを、もう一度「待機中」に戻して取得し直す。終わったものには触らない。"""
        self._need_core()
        source, key_dir = self.key_source()
        if not source:
            raise ReceiverError(200, "no_credentials", "自宅PC側に鍵(credentials.env)がありません。PC受信ソフトの「鍵を読み込む」で読み込んでください")
        self.core.CREDENTIALS_DIR = key_dir if source == "shared" else None
        self.receiver.folder()
        retried = 0
        with self.lock:
            for item in self.items:
                if item["state"] != "fail":
                    continue
                if any(i is not item and i["location"] == item["location"] and i["id"] == item["id"] and i["state"] in ("wait", "run", "done") for i in self.items):
                    continue  # 同じ録画が、すでに頼み直されている・取得できている
                item["state"], item["message"], item["name"] = "wait", "", ""
                retried += 1
            if retried and (self.thread is None or not self.thread.is_alive()):
                self.cancelling = False
                self.thread = threading.Thread(target=self._run, daemon=True)
                self.thread.start()
        return {"ok": True, "retried": retried}

    def status(self) -> dict:
        with self.lock:
            items = [{k: v for k, v in item.items() if k != "sidecar"} for item in self.items]
            active = self.thread is not None and self.thread.is_alive()
        progress = {}
        if active:
            try:
                progress = json.loads((self.data_dir / "transfer_progress.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                progress = {}
        return {"ok": True, "active": active, "items": items, "progress": progress}

    def cancel(self) -> dict:
        with self.lock:
            active = self.thread is not None and self.thread.is_alive()
            if active:
                self.cancelling = True
                self.data_dir.mkdir(parents=True, exist_ok=True)
                (self.data_dir / "cancel.request").write_text("cancel", encoding="utf-8")
        return {"ok": True, "active": active}

    def clear(self) -> dict:
        with self.lock:
            self.items = [i for i in self.items if i["state"] in ("wait", "run")]
        return {"ok": True}

    def _run(self) -> None:
        while True:
            with self.lock:
                if self.cancelling:
                    for item in self.items:
                        if item["state"] == "wait":
                            item["state"], item["message"] = "fail", "中断しました"
                    self.cancelling = False
                    return
                item = next((i for i in self.items if i["state"] == "wait"), None)
                if item is None:
                    return
                item["state"] = "run"
            state, message, name = "fail", "", ""
            try:
                folder = self.receiver.folder()
                name = f"{_file_title(item['title'])}_{int(time.time() * 1000)}.ts"
                self.receiver.log(f"取得開始: {item['title']}")
                result = json.loads(self.core.save(str(self.data_dir), item["location"], item["id"], str(folder / name), item["sidecar"]))
                if result.get("ok"):
                    state, message = "done", "自宅PCに保存しました"
                    item["size"] = int(result.get("written") or item["size"])
                    self.receiver.log(f"取得完了: {name}")
                else:
                    message = str((result.get("error") or {}).get("message") or "原因不明のエラー")
                    self.receiver.log(f"取得失敗: {item['title']} ({message})")
            except ReceiverError as ex:
                message = ex.message
            except Exception as ex:
                message = f"{type(ex).__name__}: {ex}"
                self.receiver.log(f"取得失敗: {item['title']} ({message})")
            with self.lock:
                if self.cancelling and state == "fail":
                    message = "中断しました"
                item["state"], item["message"], item["name"] = state, message, name if state == "done" else ""


_BAD_TOKEN_LOCK = threading.Lock()


def make_handler(receiver: Receiver, agent: "Agent | None" = None):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "DigaPcReceiver/1"
        timeout = 30  # 通信が黙って止まった接続を待ち続けない(待つ間ほかの送信を止めてしまうため)

        def log_message(self, *args):  # pythonw には標準エラーが無いので何も書かない
            pass

        def _reply(self, status: int, payload: dict) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            if status >= 400:
                self.send_header("Connection", "close")
                self.close_connection = True
            self.end_headers()
            self.wfile.write(body)

        def _handle(self, method: str) -> None:
            try:
                url = urlsplit(self.path)
                query = {k: v[0] for k, v in parse_qs(url.query).items()}
                length = int(self.headers.get("Content-Length") or 0)
                if length < 0 or length > MAX_CHUNK:
                    self.close_connection = True
                    raise ReceiverError(413, "too_large", "1回の送信サイズが大きすぎます")
                token = self.headers.get("X-Diga-Token") or ""
                if not hmac.compare_digest(token.encode("utf-8"), receiver.config["token"].encode("utf-8")):
                    _drain(self.rfile, length)
                    with _BAD_TOKEN_LOCK:  # 同時に何本つながれても、合言葉の試行は全体で1秒に1回まで
                        time.sleep(1.0)
                    raise ReceiverError(401, "bad_token", "合言葉がPC側と一致しません")
                route = (method, url.path)
                if route == ("GET", "/ping"):
                    result = receiver.ping()
                elif route == ("GET", "/library"):
                    result = receiver.library()
                elif route == ("GET", "/pull/info"):
                    result = receiver.pull_info(query.get("name", ""))
                elif route == ("GET", "/pull/sha256"):
                    result = receiver.pull_sha256(query.get("name", ""))
                elif route == ("GET", "/pull"):
                    self._send_file(receiver.pull_path(query.get("name", "")), int(query.get("offset", "0")))
                    return
                elif route == ("GET", "/status"):
                    size = int(query["size"]) if "size" in query else None
                    result = receiver.status(query.get("name", ""), size)
                elif route == ("POST", "/reset"):
                    _drain(self.rfile, length)
                    result = receiver.reset(query.get("name", ""))
                elif route == ("PUT", "/chunk"):
                    result = receiver.write_chunk(query.get("name", ""), int(query.get("offset", "-1")), self.rfile, length)
                elif route == ("POST", "/finish"):
                    _drain(self.rfile, length)
                    result = receiver.finish(query.get("name", ""), int(query.get("size", "-1")), query.get("sha256", ""))
                elif url.path.startswith("/agent/") and agent is not None:
                    if length > 1024 * 1024:
                        self.close_connection = True
                        raise ReceiverError(413, "too_large", "要求が大きすぎます")
                    body = self.rfile.read(length) if length else b""
                    payload = json.loads(body.decode("utf-8")) if body else {}
                    if route == ("GET", "/agent/info"):
                        result = agent.info()
                    elif route == ("POST", "/agent/discover"):
                        result = agent.discover()
                    elif route == ("POST", "/agent/browse"):
                        result = agent.browse(str(payload.get("location") or ""), str(payload.get("id") or "0"))
                    elif route == ("POST", "/agent/fetch"):
                        result = agent.fetch(payload.get("items") or [], bool(payload.get("sidecar", True)))
                    elif route == ("GET", "/agent/status"):
                        result = agent.status()
                    elif route == ("POST", "/agent/retry"):
                        result = agent.retry()
                    elif route == ("POST", "/agent/cancel"):
                        result = agent.cancel()
                    elif route == ("POST", "/agent/clear"):
                        result = agent.clear()
                    else:
                        raise ReceiverError(404, "not_found", "不明な要求です")
                else:
                    _drain(self.rfile, length)
                    raise ReceiverError(404, "not_found", "不明な要求です")
                self._reply(200, result)
            except ReceiverError as ex:
                self._reply(ex.status, {"ok": False, "error": ex.code, "message": ex.message, **ex.extra})
            except (ValueError, KeyError):
                self.close_connection = True
                self._reply(400, {"ok": False, "error": "bad_request", "message": "要求の形式が不正です"})
            except OSError as ex:
                self.close_connection = True
                receiver.log(f"エラー: {ex}")
                try:
                    self._reply(500, {"ok": False, "error": "io_error", "message": f"PC側の書き込みエラー: {ex}"})
                except OSError:
                    pass

        def _send_file(self, path: Path, offset: int) -> None:
            """ファイルを offset から最後まで送る(スマホは途中で切れたら、受け取れた所から頼み直す)."""
            size = path.stat().st_size
            if offset < 0 or offset > size:
                raise ReceiverError(416, "bad_offset", "受け取り位置が不正です", size=size)
            with open(path, "rb") as fh:
                fh.seek(offset)
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(size - offset))
                self.send_header("X-Diga-Size", str(size))
                self.end_headers()
                remaining = size - offset
                try:
                    while remaining > 0:
                        block = fh.read(min(1024 * 1024, remaining))
                        if not block:
                            break
                        self.wfile.write(block)
                        remaining -= len(block)
                        receiver.last_activity = time.time()   # 受け渡しの最中は、自動の更新を待たせる
                except OSError:
                    # スマホ側の通信が切れた(スマホは受け取れた所から頼み直してくる)。この接続はここで終える
                    self.close_connection = True
                    return
            if remaining == 0 and path.suffix.lower() != ".json":
                receiver.log(f"スマホへ受け渡しました: {path.name}" + (f"(続きから {offset / 1024 ** 2:.0f} MB〜)" if offset else ""))

        def do_GET(self):
            self._handle("GET")

        def do_PUT(self):
            self._handle("PUT")

        def do_POST(self):
            self._handle("POST")

    return Handler


class _LimitedServer(ThreadingHTTPServer):
    """同時接続数に上限のあるHTTPサーバー."""

    daemon_threads = True

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._slots = threading.BoundedSemaphore(MAX_CONNECTIONS)

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            self.shutdown_request(request)  # 上限を超えた接続はすぐ切る
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._slots.release()
            raise

    def handle_error(self, request, client_address):
        # スマホ側の通信が切れただけ(外出先ではよくある)なら、何も出さない
        if isinstance(sys.exc_info()[1], ConnectionError):
            return
        super().handle_error(request, client_address)

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()


class ReceiverServer:
    def __init__(self, receiver: Receiver, agent: "Agent | None" = None):
        self.receiver = receiver
        self.agent = agent
        self.httpd: ThreadingHTTPServer | None = None
        self.address = ""   # いま待ち受けているアドレス("" は停止中)

    def wanted_address(self) -> str:
        """設定に従って、待ち受けるべきアドレスを返す。Tailscaleのみの設定で未接続なら空文字."""
        if self.receiver.config.get("listen") == "all":
            return "0.0.0.0"
        return tailscale_address()

    def start(self) -> bool:
        self.stop()
        address = self.wanted_address()
        if not address:
            return False
        self.httpd = _LimitedServer((address, int(self.receiver.config["port"])), make_handler(self.receiver, self.agent))
        self.address = address
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        return True

    def stop(self) -> None:
        if self.httpd is not None:
            self.httpd.shutdown()
            self.httpd.server_close()
            self.httpd = None
        self.address = ""


# ---------------------------------------------------------------- Tailscaleアドレス

def _is_tailscale_ip(address: str) -> bool:
    try:
        a, b = (int(x) for x in address.split(".")[:2])
    except ValueError:
        return False
    return a == 100 and 64 <= b <= 127


def tailscale_address() -> str:
    """このPCのTailscaleアドレス(100.x.y.z)を返す。見つからなければ空文字."""
    candidates = ["tailscale", r"C:\Program Files\Tailscale\tailscale.exe"]
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    for exe in candidates:
        try:
            out = subprocess.run([exe, "ip", "-4"], capture_output=True, text=True, timeout=5, creationflags=flags).stdout
        except (OSError, subprocess.SubprocessError, ValueError):
            continue
        for line in out.split():
            if _is_tailscale_ip(line.strip()):
                return line.strip()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            if _is_tailscale_ip(info[4][0]):
                return info[4][0]
    except OSError:
        pass
    return ""


def format_size(size: int) -> str:
    return f"{size / (1024 ** 3):.1f} GB"


# ---------------------------------------------------------------- 画面

class Runtime:
    """受信の待ち受けと取得係をまとめて動かす。画面が無くても動き、画面は build_panel() で後から付けられる."""

    def __init__(self, config: dict, log=None, script_path: Path = SCRIPT_PATH):
        self.config = config
        self.script_path = script_path
        self.lines: collections.deque = collections.deque(maxlen=500)   # 画面に出す「できごと」
        self.line_count = 0
        self._extra_log = log
        self.receiver = Receiver(config, log=self._log)
        self.agent = Agent(self.receiver, data_dir=script_path.parent / "rokuga_data")
        self.server = ReceiverServer(self.receiver, self.agent)
        self.address = ""           # このPCのTailscaleアドレス(見つからなければ空)
        self.status = "起動しています…"
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None

    def _log(self, message: str) -> None:
        line = f"{time.strftime('%H:%M:%S')}  {message}"
        self.lines.append(line)
        self.line_count += 1
        if self._extra_log is not None:
            self._extra_log(line)

    def start(self) -> None:
        """裏で動かし始める。Tailscaleがあとからつながったり、アドレスが変わったりしても追従する."""
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        if self.agent.core is None:
            self.agent.load()
        while not self._stop.is_set():
            self.check()
            self._stop.wait(10)

    def check(self) -> None:
        """待ち受けるべきアドレスが今と違っていたら、待ち受けを始め直す."""
        with self._lock:
            if self._stop.is_set():
                return
            self.address = tailscale_address()
            wanted = self.server.wanted_address()
            if self.server.address != wanted or (wanted and self.server.httpd is None):
                self._start_server()

    def restart(self) -> None:
        """ポートや待ち受ける範囲を変えたあとに呼ぶ."""
        with self._lock:
            if not self._stop.is_set():
                self.address = tailscale_address()
                self._start_server()

    def _start_server(self) -> None:
        try:
            if self.server.start():
                where = "すべてのネットワーク" if self.server.address == "0.0.0.0" else f"Tailscale {self.server.address}"
                self.status = f"受信待機中({where} / ポート {self.config['port']})。"
            else:
                self.status = "Tailscaleが接続されていないため、受信を待機できません。Tailscaleを起動すると自動で始まります。"
        except OSError as ex:
            self.status = f"受信を開始できません: {ex}(ポート番号を変えてみてください)"
        if self._stop.is_set():
            self.server.stop()      # 始めている間に止められた

    def stop(self) -> None:
        self._stop.set()
        self.server.stop()
        self.status = "待ち受けを止めています。"

    def busy(self) -> bool:
        """受信中・取得中か(更新してよいかの判断に使う)."""
        return (self.agent.thread is not None and self.agent.thread.is_alive()) or time.time() - self.receiver.last_activity < 60


def build_panel(parent, runtime: Runtime, embedded: bool = False, on_updated=None):
    """受信ソフトの画面を parent の中に作る。待ち受けそのものは runtime が受け持つ。

    embedded: ほかのソフトの画面(タブなど)に入れるときに True。
    on_updated: 更新でファイルを入れ替えたあとに呼ぶ関数(embedded のとき。呼ばれた側が読み込み直す)。
    戻り値の close() を呼ぶと、画面の更新を止める(待ち受けは止めない)。
    """
    import queue
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    config, receiver, agent = runtime.config, runtime.receiver, runtime.agent
    script_path = runtime.script_path
    jobs: "queue.Queue" = queue.Queue()      # 裏のスレッドから画面を触るときは、ここに積んで画面側で実行する
    state = {"closed": False, "seen": 0, "installing": False, "ticks": 0}

    def post(function) -> None:
        jobs.put(function)

    frame = ttk.Frame(parent, padding=12)
    frame.pack(fill="both", expand=True)
    frame.columnconfigure(1, weight=1)

    address_var = tk.StringVar(frame)
    folder_var = tk.StringVar(frame, value=config["folder"])
    folder_state_var = tk.StringVar(frame)
    port_var = tk.StringVar(frame, value=str(config["port"]))
    token_var = tk.StringVar(frame, value=config["token"])
    server_var = tk.StringVar(frame)
    listen_all_var = tk.BooleanVar(frame, value=config["listen"] == "all")
    agent_var = tk.StringVar(frame, value="取得係: 読み込み中…")
    update_var = tk.StringVar(frame, value=f"版: {APP_VERSION}")

    ttk.Label(frame, text="スマホのアプリ「録画便」の「設定」に、下の3つを入力してください。「QRコードを表示」を読み取れば、入力は不要です。",
              wraplength=640, justify="left").grid(row=0, column=0, columnspan=3, sticky="w", pady=(0, 8))
    ttk.Label(frame, text="PCのアドレス").grid(row=1, column=0, sticky="w")
    ttk.Entry(frame, textvariable=address_var, state="readonly").grid(row=1, column=1, sticky="ew", padx=6)
    ttk.Label(frame, text="ポート").grid(row=2, column=0, sticky="w")
    ttk.Entry(frame, textvariable=port_var, width=8).grid(row=2, column=1, sticky="w", padx=6)
    ttk.Label(frame, text="合言葉").grid(row=3, column=0, sticky="w")
    ttk.Entry(frame, textvariable=token_var, state="readonly").grid(row=3, column=1, sticky="ew", padx=6)
    ttk.Separator(frame).grid(row=4, column=0, columnspan=3, sticky="ew", pady=8)
    ttk.Label(frame, text="保存先フォルダ").grid(row=5, column=0, sticky="w")
    ttk.Entry(frame, textvariable=folder_var).grid(row=5, column=1, sticky="ew", padx=6)
    ttk.Label(frame, textvariable=folder_state_var).grid(row=6, column=1, sticky="w", padx=6)
    ttk.Checkbutton(frame, text="同じLAN内からの接続も受け付ける(通常はオフ。Tailscale経由だけで受け付けます)",
                    variable=listen_all_var, command=lambda: toggle_listen()).grid(row=7, column=0, columnspan=3, sticky="w", pady=(6, 0))
    ttk.Label(frame, textvariable=server_var, wraplength=580, justify="left").grid(row=8, column=0, columnspan=3, sticky="w", pady=(6, 0))
    ttk.Separator(frame).grid(row=9, column=0, columnspan=3, sticky="ew", pady=8)
    ttk.Label(frame, textvariable=agent_var, wraplength=480, justify="left").grid(row=10, column=0, columnspan=2, sticky="w")
    ttk.Label(frame, textvariable=update_var, wraplength=480, justify="left").grid(row=11, column=0, columnspan=2, sticky="w", pady=(8, 0))
    log_box = tk.Text(frame, height=8, state="disabled")
    log_box.grid(row=12, column=0, columnspan=3, sticky="nsew", pady=(8, 0))
    frame.rowconfigure(12, weight=1)

    def restart_server() -> None:
        threading.Thread(target=runtime.restart, daemon=True).start()    # Tailscaleへの問い合わせを含むので、画面を止めないよう裏で行う

    def toggle_listen() -> None:
        config["listen"] = "all" if listen_all_var.get() else "tailscale"
        save_config(config, script_path.with_name(CONFIG_PATH.name))
        restart_server()

    def apply_settings() -> None:
        try:
            port = int(port_var.get())
            if not (1024 <= port <= 65535):
                raise ValueError
        except ValueError:
            messagebox.showerror(APP_TITLE, "ポートは1024〜65535の数字で入力してください。", parent=frame)
            return
        port_changed = port != config["port"]
        config["folder"], config["port"] = folder_var.get().strip(), port
        save_config(config, script_path.with_name(CONFIG_PATH.name))
        if port_changed or runtime.server.httpd is None:
            restart_server()
        refresh()

    def choose_folder() -> None:
        chosen = filedialog.askdirectory(title="保存先フォルダを選ぶ", initialdir=folder_var.get() or None, parent=frame)
        if chosen:
            folder_var.set(os.path.normpath(chosen))
            apply_settings()

    def renew_token() -> None:
        if messagebox.askyesno(APP_TITLE, "合言葉を作り直しますか?\nスマホ側の設定も新しい合言葉に変える必要があります。", parent=frame):
            config["token"] = new_token()
            token_var.set(config["token"])
            save_config(config, script_path.with_name(CONFIG_PATH.name))

    def load_key() -> None:
        if agent.core is None:
            messagebox.showerror(APP_TITLE, "取得係が使えないため、鍵を読み込めません。\n" + agent.reason, parent=frame)
            return
        chosen = filedialog.askopenfilename(title="credentials.env を選ぶ", parent=frame)
        if not chosen:
            return
        try:
            text = Path(chosen).read_text(encoding="utf-8")
            result = agent.import_credentials(text)
        except (OSError, UnicodeDecodeError, ReceiverError) as ex:
            messagebox.showerror(APP_TITLE, f"鍵のファイルを読めませんでした({type(ex).__name__})。", parent=frame)
            return
        if result.get("ok"):
            messagebox.showinfo(APP_TITLE, "鍵を読み込みました。", parent=frame)
        else:
            messagebox.showerror(APP_TITLE, (result.get("error") or {}).get("message") or "鍵を読み込めませんでした。", parent=frame)
        refresh()

    def show_qr() -> None:
        """スマホの設定用のQRコードを、別のウィンドウに表示する."""
        address = runtime.address or (lan_address() if config.get("listen") == "all" else "")
        if not address:
            messagebox.showinfo(APP_TITLE, "このPCのアドレスが分からないため、QRコードを作れません。\nTailscaleを起動して接続してから、もう一度押してください。", parent=frame)
            return
        try:
            cells = qr_matrix(pairing_text(config, address).encode("utf-8"))
        except ValueError:
            messagebox.showerror(APP_TITLE, "設定が長すぎて、QRコードにできませんでした。スマホには手で入力してください。", parent=frame)
            return
        window = tk.Toplevel(frame)
        window.title("スマホ用QRコード(録画便)")
        window.resizable(False, False)
        scale, quiet = 8, 4
        side = (len(cells) + quiet * 2) * scale
        canvas = tk.Canvas(window, width=side, height=side, background="white", highlightthickness=0)
        canvas.pack(padx=16, pady=(16, 8))
        for r, row in enumerate(cells):
            for c, dark in enumerate(row):
                if dark:
                    x, y = (c + quiet) * scale, (r + quiet) * scale
                    canvas.create_rectangle(x, y, x + scale, y + scale, fill="black", outline="black")
        ttk.Label(window, justify="left", wraplength=side, text=(
            "スマホのアプリ「録画便」の「設定」→「QRコードで設定」で読み取ってください。\n"
            f"アドレス {address} / ポート {config['port']} と、合言葉が入っています。\n"
            "合言葉が含まれるので、ほかの人には見せないでください。")).pack(padx=16, pady=(0, 8))
        ttk.Button(window, text="閉じる", command=window.destroy).pack(pady=(0, 14))

    def check_update() -> None:
        """最新版を調べ、あれば確認のうえで入れ替えて、このソフトを読み込み直す(単体のときは起動し直す)."""
        if is_dev_checkout(script_path):
            messagebox.showinfo(APP_TITLE, "開発用のフォルダから起動しているため、自動更新は行いません。", parent=frame)
            return
        update_var.set(f"版: {APP_VERSION} / 最新版を確認しています…")
        update_button.state(["disabled"])

        def finish(text: str) -> None:
            update_var.set(text)
            update_button.state(["!disabled"])

        def work() -> None:
            try:
                found = find_update()
            except Exception as ex:
                message = f"版: {APP_VERSION} / 確認できませんでした({type(ex).__name__})。インターネット接続を確認してください。"
                post(lambda: finish(message))
                return
            post(lambda: decide(found))

        def decide(found: dict) -> None:
            # 0.6.8 以前からの更新では、同梱の pydtcpip が付いてこない(前の版の更新処理が知らないため)。
            # そのときは、同じ版をもう一度入れて、pydtcpip を足せるようにする
            repair = not found["newer"] and found["url"] and not bundled_package_present(script_path.parent)
            if not found["newer"] and not repair:
                finish(f"版: {APP_VERSION} / 最新の版です(公開中の最新: {found['tag'] or '不明'})。")
                return
            if repair:
                if runtime.busy():
                    finish(f"版: {APP_VERSION} / 受信中・取得中は入れ直せないので、終わってからもう一度押してください。")
                    return
                how = "読み込み直します" if embedded else "このソフトを起動し直します"
                if not messagebox.askyesno(APP_TITLE, f"最新の版ですが、同梱の pydtcpip がこのフォルダにありません。\n"
                                                      f"同じ版({found['tag']})を入れ直して pydtcpip を足し、{how}か?\n\n設定・合言葉・鍵はそのまま残ります。", parent=frame):
                    finish(f"版: {APP_VERSION} / 最新の版です。pydtcpip が足りていません(入れ直していません)。")
                    return
                update_var.set(f"版: {APP_VERSION} / {found['tag']} をダウンロードしています…")
                threading.Thread(target=lambda: install(found), daemon=True).start()
                return
            if not found["url"]:
                finish(f"版: {APP_VERSION} / 新しい版 {found['tag']} がありますが、PC用のファイルが添付されていません。")
                return
            if runtime.busy():
                finish(f"版: {APP_VERSION} / 新しい版 {found['tag']} があります。受信中・取得中は更新できないので、終わってからもう一度押してください。")
                return
            how = "読み込み直します" if embedded else "このソフトを起動し直します"
            if not messagebox.askyesno(APP_TITLE, f"新しい版 {found['tag']} があります。更新して、{how}か?\n\n設定・合言葉・鍵はそのまま残ります。", parent=frame):
                finish(f"版: {APP_VERSION} / 新しい版 {found['tag']} があります(更新していません)。")
                return
            update_var.set(f"版: {APP_VERSION} / {found['tag']} をダウンロードしています…")
            threading.Thread(target=lambda: install(found), daemon=True).start()

        def install(found: dict) -> None:
            try:
                written = apply_update(_http_get(found["url"], 20 * 1024 * 1024), script_path)
            except UpdateError as ex:
                message = f"版: {APP_VERSION} / 更新できませんでした: {ex}"
                post(lambda: finish(message))
                return
            except Exception as ex:
                message = f"版: {APP_VERSION} / 更新できませんでした({type(ex).__name__})。"
                post(lambda: finish(message))
                return
            post(lambda: restart(found, written))

        def restart(found: dict, written: list) -> None:
            if embedded:
                messagebox.showinfo(APP_TITLE, f"{found['tag']} に更新しました({len(written)} 個のファイル)。読み込み直します。", parent=frame)
                if on_updated is not None:
                    on_updated()
                return
            messagebox.showinfo(APP_TITLE, f"{found['tag']} に更新しました({len(written)} 個のファイル)。起動し直します。", parent=frame)
            runtime.stop()
            try:
                subprocess.Popen([sys.executable, str(script_path), *sys.argv[1:]], close_fds=True)
            except OSError:
                messagebox.showwarning(APP_TITLE, "自動では起動し直せませんでした。このソフトをもう一度起動してください。", parent=frame)
            frame.winfo_toplevel().destroy()

        threading.Thread(target=work, daemon=True).start()

    def install_libs() -> None:
        if not messagebox.askyesno(APP_TITLE, "取得係に必要なライブラリ(aiohttp など。pydtcpip 本体はこのソフトに同梱)を、このソフトを動かしているPythonにインストールします。\n"
                                              "インターネットからダウンロードするので、数分かかることがあります。続けますか?", parent=frame):
            return
        install_button.state(["disabled"])
        agent_var.set("取得係: ライブラリをインストールしています…(数分かかることがあります)")
        state["installing"] = True

        def work() -> None:
            ok, detail = install_libraries()
            if ok:
                agent.load()
            post(lambda: done(ok, detail))

        def done(ok: bool, detail: str) -> None:
            state["installing"] = False
            if ok and agent.core is not None:
                messagebox.showinfo(APP_TITLE, "インストールできました。取得係が使えます。", parent=frame)
            elif ok:
                messagebox.showwarning(APP_TITLE, "インストールは終わりましたが、取得係を読み込めませんでした。\n\n" + agent.reason, parent=frame)
            else:
                messagebox.showerror(APP_TITLE, "インストールできませんでした。\n\n" + detail, parent=frame)
            refresh()

        threading.Thread(target=work, daemon=True).start()

    def refresh() -> None:
        address_var.set(runtime.address or "(Tailscaleのアドレスが見つかりません。Tailscaleを起動してください)")
        keep_open = "アプリを起動している間、待ち受けます。" if embedded else "このウィンドウを開いたままにしてください。"
        server_var.set(runtime.status + (keep_open if runtime.status.startswith("受信待機中") else ""))
        ping = receiver.ping()
        if ping["folder_ok"]:
            folder_state_var.set(f"保存できます(空き {format_size(ping['free'])})")
        elif config["folder"]:
            folder_state_var.set("フォルダが見つかりません。外付けHDDの接続を確認してください")
        else:
            folder_state_var.set("保存先フォルダを選んでください")
        if state["installing"]:
            return      # インストール中の表示を上書きしない
        install_button.state(["!disabled"] if agent.core is None and agent.reason != "読み込み中です" else ["disabled"])
        if agent.core is None:
            agent_var.set("取得係(外出先からこのPCに取得させる機能): 使えません。" + agent.reason)
        elif not agent.has_credentials():
            agent_var.set("取得係: 鍵がまだありません。「鍵を読み込む」で credentials.env を選んでください。")
        else:
            source, key_dir = agent.key_source()
            where = f"鍵は、このPCに元からあるもの({key_dir})を使います。" if source == "shared" else "鍵は、このソフトで読み込んだものを使います。"
            agent_var.set("取得係: 使えます。スマホの「自宅PC経由で検索」から、このPCにレコーダーの録画を取得させられます。" + where)

    def tick() -> None:
        if state["closed"]:
            return
        try:
            while True:
                try:
                    job = jobs.get_nowait()
                except queue.Empty:
                    break
                job()
            if runtime.line_count != state["seen"]:
                state["seen"] = runtime.line_count
                log_box.configure(state="normal")
                log_box.delete("1.0", "end")
                log_box.insert("end", "\n".join(runtime.lines) + "\n")
                log_box.see("end")
                log_box.configure(state="disabled")
            state["ticks"] += 1
            if state["ticks"] % 4 == 1:
                refresh()
            frame.after(500, tick)
        except tk.TclError:
            state["closed"] = True      # 画面が閉じられた

    ttk.Button(frame, text="QRコードを表示", command=show_qr).grid(row=1, column=2, sticky="e")
    ttk.Button(frame, text="適用", command=apply_settings).grid(row=2, column=2, sticky="e")
    ttk.Button(frame, text="作り直す", command=renew_token).grid(row=3, column=2, sticky="e")
    ttk.Button(frame, text="参照…", command=choose_folder).grid(row=5, column=2, sticky="e")
    ttk.Button(frame, text="適用", command=apply_settings).grid(row=6, column=2, sticky="e")
    agent_buttons = ttk.Frame(frame)
    agent_buttons.grid(row=10, column=2, sticky="e")
    install_button = ttk.Button(agent_buttons, text="ライブラリを入れる", command=install_libs)
    install_button.pack(fill="x")
    ttk.Button(agent_buttons, text="鍵を読み込む…", command=load_key).pack(fill="x", pady=(4, 0))
    update_button = ttk.Button(frame, text="アップデートを確認", command=check_update)
    update_button.grid(row=11, column=2, sticky="e", pady=(8, 0))

    tick()

    class Panel:
        widget = frame

        @staticmethod
        def close() -> None:
            state["closed"] = True

    return Panel


def run_gui(config: dict) -> None:
    import tkinter as tk

    runtime = Runtime(config)
    root = tk.Tk()
    root.title(APP_TITLE)
    root.geometry("700x680")
    runtime.start()
    panel = build_panel(root, runtime)
    if os.environ.get("DIGA_RECEIVER_GUI_SELFTEST"):
        root.after(1500, root.destroy)
    root.mainloop()
    panel.close()
    runtime.stop()


def run_console(config: dict) -> None:
    runtime = Runtime(config, log=lambda line: print(line, flush=True))
    runtime.agent.load()
    agent = runtime.agent
    print("取得係: " + ("使えます" if agent.core is not None else "使えません。" + agent.reason)
          + (f" / 鍵: {agent.key_source()[1] or 'なし'}" if agent.core is not None else ""), flush=True)
    print(f"ポート {config['port']} / 合言葉 {config['token']} / 保存先: {config['folder'] or '(未設定)'}", flush=True)
    runtime.start()
    shown = ""
    try:
        while True:
            if runtime.status != shown:
                shown = runtime.status
                print(shown, flush=True)
            time.sleep(1)
    except KeyboardInterrupt:
        runtime.stop()


def main() -> None:
    config = load_config()
    args = sys.argv[1:]
    if "--folder" in args:
        config["folder"] = args[args.index("--folder") + 1]
        save_config(config)
    if "--listen-all" in args:
        config["listen"] = "all"
    if "--nogui" in args:
        run_console(config)
    else:
        run_gui(config)


if __name__ == "__main__":
    main()
