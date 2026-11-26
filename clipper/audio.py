import subprocess
import numpy as np

SR = 16000


def decode_mono(path, sr=SR):
    """Decode a whole (short) file to mono float32. Use for live segments."""
    p = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", path, "-vn", "-ac", "1", "-ar", str(sr), "-f", "s16le", "-"],
        capture_output=True)
    return np.frombuffer(p.stdout, dtype=np.int16).astype(np.float32) / 32768.0


def iter_windows(path, seconds, sr=SR):
    """Stream a long file's audio in fixed windows without loading it all."""
    proc = subprocess.Popen(
        ["ffmpeg", "-v", "error", "-i", path, "-vn", "-ac", "1", "-ar", str(sr), "-f", "s16le", "-"],
        stdout=subprocess.PIPE)
    nbytes = seconds * sr * 2
    try:
        while True:
            buf = proc.stdout.read(nbytes)
            if not buf:
                break
            yield np.frombuffer(buf, dtype=np.int16).astype(np.float32) / 32768.0
    finally:
        proc.stdout.close()
        proc.wait()


def loudness_db(x, sr=SR):
    """90th percentile of 1-second RMS levels (dBFS). Robust to one-off clicks."""
    frames = len(x) // sr
    if frames == 0:
        return -90.0
    rms = np.sqrt((x[: frames * sr].reshape(frames, sr) ** 2).mean(axis=1) + 1e-10)
    return float(np.percentile(20 * np.log10(rms), 90))
