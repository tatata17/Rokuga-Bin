"""Android bridge for the DIGA mobile client. Stream-only: never invokes GET Move."""
from __future__ import annotations

import asyncio
import collections
import csv
import hashlib
import json
import logging
import logging.handlers
import os
import re
import shutil
import threading
import time
import traceback
from pathlib import Path
from typing import Any

# Android wheels of cryptography ship without OpenSSL's legacy provider; only AES is used here.
os.environ.setdefault("CRYPTOGRAPHY_OPENSSL_NO_LEGACY", "1")

from pydtcpip import Container, DLNAClient, DTCPClient, Recording
from pydtcpip.errors import DTCPError
from pydtcpip.events import MediaInfoReceived, TransferProgressed, TransferStarted
from pydtcpip.operations import ResourceSelectionError, select_resource
from pydtcpip.sinks import FileSink
from pydtcpip.store import DeviceStore


_LOG = logging.getLogger("diga_mobile")
_CANCEL_NAME = "cancel.request"
_PROGRESS_NAME = "transfer_progress.json"
_HISTORY_NAME = "history.jsonl"

# 鍵(credentials.env)とSRMを置くフォルダ。None なら data_dir の中の pydtcpip フォルダを使う。
# PC受信ソフトの取得係が、PCに元からある鍵の場所(pydtcpipの標準の場所)をそのまま使うときに差し替える。
CREDENTIALS_DIR: Path | None = None


def _paths(data_dir: str) -> tuple[Path, Path]:
    root = Path(data_dir)
    root.mkdir(parents=True, exist_ok=True)
    log_path = root / "diga-mobile.log"
    if not _LOG.handlers:
        handler = logging.handlers.RotatingFileHandler(log_path, maxBytes=2_000_000, backupCount=3, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
        _LOG.addHandler(handler)
        _LOG.setLevel(logging.INFO)
    return root, log_path


def _history_add(root: Path, **record: Any) -> None:
    """取得・送信が終わった録画を1行ずつ記録する(スマホから消した録画もCSVに出せるようにするため)."""
    record["time"] = time.strftime("%Y-%m-%d %H:%M:%S")
    try:
        with open(root / _HISTORY_NAME, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
    except OSError:
        _LOG.exception("stage=history write failed")


def _history_load(root: Path) -> dict[str, dict[str, Any]]:
    """記録をファイル名ごとにまとめる."""
    merged: dict[str, dict[str, Any]] = {}
    try:
        lines = (root / _HISTORY_NAME).read_text(encoding="utf-8").splitlines()
    except OSError:
        return merged
    for line in lines:
        try:
            record = json.loads(line)
            name = record["name"]
        except (ValueError, KeyError, TypeError):
            continue
        entry = merged.setdefault(name, {"name": name, "title": "", "date": "", "channel": "", "duration": "",
                                         "size": 0, "recording_id": "", "fetched_at": "", "pc_sent": False, "pc_time": ""})
        for key in ("title", "date", "channel", "duration", "size", "recording_id"):
            if record.get(key):
                entry[key] = record[key]
        if record.get("event") == "fetch" and not entry["fetched_at"]:
            entry["fetched_at"] = record.get("time", "")
        if record.get("pc"):
            entry["pc_sent"] = True
            entry["pc_time"] = record.get("time", "")
    return merged


def _result(ok: bool, **kwargs: Any) -> str:
    return json.dumps({"ok": ok, **kwargs}, ensure_ascii=False, default=str)


def _safe_error(ex: BaseException) -> dict[str, str]:
    return {"type": type(ex).__name__, "message": str(ex)[:1200], "traceback": traceback.format_exc()[-12000:]}


def _recording_entry(rec: Recording) -> dict[str, Any]:
    original = None
    try:
        original = rec.original_resource
    except Exception:
        pass
    size = None
    duration = rec.duration
    if original is not None:
        size = getattr(original, "cleartext_size", None) or getattr(original, "size", None)
        duration = duration or getattr(original, "duration", None)
    if size is None and rec.resources:
        sizes = [getattr(r, "cleartext_size", None) or getattr(r, "size", None) or 0 for r in rec.resources]
        size = max(sizes) if sizes else None
        duration = duration or getattr(rec.resources[0], "duration", None)
    copies = None
    try:
        pv = rec.protection.remaining_copy_count
        if pv.status == "known":
            copies = pv.value
    except Exception:
        pass
    quality = None
    if original is None and rec.resources:
        eligible = []
        for resource in rec.resources:
            protocol = getattr(resource, "protocol_info", None)
            variant = getattr(resource, "variant", None)
            if getattr(protocol, "is_dtcp", None) is False or (variant is not None and getattr(variant, "is_move_only", False)):
                continue
            eligible.append(resource)
        if eligible:
            best = max(eligible, key=lambda r: getattr(r, "cleartext_size", None) or getattr(r, "size", None) or 0)
            resolution = getattr(best, "resolution", None)
            bitrate = getattr(best, "bitrate", None)
            if resolution and "x" in str(resolution):
                height = str(resolution).rsplit("x", 1)[-1].strip()
                if height.isdigit(): quality = f"{height}p"
            if quality is None and bitrate: quality = f"{bitrate * 8 / 1_000_000:.0f}Mbps"
    return {
        "kind": "recording", "id": rec.id, "title": rec.title, "date": rec.date,
        "duration": duration, "channel": rec.channel_name, "size": size,
        "copies": copies, "original": original is not None,
        "quality": quality, "resource_count": len(rec.resources),
    }


def _choose_resource(recording: Recording):
    try:
        target = select_resource(recording)
        return target, recording.resources.index(target) + 1, False
    except ResourceSelectionError:
        candidates = []
        for i, resource in enumerate(recording.resources):
            protocol = getattr(resource, "protocol_info", None)
            variant = getattr(resource, "variant", None)
            if getattr(protocol, "is_dtcp", None) is False:
                continue
            if variant is not None and getattr(variant, "is_move_only", False):
                continue
            candidates.append((i + 1, resource))
        if not candidates:
            raise
        index, target = max(candidates, key=lambda pair: getattr(pair[1], "cleartext_size", None) or getattr(pair[1], "size", None) or 0)
        return target, index, True


def discover(data_dir: str) -> str:
    root, _ = _paths(data_dir)
    _LOG.info("stage=discover start")
    try:
        async def run():
            async with DLNAClient(timeout=12.0) as dlna:
                servers = await dlna.discover(timeout=5.0)
                return [{"name": s.description.friendly_name, "manufacturer": s.description.manufacturer,
                         "model": s.description.model_name, "location": s.description.location,
                         "profile": s.profile.name, "unverified": bool(s.profile.is_unverified)} for s in servers]
        rows = asyncio.run(run())
        _LOG.info("stage=discover complete count=%d", len(rows))
        return _result(True, servers=rows)
    except Exception as ex:
        _LOG.exception("stage=discover failed")
        return _result(False, error=_safe_error(ex))


def browse(data_dir: str, location: str, object_id: str) -> str:
    _paths(data_dir)
    _LOG.info("stage=browse start object_id=%s", object_id)
    try:
        async def run():
            async with DLNAClient(timeout=15.0) as dlna:
                server = await dlna.get_server(location)
                last = None
                for attempt in range(3):
                    try:
                        objects = await server.browse_all(object_id)
                        break
                    except Exception as ex:
                        last = ex
                        if attempt < 2:
                            await asyncio.sleep(2)
                else:
                    raise RuntimeError(str(last))
                rows = []
                for obj in objects:
                    if isinstance(obj, Container):
                        rows.append({"kind": "container", "id": obj.id, "title": obj.title,
                                     "child_count": obj.child_count})
                    elif isinstance(obj, Recording):
                        rows.append(_recording_entry(obj))
                return rows
        rows = asyncio.run(run())
        _LOG.info("stage=browse complete count=%d", len(rows))
        return _result(True, entries=rows)
    except Exception as ex:
        _LOG.exception("stage=browse failed")
        return _result(False, error=_safe_error(ex))


def _detect_ts_layout(fh, size):
    head = fh.read(1 << 16)
    if len(head) < 188 * 8:
        return None
    for packet_size in (188, 192):
        for base in range(packet_size):
            if base + packet_size * 7 >= len(head):
                break
            if not all(head[base + packet_size * k] == 0x47 for k in range(8)):
                continue
            mid = size // 2
            mid -= (mid - base) % packet_size
            fh.seek(mid)
            probe = fh.read(packet_size * 4)
            n = len(probe) // packet_size
            if n >= 2 and all(probe[packet_size * k] == 0x47 for k in range(n)):
                return packet_size, base
    return None


class _Readable:
    """読み出すファイル。パスで開くか、画面側(Kotlin)が開いて渡したファイル記述子から読む。

    記述子は、Androidのフォルダ選択で選んだ保存先(外付けHDDなど)の中のファイル用。
    そこはパスでは開けないので、開くのは画面側、読むのはこちら、と分担している。
    """

    def __init__(self, name: str, path: Path | None = None, fd: int = -1):
        self.name, self.path, self.fd = name, path, fd

    @classmethod
    def of(cls, source: "Path | _Readable") -> "_Readable":
        return source if isinstance(source, _Readable) else cls(source.name, path=source)

    def size(self) -> int:
        return self.path.stat().st_size if self.path is not None else os.fstat(self.fd).st_size

    def open(self):
        if self.path is not None:
            return open(self.path, "rb")
        return os.fdopen(os.dup(self.fd), "rb")  # 複製を開くので、閉じても元の記述子は生きている


class _FdSink:
    """選んだ保存先フォルダの中のファイルへ、渡されたファイル記述子で直接書く。

    ファイルの作成・確定時の名前変更・失敗時の削除は画面側(Kotlin)が行う。
    """

    def __init__(self, fd: int):
        self._fh = os.fdopen(fd, "wb", buffering=1024 * 1024)

    async def write(self, chunk: bytes) -> None:
        await asyncio.to_thread(self._fh.write, chunk)

    def _sync(self) -> None:
        self._fh.flush()
        try:
            os.fsync(self._fh.fileno())
        except OSError:
            pass  # 同期に対応していない保存先でも、書き込み自体は済んでいる

    async def persist(self) -> None:
        await asyncio.to_thread(self._sync)

    def close(self) -> None:
        try:
            self._fh.close()
        except (OSError, ValueError):
            pass

    async def discard(self) -> None:
        self.close()

    async def commit(self) -> None:
        self.close()


def _close_fd(fd: int) -> None:
    if fd >= 0:
        try:
            os.close(fd)
        except OSError:
            pass


def _verify_ts(source: "Path | _Readable", expected_seconds: float | None) -> list[str]:
    readable = _Readable.of(source)
    size = readable.size()
    packets = sync_errors = tei_errors = cc_errors = 0
    last_cc = {}
    first_pcr = last_pcr = None
    with readable.open() as fh:
        layout = _detect_ts_layout(fh, size)
        if layout is None:
            return ["検証: TSの形式を判定できませんでした（検証をスキップしました）"]
        packet_size, sync_offset = layout
        fh.seek(sync_offset)
        while True:
            buf = fh.read(packet_size * 8192)
            if not buf:
                break
            count = len(buf) // packet_size
            for i in range(count):
                off = i * packet_size
                if buf[off] != 0x47:
                    sync_errors += 1
                    continue
                packets += 1
                tei = buf[off + 1] & 0x80
                pid = ((buf[off + 1] & 0x1F) << 8) | buf[off + 2]
                afc = (buf[off + 3] >> 4) & 0x03
                cc = buf[off + 3] & 0x0F
                if tei:
                    tei_errors += 1
                if pid != 0x1FFF:
                    if afc in (2, 3) and buf[off + 4] >= 1 and (buf[off + 5] & 0x80):
                        last_cc.pop(pid, None)
                    if afc in (1, 3):
                        prev = last_cc.get(pid)
                        if prev is not None and cc != (prev + 1) & 0x0F and cc != prev:
                            cc_errors += 1
                        last_cc[pid] = cc
                    if afc in (2, 3) and buf[off + 4] >= 7 and (buf[off + 5] & 0x10):
                        base = ((buf[off + 6] << 25) | (buf[off + 7] << 17) | (buf[off + 8] << 9)
                                | (buf[off + 9] << 1) | (buf[off + 10] >> 7))
                        if first_pcr is None:
                            first_pcr = base
                        last_pcr = base
    problems = []
    if sync_errors: problems.append(f"同期バイト異常 {sync_errors} 件")
    if tei_errors: problems.append(f"エラーパケット {tei_errors} 件")
    if cc_errors: problems.append(f"パケット欠落の疑い {cc_errors} 件")
    duration = (last_pcr - first_pcr) / 90000.0 if first_pcr is not None and last_pcr is not None and last_pcr > first_pcr else None
    if duration is not None and expected_seconds:
        if abs(duration - expected_seconds) > max(15.0, expected_seconds * 0.05):
            problems.append(f"長さが合いません (取得 {duration / 60:.0f} 分 / 番組 {expected_seconds / 60:.0f} 分)")
    if problems:
        return ["検証: " + "、".join(problems) + " — ファイルは保存してあります"]
    if duration is not None:
        return [f"検証OK: 長さ {int(duration) // 60} 分 {int(duration) % 60} 秒 / 欠落なし ({packets} パケット)"]
    return [f"検証: 欠落なし ({packets} パケット)。長さは判定できませんでした"]


async def _stream_save(client: DTCPClient, target, destination: Path, data_dir: Path, uploader=None, sink=None) -> int:
    """録画を受信する。uploader があれば、届いた分から自宅PCへも送る。

    uploader.direct が真のときはスマホには保存せず、メモリ経由でPCへ直接送る。
    """
    direct = uploader is not None and uploader.direct
    fd_mode = sink is not None
    if not direct and sink is None:
        if destination.exists():
            raise FileExistsError(f"保存先に同じ名前のファイルがあります: {destination.name}")
        sink = FileSink(destination)
        sink.pending_path.unlink(missing_ok=True)
    digest = hashlib.sha256() if uploader is not None else None
    expected = getattr(target, "cleartext_size", None)
    cap = expected * 3 + 256 * 1024 * 1024 if expected else None
    total = expected or getattr(target, "size", None)
    progress_path = data_dir / _PROGRESS_NAME
    state = {"last": 0.0, "written": 0}

    async def on_event(event):
        nonlocal total
        if isinstance(event, MediaInfoReceived) and event.method == "GET":
            media = event.media_info
            chunked = any(n.lower() == "transfer-encoding" and "chunked" in v.lower() for n, v in media.headers.items())
            if expected is None and media.content_length is None and not chunked:
                raise DTCPError("機器から受信完了を判断する情報が返されませんでした")
        if isinstance(event, TransferStarted):
            total = event.total_content_bytes or total
        if isinstance(event, TransferProgressed):
            now = time.monotonic()
            if now - state["last"] >= 0.4 or (total and event.written_bytes >= total):
                state["last"] = now
                snapshot = {"written": event.written_bytes, "total": total}
                if uploader is not None:
                    snapshot["sent"] = uploader.sent
                progress_path.write_text(json.dumps(snapshot), encoding="utf-8")

    async def write_cb(chunk: bytes):
        if (data_dir / _CANCEL_NAME).exists():
            raise asyncio.CancelledError("ユーザー操作で中断されました")
        state["written"] += len(chunk)
        if cap is not None and state["written"] > cap:
            raise DTCPError("機器の申告サイズを大きく超えたため中止しました")
        if digest is not None:
            digest.update(chunk)
        if not direct:
            await sink.write(chunk)
            return
        # 直接送信: メモリに積み、PCへの送信が追いつくまでレコーダーからの受信を待たせる
        uploader.feed(chunk)
        while uploader.buffered > _PC_DIRECT_BUFFER:
            if uploader.error or uploader.cancelled or not uploader.is_alive():
                break
            if (data_dir / _CANCEL_NAME).exists():
                raise asyncio.CancelledError("ユーザー操作で中断されました")
            await asyncio.sleep(0.05)
        if uploader.cancelled:
            raise asyncio.CancelledError("ユーザー操作で中断されました")
        if uploader.error:
            raise _PcError("PCへ送れなくなったため取得を中止しました: " + uploader.error)

    try:
        written = await client.stream(target, write_cb, on_event=on_event)
        if written == 0 or (expected is not None and written < expected):
            raise DTCPError("受信データが機器の申告サイズより短く、録画全体を取得できていない可能性があります")
        if sink is not None:
            await sink.persist()
    except BaseException:
        if uploader is not None:
            uploader.abort()
        if sink is not None:
            await sink.discard()
        raise
    if sink is not None:
        task = asyncio.create_task(sink.commit())
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            await task
    if uploader is not None:
        uploader.finish_input(written, digest.hexdigest(), None if (direct or fd_mode) else destination)
    return written


def save(data_dir: str, location: str, recording_id: str, output_path: str, write_sidecar: bool = True,
         pc_mode: str = "", pc_host: str = "", pc_port: str = "", pc_token: str = "", pc_delete: bool = False,
         out_fd: int = -1, read_fd: int = -1) -> str:
    """録画を取得する。

    pc_mode: "" = スマホに保存するだけ / "tee" = 保存しながら自宅PCへ送る / "direct" = 保存せずPCへ直接送る。
    pc_delete: "tee" のとき、PC側で内容の一致を確認できたらスマホ側のファイルを消す。
    out_fd / read_fd: 選んだ保存先フォルダへ直接保存するときに、画面側が開いて渡す書き込み用・読み戻し用の記述子。
        このとき output_path はファイル名だけを表し、確定時の名前変更や削除は画面側が行う。記述子はここで必ず閉じる。
    """
    import http.client
    root, _ = _paths(data_dir)
    destination = Path(output_path)
    fd_mode = out_fd >= 0 and pc_mode != "direct"
    sink = None
    if fd_mode:
        sink = _FdSink(out_fd)
    else:
        _close_fd(out_fd)
        destination.parent.mkdir(parents=True, exist_ok=True)
    (root / _CANCEL_NAME).unlink(missing_ok=True)
    (root / _PROGRESS_NAME).write_text(json.dumps({"written": 0, "total": None}), encoding="utf-8")
    pc_mode = pc_mode if pc_mode in ("tee", "direct") else ""
    direct = pc_mode == "direct"
    link = None
    uploader = None
    pc_free = 0
    temp_sidecar = None
    _LOG.info("stage=save start recording_id=%s pc_mode=%s", recording_id, pc_mode or "none")
    try:
        if pc_mode:
            # 取得を始める前に、PCに届くか・保存先が使えるかを確かめる
            link = _PcLink(pc_host, pc_port, pc_token)
            try:
                state = _pc_check(link.request("GET", "/ping", {}, timeout=15.0))
            except (OSError, http.client.HTTPException) as ex:
                raise _PcError(_pc_network_message(ex)) from None
            if not state.get("folder_ok"):
                raise _PcError(str(state.get("message") or "PC側の保存先フォルダが見つかりません"))
            pc_free = int(state.get("free") or 0)
            if direct:
                uploader = _PcLiveUploader(link, root, destination.name)
            elif fd_mode:
                if read_fd < 0:
                    raise _PcError("保存先のファイルを読み戻せないため、保存しながら送る方式は使えません")
                uploader = _PcLiveUploader(link, root, destination.name, file_obj=os.fdopen(os.dup(read_fd), "rb"))
            else:
                uploader = _PcLiveUploader(link, root, destination.name, FileSink(destination).pending_path)
        async def run():
            store = DeviceStore(CREDENTIALS_DIR if CREDENTIALS_DIR is not None else root / "pydtcpip")
            credentials = store.load_credentials()
            async with DLNAClient(timeout=30.0) as dlna:
                server = await dlna.get_server(location)
                recording = await server.get_metadata(recording_id)
                if not isinstance(recording, Recording):
                    raise RuntimeError("指定されたIDは録画ではありません")
                target, resource_index, fallback = _choose_resource(recording)
                size_hint = getattr(target, "cleartext_size", None) or getattr(target, "size", None)
                if not direct and size_hint:
                    phone_free = None
                    if fd_mode:
                        try:
                            stats = os.fstatvfs(out_fd)
                            phone_free = stats.f_bavail * stats.f_frsize
                        except OSError:
                            pass  # 空きを調べられない保存先では、確認を省いてそのまま進む
                    else:
                        phone_free = shutil.disk_usage(destination.parent).free
                    if phone_free is not None and phone_free < size_hint + 64 * 1024 * 1024:
                        where = "保存先" if fd_mode else "スマホ"
                        raise _PcError(f"{where}の空き容量が足りません（必要 約{size_hint / 1024 ** 3:.1f} GB / 空き {phone_free / 1024 ** 3:.1f} GB）")
                if uploader is not None:
                    if size_hint and pc_free < size_hint + 64 * 1024 * 1024:
                        raise _PcError("PC側の保存先の空き容量が足りません")
                    uploader.start()
                async with DTCPClient(credentials, srm=store.load_srm(), on_srm_update=store.save_srm) as client:
                    written = await _stream_save(client, target, destination, root, uploader, sink)
                return recording, resource_index, fallback, written
        recording, resource_index, fallback, written = asyncio.run(run())
        pc = None
        if uploader is not None:
            uploader.join()  # 残りの送信と、PC側での内容照合が終わるまで待つ
            if direct and uploader.cancelled:
                raise _PcCancelled("ユーザー操作で中断されました")
            if direct and not uploader.done:
                raise _PcError("PCへ送りきれませんでした: " + (uploader.error or "原因不明"))
            pc = {"sent": uploader.done, "deleted": False,
                  "message": "" if uploader.done else ("中断しました" if uploader.cancelled else (uploader.error or "原因不明"))}
        expected = None
        try:
            raw = getattr(recording, "duration", None)
            if raw and ":" in str(raw):
                parts = [float(x) for x in str(raw).split(":")]
                expected = sum(v * (60 ** i) for i, v in enumerate(reversed(parts)))
        except Exception:
            pass
        if direct:
            report = ["検証: PCへ直接送ったため、TSの簡易検査は行っていません（PC側で内容の一致は確認済み）"]
        elif fd_mode:
            report = (_verify_ts(_Readable(destination.name, fd=read_fd), expected) if read_fd >= 0
                      else ["検証: 保存先のファイルを読み戻せないため、TSの簡易検査は行っていません"])
        else:
            report = _verify_ts(destination, expected)
        sidecar_path = None
        sidecar_text = ""
        if write_sidecar:
            sidecar = {
                "schema": 1, "title": recording.title, "program_name": recording.title,
                "date": recording.date, "broadcast_date": recording.date,
                "duration": recording.duration, "channel": recording.channel_name,
                "recording_id": recording.id, "resource_index": resource_index,
                "fallback_resource": fallback, "saved_bytes": written,
                "verification": report, "source_location": location,
            }
            sidecar_text = json.dumps(sidecar, ensure_ascii=False, indent=2, default=str)
            if direct or fd_mode:
                # PCへ送るための一時ファイル。選んだ保存先フォルダへは、画面側が sidecar_text を書く
                temp_sidecar = root / "pc_tmp" / (destination.name + ".diga.json")
                temp_sidecar.parent.mkdir(parents=True, exist_ok=True)
                sidecar_path = temp_sidecar
            else:
                sidecar_path = destination.with_suffix(destination.suffix + ".diga.json")
            sidecar_path.write_text(sidecar_text, encoding="utf-8")
        if pc is not None and pc["sent"]:
            if sidecar_path is not None:
                try:
                    _pc_send_one(link, root, sidecar_path, 0, sidecar_path.stat().st_size)
                except (_PcError, _PcCancelled) as ex:
                    pc["sent"] = direct  # 直接送信ではTS本体は届いているので成功扱いのまま注記する
                    pc["message"] = f"番組情報(.diga.json)を送れませんでした: {ex}"
            if pc_mode == "tee" and pc_delete and pc["sent"] and not fd_mode:  # 選んだ保存先のファイルは画面側が消す
                destination.unlink(missing_ok=True)
                if sidecar_path is not None:
                    sidecar_path.unlink(missing_ok=True)
                pc["deleted"] = True
        _LOG.info("stage=save complete bytes=%d resource=%d fallback=%s pc=%s", written, resource_index, fallback,
                  json.dumps(pc, ensure_ascii=False) if pc is not None else "none")
        _history_add(root, event="fetch", name=destination.name, title=recording.title, date=recording.date,
                     channel=recording.channel_name, duration=recording.duration, size=written,
                     recording_id=recording.id, pc=bool(pc is not None and pc["sent"]))
        final = {"written": written, "total": written, "done": True}
        (root / _PROGRESS_NAME).write_text(json.dumps(final), encoding="utf-8")
        return _result(True, path="" if (direct or fd_mode) else str(destination), written=written,
                       resource_index=resource_index, fallback=fallback, verification=report, title=recording.title, pc=pc,
                       name=destination.name, sidecar_text=sidecar_text if fd_mode else "")
    except _PcCancelled as ex:
        _LOG.warning("stage=save cancelled during pc send")
        return _result(False, cancelled=True, error={"type": "中断", "message": str(ex), "traceback": ""})
    except _PcError as ex:
        _LOG.warning("stage=save stopped: %s", ex)
        return _result(False, error={"type": "エラー", "message": str(ex), "traceback": ""})
    except BaseException as ex:
        _LOG.exception("stage=save failed")
        return _result(False, error=_safe_error(ex))
    finally:
        if sink is not None:
            sink.close()
        _close_fd(read_fd)
        if uploader is not None and uploader.is_alive():
            uploader.abort()
            uploader.join(timeout=60)
        if link is not None:
            link.close()
        if temp_sidecar is not None:
            temp_sidecar.unlink(missing_ok=True)
        (root / _CANCEL_NAME).unlink(missing_ok=True)


def cancel(data_dir: str) -> str:
    root, _ = _paths(data_dir)
    (root / _CANCEL_NAME).write_text("cancel", encoding="ascii")
    _LOG.warning("stage=cancel requested")
    return _result(True)


def progress(data_dir: str) -> str:
    root, _ = _paths(data_dir)
    p = root / _PROGRESS_NAME
    try:
        return p.read_text(encoding="utf-8")
    except OSError:
        return json.dumps({"written": 0, "total": None})


def fetched_keys(data_dir: str) -> str:
    """これまでに取得が終わった録画の目印(「録画のID|タイトル」)の一覧。

    録画の一覧で「取得済み」の印を付け、「すべて選択」で同じ録画を二度取得しないために使う。
    記録(history.jsonl)はアップデートしても残るので、保存リストが空になっていても分かる。
    """
    root, _ = _paths(data_dir)
    keys: set[str] = set()
    try:
        lines = (root / _HISTORY_NAME).read_text(encoding="utf-8").splitlines()
    except OSError:
        lines = []
    for line in lines:
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict) and record.get("event") == "fetch" and record.get("recording_id"):
            keys.add(f"{record['recording_id']}|{record.get('title') or ''}")
    return json.dumps(sorted(keys), ensure_ascii=False)


def history_names(data_dir: str) -> str:
    """記録に番組情報が残っているファイル名の一覧(画面側が、番組情報ファイルを読む必要があるか決めるのに使う)."""
    root, _ = _paths(data_dir)
    return json.dumps([name for name, entry in _history_load(root).items() if entry.get("title")], ensure_ascii=False)


def scan_saved(data_dir: str, recordings_dir: str, listing_json: str = "") -> str:
    """保存済みの録画を一覧にする。

    listing_json: 選んだ保存先フォルダの中身。画面側が調べて
        [{"name", "size", "modified", "uri", "sidecar"(番組情報の中身。無ければ省略)}] の形で渡す。
    """
    root, _ = _paths(data_dir)
    folder = Path(recordings_dir)
    rows = []
    history = _history_load(root)
    for path in sorted(folder.rglob("*.ts"), key=lambda p: (p.parent.as_posix(), p.name)):
        side = Path(str(path) + ".diga.json")
        metadata = {}
        if side.is_file():
            try:
                metadata = json.loads(side.read_text(encoding="utf-8"))
            except Exception:
                _LOG.exception("stage=scan sidecar parse failed path=%s", side.name)
        stat = path.stat()
        title = metadata.get("program_name") or metadata.get("title") or path.stem
        date = metadata.get("broadcast_date") or metadata.get("date") or ""
        rows.append({"path": str(path), "name": path.name, "title": title,
                     "date": date, "duration": metadata.get("duration", ""),
                     "channel": metadata.get("channel", ""), "size": stat.st_size,
                     "modified": stat.st_mtime, "recording_id": metadata.get("recording_id", ""),
                     "verification": metadata.get("verification", []),
                     "pc_sent": bool(history.get(path.name, {}).get("pc_sent")),
                     "pc_time": history.get(path.name, {}).get("pc_time", "")})
    try:
        listing = json.loads(listing_json) if listing_json else []
    except ValueError:
        listing = []
    for item in listing:
        name = str(item.get("name") or "")
        if not name.lower().endswith(".ts"):
            continue
        metadata = {}
        if item.get("sidecar"):
            try:
                metadata = json.loads(item["sidecar"])
            except Exception:
                metadata = {}
        past = history.get(name, {})
        rows.append({"path": "", "uri": item.get("uri", ""), "name": name,
                     "title": metadata.get("program_name") or metadata.get("title") or past.get("title") or Path(name).stem,
                     "date": metadata.get("broadcast_date") or metadata.get("date") or past.get("date") or "",
                     "duration": metadata.get("duration") or past.get("duration") or "",
                     "channel": metadata.get("channel") or past.get("channel") or "",
                     "size": int(item.get("size") or 0), "modified": item.get("modified", 0),
                     "recording_id": metadata.get("recording_id") or past.get("recording_id") or "",
                     "verification": metadata.get("verification", []),
                     "pc_sent": bool(past.get("pc_sent")), "pc_time": past.get("pc_time", "")})
    rows.sort(key=lambda r: (str(r.get("date") or ""), str(r.get("title") or "")))
    on_phone = {row["name"] for row in rows}
    sent_rows = [entry for name, entry in history.items() if entry["pc_sent"] and name not in on_phone]
    sent_rows.sort(key=lambda r: str(r.get("pc_time") or ""), reverse=True)
    _LOG.info("stage=scan complete count=%d sent_only=%d", len(rows), len(sent_rows))
    return _result(True, rows=rows, sent_rows=sent_rows)


def _csv_text(value: Any) -> str:
    """=, +, -, @ などで始まる文字列は、表計算ソフトが数式として実行しないよう先頭に ' を付ける."""
    text = "" if value is None else str(value)
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


def export_csv(data_dir: str, recordings_dir: str, csv_path: str, listing_json: str = "") -> str:
    """スマホにある録画と、自宅PCへ送った録画(スマホから消したものを含む)を1つのCSVに出す."""
    response = json.loads(scan_saved(data_dir, recordings_dir, listing_json))
    if not response.get("ok"):
        return _result(False, error=response.get("error"))
    root, _ = _paths(data_dir)
    history = _history_load(root)
    try:
        lines = []
        for row in response["rows"]:
            past = history.get(row.get("name", ""), {})
            lines.append({**row, "on_phone": True, "fetched_at": past.get("fetched_at", "")})
        for row in response["sent_rows"]:
            lines.append({**row, "on_phone": False, "path": ""})
        lines.sort(key=lambda r: (str(r.get("date") or ""), str(r.get("title") or "")))
        with open(csv_path, "w", encoding="utf-8-sig", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(["タイトル", "放送日", "チャンネル", "サイズ (GB)", "サイズ (バイト)", "ファイル名",
                             "スマホにある", "PCへ送信済み", "PC送信日時", "取得日時", "パス", "録画ID"])
            for row in lines:
                size = row.get("size") or 0
                writer.writerow([_csv_text(row.get("title", "")), _csv_text(row.get("date", "")), _csv_text(row.get("channel", "")),
                                 f"{size / (1024 ** 3):.2f}", size, _csv_text(row.get("name", "")),
                                 "はい" if row.get("on_phone") else "いいえ",
                                 "はい" if row.get("pc_sent") else "いいえ", row.get("pc_time", ""),
                                 row.get("fetched_at", ""), _csv_text(row.get("path") or ("保存先フォルダ" if row.get("uri") else "")),
                                 _csv_text(row.get("recording_id", ""))])
        _LOG.info("stage=csv export count=%d", len(lines))
        return _result(True, path=csv_path, count=len(lines))
    except Exception as ex:
        _LOG.exception("stage=csv failed")
        return _result(False, error=_safe_error(ex))


def log_path(data_dir: str) -> str:
    _, path = _paths(data_dir)
    return str(path)


def import_credentials(data_dir: str, text: str) -> str:
    """選ばれたファイルの中身を鍵として検証し、問題がなければ今の鍵と入れ替える。

    検証に失敗したときは今の鍵に触らない。鍵の中身は、ログにもエラー文にも出さない。
    """
    root, _ = _paths(data_dir)
    folder = root / "pydtcpip"
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / "credentials.env"
    candidate = folder / "credentials.env.new"
    try:
        if len(text) > 64 * 1024:
            raise ValueError("too large")
        candidate.write_text(text, encoding="utf-8")
        os.chmod(candidate, 0o600)
        DeviceStore(folder).load_credentials(candidate)  # 16進として読めるか、証明書と秘密鍵が対になっているかを確かめる
        os.replace(candidate, target)
        _LOG.info("stage=credentials imported")
        return _result(True)
    except Exception as ex:
        # 例外の文面には鍵の断片が入り得るので、種類だけを残す
        _LOG.warning("stage=credentials rejected type=%s", type(ex).__name__)
        return _result(False, kept_existing=target.is_file(), error={
            "type": "鍵の検証エラー",
            "message": "選んだファイルは鍵として読めませんでした（" + type(ex).__name__ + "）。credentials.env かどうか確認してください",
            "traceback": ""})
    finally:
        candidate.unlink(missing_ok=True)


def delete_saved(data_dir: str, recordings_dir: str, paths_json: str) -> str:
    """保存済みの録画(と番組情報)をスマホから消す。録画フォルダの外のファイルには触らない."""
    root, _ = _paths(data_dir)
    folder = Path(recordings_dir).resolve()
    deleted = 0
    freed = 0
    skipped = []
    try:
        for raw in json.loads(paths_json):
            path = Path(raw).resolve()
            if folder not in path.parents or path.suffix.lower() != ".ts" or not path.is_file():
                skipped.append(Path(raw).name)
                continue
            size = path.stat().st_size
            path.unlink()
            Path(str(path) + ".diga.json").unlink(missing_ok=True)
            deleted += 1
            freed += size
        _LOG.info("stage=delete_saved deleted=%d skipped=%d bytes=%d", deleted, len(skipped), freed)
        return _result(True, deleted=deleted, freed=freed, skipped=skipped)
    except Exception as ex:
        _LOG.exception("stage=delete_saved failed")
        return _result(False, deleted=deleted, freed=freed, error=_safe_error(ex))


def self_test(data_dir: str) -> str:
    root, _ = _paths(data_dir)
    checks = {"python": __import__("sys").version, "pydtcpip": True,
              "credentials": (root / "pydtcpip" / "credentials.env").is_file(),
              "srm": (root / "pydtcpip" / "srm.bin").is_file()}
    try:
        import cryptography, aiohttp, ecdsa, pydantic
        checks["libraries"] = {"cryptography": cryptography.__version__, "aiohttp": aiohttp.__version__,
                               "ecdsa": ecdsa.__version__, "pydantic": pydantic.__version__}
    except Exception as ex:
        return _result(False, checks=checks, error=_safe_error(ex))
    return _result(True, checks=checks)


# ---------------------------------------------------------------- 自宅PCへの送信
# pc_receiver/diga_pc_receiver.pyw が相手。Tailscale経由のHTTPで、途中から再開できる形で送る。

_PC_CHUNK = 2 * 1024 * 1024
_PC_MAX_RETRIES = 8


class _PcError(Exception):
    pass


class _PcCancelled(Exception):
    pass


def _pc_port(port: str) -> int:
    try:
        value = int(str(port).strip())
    except ValueError:
        raise _PcError("ポート番号が数字ではありません") from None
    if not (1 <= value <= 65535):
        raise _PcError("ポート番号が範囲外です")
    return value


class _PcLink:
    """PC受信ソフトとの接続。切れたら次の要求で自動的につなぎ直す."""

    def __init__(self, host: str, port: str, token: str):
        self.host, self.port, self.token = host.strip(), _pc_port(port), token.strip()
        if not self.host:
            raise _PcError("PCのアドレスが設定されていません")
        self.conn = None

    def close(self) -> None:
        if self.conn is not None:
            try:
                self.conn.close()
            except Exception:
                pass
            self.conn = None

    def request(self, method: str, path: str, params: dict[str, Any], body: bytes = b"", timeout: float = 60.0) -> dict[str, Any]:
        import http.client
        from urllib.parse import urlencode
        for attempt in (1, 2):
            # 使い回す接続は、しばらく使わないうちにPC側が閉じていることがある(PC受信ソフトは30秒で閉じる)。
            # そのときは要求がPCに届いていないので、新しくつなぎ直して1回だけ送り直す
            reused = self.conn is not None and self.conn.sock is not None
            if self.conn is None:
                self.conn = http.client.HTTPConnection(self.host, self.port, timeout=timeout)
            try:
                self.conn.timeout = timeout
                if self.conn.sock is not None:
                    self.conn.sock.settimeout(timeout)
                headers = {"X-Diga-Token": self.token, "Content-Length": str(len(body))}
                self.conn.request(method, path + ("?" + urlencode(params) if params else ""), body=body, headers=headers)
                response = self.conn.getresponse()
                raw = response.read()
                if response.will_close:
                    self.close()
                break
            except (http.client.RemoteDisconnected, ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
                self.close()
                if not reused or attempt == 2:
                    raise
            except BaseException:
                self.close()
                raise
        try:
            payload = json.loads(raw.decode("utf-8"))
        except ValueError:
            raise _PcError(f"PCからの応答を読めません (HTTP {response.status})。アドレスとポートがPC受信ソフトのものか確認してください") from None
        payload["_status"] = response.status
        return payload


def _pc_check(payload: dict[str, Any]) -> dict[str, Any]:
    if payload.get("ok"):
        return payload
    raise _PcError(str(payload.get("message") or payload.get("error") or f"HTTP {payload.get('_status')}"))


def _pc_network_message(ex: BaseException) -> str:
    return ("PCに接続できません。スマホとPCの両方でTailscaleが接続中か、"
            f"PC受信ソフトが起動しているか確認してください ({type(ex).__name__}: {ex})")


_PC_DIRECT_BUFFER = 48 * 1024 * 1024
_PC_MIN_LIVE_CHUNK = 512 * 1024


class _PcLiveUploader(threading.Thread):
    """取得中の録画を、届いた分から自宅PCへ送る係。

    file_path を渡すと、書き込み中のファイルを追いかけて読む(保存しながら送る)。
    渡さなければ feed() で受け取ったデータをメモリから送る(直接送る)。
    """

    def __init__(self, link: _PcLink, root: Path, name: str, file_path: Path | None = None, file_obj=None):
        super().__init__(daemon=True)
        self.link, self.root, self.name = link, root, name
        self.file_path, self.final_path = file_path, None
        self.direct = file_path is None and file_obj is None
        self.sent = 0
        self.done = False       # PC側で内容の一致まで確認できた
        self.cancelled = False
        self.error: str | None = None
        self._lock = threading.Lock()
        self._chunks: collections.deque[bytes] = collections.deque()
        self._base = 0          # メモリに残っているデータの先頭位置
        self._buffered = 0
        self._final: tuple[int, str] | None = None
        self._abort = threading.Event()
        self._fh = file_obj     # 選んだ保存先フォルダに書いている最中のファイル(読み戻し用に開いてあるもの)
        self._reopened = False
        self._last_report = 0.0

    # -- 受信側(イベントループ)から呼ぶ
    @property
    def buffered(self) -> int:
        return self._buffered

    def feed(self, chunk: bytes) -> None:
        with self._lock:
            self._chunks.append(bytes(chunk))
            self._buffered += len(chunk)

    def finish_input(self, size: int, sha256: str, final_path: Path | None) -> None:
        with self._lock:
            self.final_path = final_path
            self._final = (size, sha256)

    def abort(self) -> None:
        """取得が失敗したとき用。PC側の受信途中ファイルを消して終わる."""
        self._abort.set()

    # -- 送信側(このスレッド)
    def _read(self, offset: int, limit: int) -> bytes:
        if self.direct:
            with self._lock:
                parts, position, need = [], self._base, limit
                for chunk in self._chunks:
                    end = position + len(chunk)
                    if end > offset and need > 0:
                        piece = chunk[max(0, offset - position):][:need]
                        parts.append(piece)
                        need -= len(piece)
                        offset += len(piece)
                    position = end
                    if need <= 0:
                        break
                return b"".join(parts)
        if self._fh is None:
            for candidate in (self.file_path, self.final_path):
                if candidate is None:
                    continue
                try:
                    self._fh = open(candidate, "rb")
                    break
                except FileNotFoundError:
                    continue
            if self._fh is None:
                return b""
        self._fh.seek(offset)
        data = self._fh.read(limit)
        if not data and self.final_path is not None and not self._reopened:
            # 保存完了時の名前変更で読めなくなる環境に備え、確定後のファイルを開き直す
            self._reopened = True
            self._fh.close()
            self._fh = open(self.final_path, "rb")
            self._fh.seek(offset)
            data = self._fh.read(limit)
        return data

    def _ack(self, offset: int) -> None:
        if not self.direct:
            return
        with self._lock:
            while self._chunks and self._base + len(self._chunks[0]) <= offset:
                dropped = self._chunks.popleft()
                self._base += len(dropped)
                self._buffered -= len(dropped)

    def _wait(self, seconds: float) -> None:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline and not self._abort.is_set():
            if (self.root / _CANCEL_NAME).exists():
                raise _PcCancelled("ユーザー操作で中断されました")
            time.sleep(0.1)

    def _report(self, force: bool = False) -> None:
        final = self._final
        if final is None:
            return  # 取得中の進捗は受信側が書く
        now = time.monotonic()
        if force or now - self._last_report >= 0.4:
            self._last_report = now
            (self.root / _PROGRESS_NAME).write_text(
                json.dumps({"written": final[0], "total": final[0], "sent": self.sent}), encoding="utf-8")

    def _reset_remote(self) -> None:
        try:
            self.link.request("POST", "/reset", {"name": self.name}, timeout=30.0)
        except Exception:
            pass

    def run(self) -> None:
        try:
            self._run()
        except _PcCancelled:
            self.cancelled = True
            if self.direct or self._final is None:
                self._reset_remote()  # スマホ側に完成したファイルが残る場合だけ、PC側の途中分を残して後で続きから送れるようにする
        except _PcError as ex:
            self.error = str(ex)
            if self.direct:
                self._reset_remote()  # 直接送信は続きから送れないので、PC側の途中ファイルを残さない
        except Exception as ex:
            _LOG.exception("stage=pc_live failed")
            self.error = f"{type(ex).__name__}: {ex}"
        finally:
            if self._fh is not None:
                self._fh.close()

    def _run(self) -> None:
        import http.client
        network_errors = (OSError, http.client.HTTPException)
        name = self.name
        offset = 0
        failures = 0
        need_query = True
        first_query = True
        while True:
            if self._abort.is_set():
                self._reset_remote()
                return
            if (self.root / _CANCEL_NAME).exists():
                raise _PcCancelled("ユーザー操作で中断されました")
            final = self._final
            data = b""
            if not need_query:
                if final is not None and offset >= final[0]:
                    break
                data = self._read(offset, _PC_CHUNK)
                if final is None and len(data) < _PC_MIN_LIVE_CHUNK:
                    time.sleep(0.1)  # 細切れで送ると遅いので、ある程度たまるまで待つ
                    continue
                if not data:
                    raise _PcError("送信するデータをスマホ側で読み出せませんでした")
            try:
                if need_query:
                    state = _pc_check(self.link.request("GET", "/status", {"name": name}, timeout=30.0))
                    if state.get("final_size") is not None:
                        raise _PcError(f"同じ名前のファイルがPC側に既にあります: {name}")
                    offset = int(state.get("received") or 0)
                    if first_query and offset:
                        _pc_check(self.link.request("POST", "/reset", {"name": name}, timeout=30.0))
                        offset = 0
                    first_query = False
                    if self.direct and offset < self._base:
                        raise _PcError("PC側の受信済みデータが失われたため、続きから送れません")
                    need_query = False
                    continue
                reply = self.link.request("PUT", "/chunk", {"name": name, "offset": offset}, body=data, timeout=180.0)
                if reply.get("error") in ("offset_mismatch", "short_body"):
                    need_query = True
                    continue
                offset = int(_pc_check(reply)["received"])
                failures = 0
                self.sent = offset
                self._ack(offset)
                self._report()
            except network_errors as ex:
                failures += 1
                _LOG.warning("stage=pc_live network error attempt=%d %s", failures, type(ex).__name__)
                if failures > _PC_MAX_RETRIES:
                    raise _PcError(_pc_network_message(ex)) from None
                need_query = True
                self._wait(min(2.0 ** failures, 30.0))
        size, sha256 = self._final
        self._report(force=True)
        for attempt in range(1, 4):
            try:
                _pc_check(self.link.request("POST", "/finish", {"name": name, "size": size, "sha256": sha256}, timeout=1800.0))
                self.done = True
                return
            except network_errors as ex:
                _LOG.warning("stage=pc_live finish network error attempt=%d %s", attempt, type(ex).__name__)
                if attempt == 3:
                    raise _PcError(_pc_network_message(ex)) from None
                self._wait(5.0 * attempt)


def pc_ping(data_dir: str, host: str, port: str, token: str) -> str:
    import http.client
    _paths(data_dir)
    link = None
    try:
        link = _PcLink(host, port, token)
        state = _pc_check(link.request("GET", "/ping", {}, timeout=15.0))
        return _result(True, folder_ok=bool(state.get("folder_ok")), folder=state.get("folder", ""),
                       free=state.get("free", 0), message=state.get("message", ""), version=state.get("version", ""))
    except (OSError, http.client.HTTPException) as ex:
        _LOG.warning("stage=pc_ping network error %s", type(ex).__name__)
        return _result(False, error={"type": "接続エラー", "message": _pc_network_message(ex), "traceback": ""})
    except Exception as ex:
        return _result(False, error=_safe_error(ex))
    finally:
        if link is not None:
            link.close()


def pc_library(data_dir: str, host: str, port: str, token: str) -> str:
    """PCの保存先フォルダにすでにある録画の目印(「録画のID|タイトル」)の一覧を聞く。

    古いPC受信ソフト(この問い合わせを知らない)や、つながらないときは、supported=False で空の一覧を返す
    (印が付かないだけで、ほかの動きは変えない)。
    """
    import http.client
    _paths(data_dir)
    link = None
    try:
        link = _PcLink(host, port, token)
        reply = link.request("GET", "/library", {}, timeout=30.0)
        if reply.get("_status") == 200 and reply.get("ok") and isinstance(reply.get("keys"), list):
            return _result(True, supported=True, keys=[str(k) for k in reply["keys"]])
        return _result(True, supported=False, keys=[])
    except (OSError, http.client.HTTPException, _PcError, ValueError):
        return _result(True, supported=False, keys=[])
    except Exception as ex:
        return _result(False, error=_safe_error(ex))
    finally:
        if link is not None:
            link.close()


def pc_agent(data_dir: str, host: str, port: str, token: str, method: str, path: str,
             payload_json: str = "", timeout: str = "60") -> str:
    """自宅PCの取得係(PC受信ソフト)を呼び、その返事をそのまま返す。

    自宅のレコーダーには外から直接つなげないので、同じLANにいるPCに代わりに検索・閲覧・取得してもらう。
    """
    import http.client
    _paths(data_dir)
    link = None
    try:
        link = _PcLink(host, port, token)
        reply = link.request(method, path, {}, body=payload_json.encode("utf-8"), timeout=float(timeout))
        if reply.get("_status") == 404:
            raise _PcError("自宅PCのPC受信ソフトが古く、取得係に対応していません。新しい版に入れ替えてください")
        if not reply.get("ok") and "error" in reply and not isinstance(reply["error"], dict):
            reply["error"] = {"type": "自宅PC", "message": str(reply.get("message") or reply["error"]), "traceback": ""}
        reply.pop("_status", None)
        return json.dumps(reply, ensure_ascii=False)
    except (OSError, http.client.HTTPException) as ex:
        return _result(False, error={"type": "接続エラー", "message": _pc_network_message(ex), "traceback": ""})
    except _PcError as ex:
        return _result(False, error={"type": "自宅PC", "message": str(ex), "traceback": ""})
    except Exception as ex:
        return _result(False, error=_safe_error(ex))
    finally:
        if link is not None:
            link.close()


def _pc_pull_open(host: str, port: str, token: str, name: str, offset: int):
    """受け渡しの口を開く。戻り値は (接続, 応答)。うまくいかなければ _PcError か通信の例外."""
    import http.client
    from urllib.parse import urlencode
    conn = http.client.HTTPConnection(host.strip(), _pc_port(port), timeout=60.0)
    conn.request("GET", "/pull?" + urlencode({"name": name, "offset": offset}), headers={"X-Diga-Token": token.strip()})
    response = conn.getresponse()
    if response.status != 200:
        raw = response.read()
        conn.close()
        try:
            message = json.loads(raw.decode("utf-8")).get("message") or ""
        except ValueError:
            message = ""
        if response.status == 404 and not message:
            message = "PC受信ソフトが古く、スマホへの受け渡しに対応していません。PC側で「アップデートを確認」を押してください"
        raise _PcError(message or f"PCから受け取れません (HTTP {response.status})")
    return conn, response


def pc_pull(data_dir: str, host: str, port: str, token: str, name: str, output_path: str,
            title: str = "", recording_id: str = "", write_sidecar: bool = True, out_fd: int = -1) -> str:
    """自宅PCの保存先にある録画を、スマホに受け取る(外出先で、自宅PCに取得してもらった録画を持ってくる)。

    途中で通信が切れても、受け取れた所から頼み直す。最後に、PC側で計った SHA-256 と照らし合わせ、
    一致したときだけ受け取りを確定する。
    out_fd: 選んだ保存先フォルダへ受け取るときに、画面側が開いて渡す書き込み用の記述子。このとき output_path は
        ファイル名だけを表し、確定時の名前変更や失敗時の削除は画面側が行う。記述子はここで必ず閉じる。
    """
    import http.client
    root, _ = _paths(data_dir)
    destination = Path(output_path)
    fd_mode = out_fd >= 0
    part = destination.with_name(destination.name + ".part")
    (root / _CANCEL_NAME).unlink(missing_ok=True)
    (root / _PROGRESS_NAME).write_text(json.dumps({"written": 0, "total": None}), encoding="utf-8")
    link = None
    fh = None
    _LOG.info("stage=pull start")
    try:
        link = _PcLink(host, port, token)
        try:
            info = _pc_check(link.request("GET", "/pull/info", {"name": name}, timeout=30.0))
        except (OSError, http.client.HTTPException) as ex:
            raise _PcError(_pc_network_message(ex)) from None
        except _PcError as ex:
            if "HTTP 404" in str(ex) or "不明な要求" in str(ex):
                raise _PcError("PC受信ソフトが古く、スマホへの受け渡しに対応していません。PC側で「アップデートを確認」を押してください") from None
            raise
        size = int(info.get("size") or 0)
        # 空き容量の確認(余裕を少し見る)
        try:
            free = (lambda st: st.f_bavail * st.f_frsize)(os.fstatvfs(out_fd)) if fd_mode else None
        except OSError:
            free = None
        if not fd_mode:
            destination.parent.mkdir(parents=True, exist_ok=True)
            free = shutil.disk_usage(destination.parent).free
        if free is not None and free < size + 64 * 1024 * 1024:
            where = "保存先" if fd_mode else "スマホ"
            raise _PcError(f"{where}の空き容量が足りません（必要 約{size / 1024 ** 3:.1f} GB / 空き {free / 1024 ** 3:.1f} GB）")
        fh = os.fdopen(out_fd, "wb", buffering=1024 * 1024) if fd_mode else open(part, "wb")
        out_fd = -1   # ここから先は fh が持つ
        digest = hashlib.sha256()
        written = 0
        failures = 0
        last_note = 0.0
        while written < size:
            if (root / _CANCEL_NAME).exists():
                raise _PcCancelled("ユーザー操作で中断されました")
            conn = None
            got = 0
            try:
                conn, response = _pc_pull_open(host, port, token, name, written)
                while written < size:
                    block = response.read(min(1024 * 1024, size - written))
                    if not block:
                        break
                    try:
                        fh.write(block)
                    except OSError as ex:
                        # 書きこみの失敗(空きが無い、外付けHDDが外れた など)は、やり直さずに止める。
                        # 一部だけ書けている恐れがあり、同じ所から続けると中身がずれるため
                        raise _PcError(f"保存先に書きこめませんでした（{ex.strerror or ex}）。"
                                       "空き容量と、外付けHDDなどが外れていないかを確認してください") from None
                    digest.update(block)
                    written += len(block)
                    got += len(block)
                    now = time.monotonic()
                    if now - last_note >= 0.5:
                        last_note = now
                        (root / _PROGRESS_NAME).write_text(json.dumps({"written": written, "total": size}), encoding="utf-8")
                    if (root / _CANCEL_NAME).exists():
                        raise _PcCancelled("ユーザー操作で中断されました")
                if written < size:
                    raise ConnectionError("途中で切れました")
            except (OSError, http.client.HTTPException) as ex:
                failures = 0 if got > 0 else failures + 1
                if failures >= 8:
                    raise _PcError(_pc_network_message(ex)) from None
                _LOG.warning("stage=pull retry at=%d error=%s", written, type(ex).__name__)
                _pc_wait(root, min(5.0 * (failures + 1), 30.0))
            finally:
                if conn is not None:
                    conn.close()
        try:
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
            on_disk = os.fstat(fh.fileno()).st_size
        except OSError as ex:
            raise _PcError(f"保存先に書きこめませんでした（{ex.strerror or ex}）。"
                           "空き容量と、外付けHDDなどが外れていないかを確認してください") from None
        if on_disk != written:
            # 照合に使う値は受け取ったデータから計算しているので、ファイルそのものの大きさも確かめる
            raise _PcError(f"保存したファイルの大きさが合いません（受け取り {written} / ファイル {on_disk} バイト）。もう一度受け取ってください")
        (root / _PROGRESS_NAME).write_text(json.dumps({"written": written, "total": size, "checking": True}), encoding="utf-8")
        try:
            remote = _pc_check(link.request("GET", "/pull/sha256", {"name": name}, timeout=1800.0))
        except (OSError, http.client.HTTPException) as ex:
            raise _PcError(_pc_network_message(ex)) from None
        if int(remote.get("size") or -1) != written or str(remote.get("sha256") or "").lower() != digest.hexdigest():
            raise _PcError("受け取った内容がPCのファイルと一致しませんでした。もう一度受け取ってください")
        fh.close()
        fh = None
        if not fd_mode:
            if destination.exists():
                raise _PcError("スマホに同じ名前のファイルが既にあります")
            os.replace(part, destination)
        # 番組情報(.diga.json)も、PCにあれば受け取る
        sidecar_text = ""
        metadata: dict[str, Any] = {}
        try:
            side = link.request("GET", "/pull/info", {"name": name + ".diga.json"}, timeout=30.0)
            if side.get("ok") and int(side.get("size") or 0) <= 256 * 1024:
                conn, response = _pc_pull_open(host, port, token, name + ".diga.json", 0)
                try:
                    raw = response.read()
                finally:
                    conn.close()
                sidecar_text = raw.decode("utf-8")
                metadata = json.loads(sidecar_text)
        except (OSError, http.client.HTTPException, _PcError, ValueError):
            sidecar_text, metadata = "", {}
        if sidecar_text and write_sidecar and not fd_mode:
            destination.with_name(destination.name + ".diga.json").write_text(sidecar_text, encoding="utf-8")
        _history_add(root, event="fetch", name=destination.name,
                     title=str(metadata.get("program_name") or metadata.get("title") or title or destination.stem),
                     date=str(metadata.get("date") or ""), channel=str(metadata.get("channel") or ""),
                     duration=str(metadata.get("duration") or ""), size=written,
                     recording_id=str(metadata.get("recording_id") or recording_id or ""), pc=True)
        (root / _PROGRESS_NAME).write_text(json.dumps({"written": written, "total": size, "done": True}), encoding="utf-8")
        _LOG.info("stage=pull complete bytes=%d", written)
        return _result(True, path="" if fd_mode else str(destination), name=destination.name, written=written,
                       sidecar_text=sidecar_text if (fd_mode and write_sidecar) else "")
    except _PcCancelled as ex:
        _LOG.warning("stage=pull cancelled")
        return _result(False, cancelled=True, error={"type": "中断", "message": str(ex), "traceback": ""})
    except _PcError as ex:
        _LOG.warning("stage=pull stopped: %s", ex)
        return _result(False, error={"type": "エラー", "message": str(ex), "traceback": ""})
    except BaseException as ex:
        _LOG.exception("stage=pull failed")
        return _result(False, error=_safe_error(ex))
    finally:
        if fh is not None:
            try:
                fh.close()
            except OSError:
                pass
        _close_fd(out_fd)
        if not fd_mode:
            part.unlink(missing_ok=True)   # 確定していれば、もう無い
        if link is not None:
            link.close()
        (root / _CANCEL_NAME).unlink(missing_ok=True)


def history_note(data_dir: str, record_json: str) -> str:
    """自宅PCが取得した録画を、スマホ側の記録(CSVや「自宅PCへ送った記録」)にも残す."""
    root, _ = _paths(data_dir)
    try:
        record = json.loads(record_json)
        _history_add(root, event="fetch", name=str(record.get("name") or ""), title=str(record.get("title") or ""),
                     date=str(record.get("date") or ""), channel=str(record.get("channel") or ""),
                     duration=str(record.get("duration") or ""), size=int(record.get("size") or 0),
                     recording_id=str(record.get("id") or ""), pc=True)
        return _result(True)
    except Exception as ex:
        return _result(False, error=_safe_error(ex))


def _pc_wait(root: Path, seconds: float) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if (root / _CANCEL_NAME).exists():
            raise _PcCancelled("ユーザー操作で中断されました")
        time.sleep(0.25)


def _pc_send_one(link: _PcLink, root: Path, source: "Path | _Readable", base: int, grand_total: int) -> str:
    """1ファイルを送る。戻り値は 'sent' か 'already'."""
    import hashlib
    import http.client
    readable = _Readable.of(source)
    size = readable.size()
    name = readable.name
    progress_path = root / _PROGRESS_NAME
    last = 0.0

    def report(sent: int, force: bool = False) -> None:
        nonlocal last
        now = time.monotonic()
        if force or now - last >= 0.4:
            last = now
            progress_path.write_text(json.dumps({"written": base + sent, "total": grand_total}), encoding="utf-8")

    def query() -> dict[str, Any]:
        return _pc_check(link.request("GET", "/status", {"name": name, "size": size}, timeout=30.0))

    failures = 0
    offset = None
    with readable.open() as fh:
        while True:
            if (root / _CANCEL_NAME).exists():
                raise _PcCancelled("ユーザー操作で中断されました")
            try:
                if offset is None:
                    state = query()
                    if state.get("done"):
                        report(size, force=True)
                        return "already"
                    if state.get("final_size") is not None:
                        raise _PcError(f"同じ名前でサイズの違うファイルがPC側に既にあります: {name}")
                    offset = int(state.get("received") or 0)
                    if offset > size:
                        _pc_check(link.request("POST", "/reset", {"name": name}, timeout=30.0))
                        offset = 0
                    if int(state.get("free") or 0) < (size - offset) + 64 * 1024 * 1024:
                        raise _PcError("PC側の保存先の空き容量が足りません")
                    report(offset, force=True)
                if offset >= size:
                    break
                fh.seek(offset)
                chunk = fh.read(_PC_CHUNK)
                if not chunk:
                    raise _PcError("送信中にスマホ側のファイルが短くなりました")
                reply = link.request("PUT", "/chunk", {"name": name, "offset": offset}, body=chunk, timeout=180.0)
                if reply.get("error") in ("offset_mismatch", "short_body"):
                    offset = None  # PC側の受信済みサイズを聞き直して続きから
                    continue
                offset = int(_pc_check(reply)["received"])
                failures = 0
                report(offset)
            except (OSError, http.client.HTTPException) as ex:
                failures += 1
                _LOG.warning("stage=pc_send network error attempt=%d %s", failures, type(ex).__name__)
                if failures > _PC_MAX_RETRIES:
                    raise _PcError(_pc_network_message(ex)) from None
                offset = None
                _pc_wait(root, min(2.0 ** failures, 30.0))
        link.close()  # 照合用の計算に時間がかかるので、いったん接続を閉じておく
        digest = hashlib.sha256()
        fh.seek(0)
        for block in iter(lambda: fh.read(4 * 1024 * 1024), b""):
            if (root / _CANCEL_NAME).exists():
                raise _PcCancelled("ユーザー操作で中断されました")
            digest.update(block)
    report(size, force=True)
    for attempt in range(1, 4):
        try:
            _pc_check(link.request("POST", "/finish", {"name": name, "size": size, "sha256": digest.hexdigest()}, timeout=1800.0))
            return "sent"
        except (OSError, http.client.HTTPException) as ex:
            _LOG.warning("stage=pc_send finish network error attempt=%d %s", attempt, type(ex).__name__)
            if attempt == 3:
                raise _PcError(_pc_network_message(ex)) from None
            _pc_wait(root, 5.0 * attempt)
    return "sent"


def pc_send(data_dir: str, host: str, port: str, token: str, file_path: str,
            fd: int = -1, name: str = "", sidecar_text: str = "") -> str:
    """保存済みTSと、あれば番組情報(.diga.json)を自宅PCへ送る。スマホ側のファイルは消さない。

    fd を渡すと、選んだ保存先フォルダのファイルとして、その記述子から読む(name がファイル名、
    sidecar_text が番組情報の中身)。記述子はここで必ず閉じる。
    """
    root, _ = _paths(data_dir)
    (root / _CANCEL_NAME).unlink(missing_ok=True)
    (root / _PROGRESS_NAME).write_text(json.dumps({"written": 0, "total": None}), encoding="utf-8")
    link = None
    temp_sidecar = None
    try:
        sidecar_content = ""
        if fd >= 0:
            if not name:
                raise _PcError("ファイル名が渡されていません")
            source = _Readable(name, fd=fd)
            files: list[Any] = [source]
            if sidecar_text:
                temp_sidecar = root / "pc_tmp" / (name + ".diga.json")
                temp_sidecar.parent.mkdir(parents=True, exist_ok=True)
                temp_sidecar.write_text(sidecar_text, encoding="utf-8")
                files.append(temp_sidecar)
                sidecar_content = sidecar_text
        else:
            path = Path(file_path)
            if not path.is_file():
                raise _PcError(f"ファイルが見つかりません: {path.name}")
            source = _Readable(path.name, path=path)
            files = [source]
            sidecar = Path(str(path) + ".diga.json")
            if sidecar.is_file():
                files.append(sidecar)
                sidecar_content = sidecar.read_text(encoding="utf-8")
        _LOG.info("stage=pc_send start name=%s", source.name)
        sizes = [_Readable.of(f).size() for f in files]
        grand_total = sum(sizes)
        link = _PcLink(host, port, token)
        outcomes = []
        base = 0
        for f, size in zip(files, sizes):
            outcomes.append(_pc_send_one(link, root, f, base, grand_total))
            base += size
        (root / _PROGRESS_NAME).write_text(json.dumps({"written": grand_total, "total": grand_total, "done": True}), encoding="utf-8")
        meta: dict[str, Any] = {}
        if sidecar_content:
            try:
                meta = json.loads(sidecar_content)
            except Exception:
                meta = {}
        _history_add(root, event="send", name=source.name, title=meta.get("program_name") or meta.get("title") or Path(source.name).stem,
                     date=meta.get("broadcast_date") or meta.get("date") or "", channel=meta.get("channel", ""),
                     duration=meta.get("duration", ""), size=sizes[0],
                     recording_id=meta.get("recording_id", ""), pc=True)
        _LOG.info("stage=pc_send complete name=%s bytes=%d outcome=%s", source.name, grand_total, outcomes[0])
        return _result(True, name=source.name, bytes=grand_total, already=outcomes[0] == "already")
    except _PcCancelled as ex:
        _LOG.warning("stage=pc_send cancelled")
        return _result(False, cancelled=True, error={"type": "中断", "message": str(ex), "traceback": ""})
    except _PcError as ex:
        _LOG.warning("stage=pc_send failed %s", ex)
        return _result(False, error={"type": "送信エラー", "message": str(ex), "traceback": ""})
    except BaseException as ex:
        _LOG.exception("stage=pc_send failed")
        return _result(False, error=_safe_error(ex))
    finally:
        if link is not None:
            link.close()
        _close_fd(fd)
        if temp_sidecar is not None:
            temp_sidecar.unlink(missing_ok=True)
        (root / _CANCEL_NAME).unlink(missing_ok=True)
