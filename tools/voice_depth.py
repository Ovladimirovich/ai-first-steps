#!/usr/bin/env python3
"""Глубина дикторского голоса: 5 вариантов от «эпик» до «профундо».

Задача: получить бас-профундо, не потеряв разборчивость.
Почему так, а не «просто понизить питч»:

* rubberband тянет тон, СОХРАНЯЯ форманты — голос остаётся человеческим,
  но опускает он не на номинал и упирается в предел ~84 Гц при F0 123 Гц.
* Ресемплинг (asetrate) опускает и форманты — звучит как «замедленная
  плёнка», для диктора не годится.
* Поэтому глубже предела идём дабл-трекингом: два слоя одного голоса,
  у одного форманты сдвинуты вниз, у другого сохранены. Сумма даёт
  плотность профундо, а разборчивость держится на втором слое.

Каждый вариант: питч → тембр (полка низа, чистка 300 Гц, присутствие 2.6 кГц,
де-эссер, компрессор) → зал (aecho) → нормализация пика −2 dBFS.

usage:
  python tools/voice_depth.py --list
  python tools/voice_depth.py --in-track remotion/public/audio/voice_track-manifest.mp3 --preset C_profundo
  python tools/voice_depth.py --in-track ... --all --outdir assets/audio/voice-manifesto/tracks
"""
import argparse, math, re, subprocess, sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TRACKS = ROOT / "assets" / "audio" / "voice-manifesto" / "tracks"

# pitch — коэффициент rubberband, merge — доля «сдвинутого» слоя в дабл-трекинге,
# shelf/mud/pres/mk — тембр, echo — зал (мс, доля), label — что это на слух
PRESETS = {
    "A_epic": dict(pitch=0.86, merge=0.0, shelf=3.0, shelf_f=110, mud=-1.5, pres=2.0,
                   mk=2.5, echo=None, label="эпический диктор — естественно, светло"),
    "B_deep": dict(pitch=0.80, merge=0.0, shelf=4.0, shelf_f=102, mud=-2.0, pres=2.5,
                   mk=3.5, echo=(70, 0.08), label="глубокий — благородный бас, разборчиво"),
    "C_profundo": dict(pitch=0.74, merge=0.25, shelf=5.0, shelf_f=98, mud=-2.5, pres=3.0,
                       mk=4.0, echo=(80, 0.12), label="бас-профундо ★ рекомендация"),
    "D_abyss": dict(pitch=0.68, merge=0.45, shelf=6.0, shelf_f=92, mud=-3.0, pres=3.5,
                    mk=4.5, echo=(92, 0.16), label="максимально низко — бездна"),
    "E_cathedral": dict(pitch=0.72, merge=0.30, shelf=5.5, shelf_f=96, mud=-2.5, pres=2.5,
                        mk=4.0, echo=(120, 0.22), label="собор — широкий зал, кинематограф"),
}


def ffmpeg():
    import imageio_ffmpeg
    return imageio_ffmpeg.get_ffmpeg_exe()


def run(args, **kw):
    r = subprocess.run([ffmpeg(), "-y", "-v", "error", *map(str, args)],
                       capture_output=True, text=True, **kw)
    if r.returncode != 0:
        sys.exit(f"ffmpeg fail: {r.stderr[-700:]}")
    return r


def dur_s(path):
    o = subprocess.run([ffmpeg(), "-i", str(path)], capture_output=True, text=True).stderr
    m = re.search(r"Duration: (\d+):(\d+):([\d.]+)", o)
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3)) if m else 0.0


def _load(path, sr=48000):
    import numpy as np
    raw = subprocess.run([ffmpeg(), "-v", "error", "-i", str(path), "-ac", "1",
                          "-ar", str(sr), "-f", "f32le", "-"], capture_output=True).stdout
    return np.frombuffer(raw, dtype="float32").copy()


def f0_hz(path, fmin=45, fmax=420):
    """Медианный основной тон (автокорреляция) — фактическая «глубина»."""
    import numpy as np
    a = _load(path, 16000)
    sr, W, hop = 16000, 640, 320
    vals = []
    for i in range(0, len(a) - W, hop):
        fr = a[i:i + W]
        if float(np.sqrt(np.mean(fr ** 2))) < 0.02:
            continue
        fr = fr - fr.mean()
        ac = np.correlate(fr, fr, "full")[W - 1:]
        ac /= (ac[0] + 1e-9)
        lo, hi = int(sr / fmax), int(sr / fmin)
        k = int(np.argmax(ac[lo:hi])) + lo
        if ac[k] > 0.3:
            vals.append(sr / k)
    return float(np.median(vals)) if vals else 0.0


def centroid_hz(path, sr=48000):
    """Центроид спектра — метрика разборчивости: чем ниже, тем «глуше»."""
    import numpy as np
    a = _load(path, sr)
    if len(a) < 8192:
        return 0.0
    seg = a[:len(a) // 8192 * 8192].reshape(-1, 8192)
    spec = np.abs(np.fft.rfft(seg * np.hanning(8192).astype("float32"), axis=1))
    f = np.fft.rfftfreq(8192, 1 / sr)
    return float(np.median((spec * f).sum(1) / (spec.sum(1) + 1e-9)))


def peak_db(path):
    import numpy as np
    a = _load(path)
    return 20 * math.log10(max(1e-9, float(np.max(np.abs(a)))))


def normalize_peak(path, ceiling_db=-2.0):
    g = ceiling_db - peak_db(path)
    if abs(g) < 0.1:
        return
    tmp = str(path) + ".gain.wav"
    run(["-i", str(path), "-af", f"volume={g:.2f}dB", "-ar", "48000", "-ac", "1",
         "-c:a", "pcm_s16le", tmp])
    Path(tmp).replace(path)


def _timbre(p, extra_presence=0.0):
    parts = [
        "highpass=f=48:poles=2",
        f"lowshelf=g={p['shelf']}:f={p['shelf_f']}:width_type=q:w=0.9",
        f"equalizer=f=300:t=q:w=1.1:g={p['mud']}",
        f"equalizer=f=2600:t=q:w=1.4:g={p['pres'] + extra_presence}",
        "deesser=i=0.30:m=0.55",
        f"acompressor=threshold=-19dB:ratio=3:attack=15:release=200:makeup={p['mk']}:knee=2.5",
    ]
    if p["echo"]:
        d, g = p["echo"]
        parts.append(f"aecho=0.85:0.55:{d}|{int(d * 1.7)}:{g:.2f}|{g * 0.6:.2f}")
    return ",".join(parts + ["aresample=48000"])


def loudness_lufs(path):
    """Интегральная громкость по EBU R128 — только измерение."""
    r = subprocess.run([ffmpeg(), "-i", str(path), "-af", "ebur128=peak=true", "-f", "null", "-"],
                       capture_output=True, text=True).stderr
    i = r.rfind("Integrated loudness")
    m = re.search(r"I:\s+(-?[\d.]+) LUFS", r[i:])
    return float(m.group(1)) if m else -23.0


def align_loudness(path, target_lufs=-19.5, ceiling_db=-2.0, max_gain_db=3.0):
    """Линейный гейн до целевой громкости + лимитер по пику.

    Не loudnorm: никакой адаптивной нормализации по блокам, только один
    постоянный гейн, поэтому дыхание актов и кульминация остаются как смонтированы.
    """
    import numpy as np
    cur = loudness_lufs(path)
    gain_db = max(-max_gain_db, min(max_gain_db, target_lufs - cur))
    if abs(gain_db) < 0.15:
        return 0.0, cur
    a = _load(path)
    a = a * (10 ** (gain_db / 20.0))
    c = 10 ** (ceiling_db / 20.0)
    knee = c * 0.72
    over = np.abs(a) > knee
    if np.any(over):
        a[over] = np.sign(a[over]) * (knee + (c - knee) * np.tanh((np.abs(a[over]) - knee) / (c - knee)))
    tmp = str(path) + ".align.wav"
    pcm = np.clip(a, -1.0, 1.0)
    import wave
    with wave.open(tmp, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(48000)
        w.writeframes((np.clip(pcm, -1.0, 1.0) * 32767).astype("<i2").tobytes())
    Path(tmp).replace(path)
    return gain_db, cur


def build(src, dst, preset, ceiling_db=-2.0, verbose=True):
    import numpy as np
    p = PRESETS[preset]
    dst = Path(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    work = dst.with_suffix(".work.wav")

    if p["merge"] <= 0:
        run(["-i", str(src), "-af", f"rubberband=pitch={p['pitch']}:formant=preserved,"
                                    f"{_timbre(p)}", "-ar", "48000", "-ac", "1",
             "-c:a", "pcm_s16le", work])
    else:
        # --- дабл-трекинг: слой «форманты сохранены» + слой «форманты сдвинуты»
        a = dst.with_suffix(".a.wav")
        b = dst.with_suffix(".b.wav")
        run(["-i", str(src), "-af", f"rubberband=pitch={p['pitch']}:formant=preserved",
             "-ar", "48000", "-ac", "1", "-c:a", "pcm_s16le", a])
        run(["-i", str(src), "-af", f"rubberband=pitch={p['pitch']}:formant=shifted",
             "-ar", "48000", "-ac", "1", "-c:a", "pcm_s16le", b])
        # выравниваем слои по длительности (rubberband может дать разницу в кадр)
        d = min(dur_s(a), dur_s(b))
        m = p["merge"]
        fc = (f"[0:a]atrim=0:{d:.3f},asetpts=PTS-STARTPTS,volume=1.0[x];"
              f"[1:a]atrim=0:{d:.3f},asetpts=PTS-STARTPTS,volume={m:.2f}[y];"
              f"[x][y]amix=inputs=2:normalize=0,{_timbre(p)}[o]")
        run(["-i", str(a), "-i", str(b), "-filter_complex", fc, "-map", "[o]",
             "-ar", "48000", "-ac", "1", "-c:a", "pcm_s16le", work])
        a.unlink(missing_ok=True)
        b.unlink(missing_ok=True)

    normalize_peak(work, ceiling_db)
    work.replace(dst)
    if verbose:
        print(f"  {preset:12s} F0 {f0_hz(dst):5.1f} Гц · центроид {centroid_hz(dst):4.0f} Гц · "
              f"пик {peak_db(dst):5.2f} dBFS · {dst.name}")
    return dst


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--in-track", default=str(ROOT / "remotion/public/audio/voice_track-manifest.mp3"))
    ap.add_argument("--preset", default="C_profundo", choices=list(PRESETS) + ["all"])
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--outdir", default=str(TRACKS))
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--mp3", action="store_true", help="кроме wav сделать mp3 192k")
    ap.add_argument("--target-lufs", type=float, default=-19.5,
                    help="интегральная громкость дорожки (как у прежнего мастера)")
    args = ap.parse_args()

    if args.list:
        for k, v in PRESETS.items():
            print(f"{k:12s} pitch {v['pitch']:.2f}  merge {v['merge']:.2f}  {v['label']}")
        return

    names = list(PRESETS) if (args.all or args.preset == "all") else [args.preset]
    src = Path(args.in_track)
    outdir = Path(args.outdir)
    print(f"источник: {src.name} · F0 {f0_hz(src):.1f} Гц · центроид {centroid_hz(src):.0f} Гц")
    for n in names:
        out = outdir / f"voice-track-{n}.wav"
        build(src, out, n)
        g, was = align_loudness(out, target_lufs=args.target_lufs)
        if abs(g) >= 0.15:
            print(f"  {n:12s} громкость {was:.1f} -> {loudness_lufs(out):.1f} LUFS (гейн {g:+.1f} dB)")
        if args.mp3:
            run(["-i", str(out), "-c:a", "libmp3lame", "-b:a", "192k", str(out.with_suffix(".mp3"))])


if __name__ == "__main__":
    main()
