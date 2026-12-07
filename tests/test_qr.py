"""PC受信ソフトが作る、スマホ設定用QRコードのテスト。

実行: python tests/test_qr.py
読み取りの確認には OpenCV を使う(pip install opencv-python-headless numpy)。入っていなければ、その確認だけ飛ばす。
"""
import importlib.util, sys
from importlib.machinery import SourceFileLoader
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

REPO = Path(__file__).resolve().parent.parent
loader = SourceFileLoader("receiver_mod", str(REPO / "pc_receiver/diga_pc_receiver.pyw"))
spec = importlib.util.spec_from_loader("receiver_mod", loader); rm = importlib.util.module_from_spec(spec); loader.exec_module(rm)

ok = True
def check(label, cond, extra=""):
    global ok; ok &= bool(cond); print(("PASS " if cond else "FAIL ") + label, extra if not cond else "", flush=True)

config = {"port": 8765, "token": "abcdefghjk", "listen": "tailscale"}
text = rm.pairing_text(config, "100.101.102.103")
parts = urlsplit(text); query = parse_qs(parts.query)
check("setup text carries address, port and passphrase", parts.scheme == "rokugabin" and parts.netloc == "pc" and query == {"h": ["100.101.102.103"], "p": ["8765"], "t": ["abcdefghjk"], "v": ["1"]}, text)
odd = rm.pairing_text({"port": 9000, "token": "a&b=c d"}, "my pc.example"); q2 = parse_qs(urlsplit(odd).query)
check("unusual characters survive the round trip", q2["t"] == ["a&b=c d"] and q2["h"] == ["my pc.example"], odd)
rm.tailscale_address = lambda: ""
check("no Tailscale and LAN not allowed -> no address to offer", rm.pairing_address({"listen": "tailscale"}) == "")
rm.tailscale_address = lambda: "100.64.0.9"
check("Tailscale address is preferred", rm.pairing_address({"listen": "all"}) == "100.64.0.9")

samples = ["A", text, "x" * 14, "y" * 26, "z" * 42, "録画便" * 5, "w" * 62, "q" * 84, "m" * 106]
for sample in samples:
    data = sample.encode("utf-8"); cells = rm.qr_matrix(data); size = len(cells)
    finder = all(cells[r][c] == (r in (0, 6) or c in (0, 6) or (2 <= r <= 4 and 2 <= c <= 4)) for r in range(7) for c in range(7))
    check(f"{len(data)} bytes: square, right size, finder pattern in place", size in (21, 25, 29, 33, 37, 41) and all(len(row) == size for row in cells) and finder and cells == rm.qr_matrix(data), size)
try:
    rm.qr_matrix(b"n" * 107); check("too long is refused", False)
except ValueError:
    check("too long is refused", True)

try:
    import cv2, numpy as np
except ImportError:
    print("SKIP  読み取りの確認(OpenCVが入っていません)")
else:
    detector = cv2.QRCodeDetector()
    for sample in samples:
        cells = rm.qr_matrix(sample.encode("utf-8")); size = len(cells); scale, quiet = 8, 4     # PC受信ソフトの画面と同じ描き方
        image = np.full(((size + 2 * quiet) * scale,) * 2, 255, np.uint8)
        for r in range(size):
            for c in range(size):
                if cells[r][c]: image[(r + quiet) * scale:(r + quiet + 1) * scale, (c + quiet) * scale:(c + quiet + 1) * scale] = 0
        got = detector.detectAndDecode(image)[0]
        check(f"{len(sample.encode('utf-8'))} bytes: a QR reader reads back exactly what was put in", got == sample, repr(got)[:60])
print("ALL PASS" if ok else "SOME FAILED"); sys.exit(0 if ok else 1)
