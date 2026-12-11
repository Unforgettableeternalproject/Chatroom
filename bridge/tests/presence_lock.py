"""測試用：真的鎖住 presence 檔，模擬 agy 持鎖。

Windows 的 msvcrt.locking 是 per-handle，同行程另開 handle 探測看得到鎖。
POSIX 的記錄鎖（lockf／fcntl）是 per-process：同行程內探測看不到自己持的鎖，
所以 POSIX 由子行程持鎖，才真的等同「另一個行程（agy）持鎖」。
"""

import subprocess
import sys

_HOLDER = (
    "import fcntl, sys\n"
    "fh = open(sys.argv[1], 'r+b', buffering=0)\n"
    "fcntl.lockf(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
    "sys.stdout.write('locked\\n'); sys.stdout.flush()\n"
    "sys.stdin.read()\n"  # 等父行程關閉 stdin 才釋放
)


def hold_lock(path):
    """鎖住 path（會先建立），回傳 release()。"""
    path.write_bytes(b"")
    if sys.platform == "win32":
        import msvcrt
        fh = open(path, "r+b", buffering=0)
        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)

        def release():
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            fh.close()
        return release

    proc = subprocess.Popen(
        [sys.executable, "-c", _HOLDER, str(path)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    if proc.stdout.readline().strip() != "locked":
        proc.kill()
        raise RuntimeError("子行程未能取得 presence 鎖")

    def release():
        proc.stdin.close()
        proc.stdout.close()
        proc.wait(timeout=10)
    return release
