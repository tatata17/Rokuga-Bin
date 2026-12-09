# Source references

- Android app backend is based on the user-provided `pydtcpip-master.zip` (upstream pydtcpip 1.0.3 source, MIT license). The `store.py` default path is adapted so the Android bridge can supply an app-private data directory.
- Feature behavior and TS verification logic are ported from the user-provided `m2ts-encoder-plugin-main.zip` / `diga_plugin_v3.27.py`.
- The Windows Tkinter interface, subprocess helper, uv/Python setup UI, VLC pipe preview, and tab widget are not copied literally; Android-native equivalents are required.
- The app calls `DTCPClient.stream()` only. It does not call `DTCPClient.move()` or any GET Move workflow.
