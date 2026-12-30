# Temporary diagnostics for the load-test stalls. Not for merge.
import gc, os, sys, threading, time

if "serve" in sys.argv:
    _real = os.fsync
    def _fsync(fd):
        t = time.perf_counter(); _real(fd); d = (time.perf_counter() - t) * 1000
        if d > 20:
            sys.stderr.write(f"DIAG fsync {d:.0f} ms at {time.time():.2f}\n")
    os.fsync = _fsync
    _t = {}
    def _cb(phase, info):
        if phase == "start":
            _t["s"] = time.perf_counter()
        else:
            d = (time.perf_counter() - _t.get("s", time.perf_counter())) * 1000
            if d > 10:
                sys.stderr.write(f"DIAG gc gen{info['generation']} {d:.0f} ms at {time.time():.2f}\n")
    gc.callbacks.append(_cb)
    def _lag():
        while True:
            t = time.perf_counter(); time.sleep(0.01); d = (time.perf_counter() - t) * 1000 - 10
            if d > 40:
                sys.stderr.write(f"DIAG thread woke {d:.0f} ms late at {time.time():.2f}\n")
    threading.Thread(target=_lag, daemon=True).start()
