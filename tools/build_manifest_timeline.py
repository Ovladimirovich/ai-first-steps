#!/usr/bin/env python3
"""Нарезка озвучки манифеста и сборка таймлайна.

Голос записан крупными блоками (raw/gNN.mp3) по нескольку лозунгов в каждом.
Скрипт:
  1. находит паузы по тишине (RMS 25 мс окна),
  2. режет блок на N реплик (N = число лозунгов в блоке), выбирая границы
     по предсказанным пропорциям длины текста (DP, а не «самая большая дыра»),
  3. сохраняет assets/audio/voice-manifesto/<id>.mp3 с мягкими фейдами,
  4. пишет remotion/public/timing-manifest.json + subtitles/ru-manifest.srt
     + remotion/public/audio/voice_track-manifest.mp3.

usage:
  python tools/build_manifest_timeline.py
  python tools/build_manifest_timeline.py --dry-run     # только анализ пауз
"""
import argparse, array, json, math, os, re, subprocess, sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))

LINES = ROOT / "script" / "lines_manifest.json"
# --variant v01 : другой тембр (raw-v01, voice-manifesto-v01, timing-manifest-v01)
VARIANT = ""
def _d(env_key, default, *parts):
    return default
RAW = ROOT / "assets" / "audio" / "voice-manifesto" / "raw"
VOICE = ROOT / "assets" / "audio" / "voice-manifesto"
OUT_TIMING = ROOT / "remotion" / "public" / "timing-manifest.json"
OUT_SRT = ROOT / "subtitles" / "ru-manifest.srt"
OUT_TRACK = ROOT / "remotion" / "public" / "audio" / "voice_track-manifest.mp3"

FPS = 30
SR = 16000          # частота анализа
WIN_MS = 25
GAP_MIN = 0.22      # минимальная пауза-кандидат на границу
LEAD, TAIL = 0.10, 0.16
FADE = 0.035

# Какой блок каких лозунгов содержит — задано при записи, не угадывается.
BLOCKS = [
    ("g01", ["m1_01", "m1_02"]),
    ("g02", ["m1_03"]),
    ("g03", ["m2_01"]),
    ("g04", ["m2_02"]),
    ("g05", ["m2_03"]),
    ("g06", ["m3_01", "m3_02"]),
    ("g07", ["m3_03", "m3_04"]),
    ("g08", ["m3_05", "m4_01"]),
    ("g09", ["m4_02", "m4_03", "m4_04", "m4_05"]),
    ("g10", ["m5_01", "m5_02", "m5_03", "m5_04"]),
]
# Слоган, внутри которого TTS не сделал паузы, но монтажу нужны отдельные удары:
# слова-удары перечислены здесь — они получат задержку и подсветку по таймингу слов.
PUNCH_WORDS = {
    "m2_02": ["Миллиарды книг.", "Миллиарды ошибок.", "Миллиарды надежд."],
}

# Пауза ПОСЛЕ реплики (сек). Внутри сцены — дышит, между актами — кинематографично.
GAP_AFTER = {
    "m1_01": 0.55, "m1_02": 0.75, "m1_03": 1.30,      # после акта I — черный кадр
    "m2_01": 0.50, "m2_02": 0.55, "m2_03": 0.95,
    "m3_01": 0.40, "m3_02": 0.40, "m3_03": 0.40, "m3_04": 0.55, "m3_05": 0.90,
    "m4_01": 0.90, "m4_02": 0.45, "m4_03": 0.45, "m4_04": 0.45, "m4_05": 2.00,  # тишина после «Веди»
    "m5_01": 0.70, "m5_02": 1.00, "m5_03": 0.70, "m5_04": 1.20,
}
OPENING_BLACK = 1.60   # чёрный экран до первого слова
TITLE_HOLD = 7.0       # финальный титул


def ffmpeg():
    import imageio_ffmpeg
    return imageio_ffmpeg.get_ffmpeg_exe()


def pcm(path, sr=SR):
    """Моно f32-массив через ffmpeg."""
    out = subprocess.run([ffmpeg(), "-v", "error", "-i", str(path), "-ac", "1",
                          "-ar", str(sr), "-f", "s16le", "-"], capture_output=True)
    a = array.array("h")
    a.frombytes(out.stdout)
    return a


def runs_from_pcm(a, sr=SR):
    """Интервалы речи (сек) по RMS-окнам."""
    W = int(sr * WIN_MS / 1000)
    rms = []
    for i in range(0, len(a) - W, W):
        s = 0
        for x in a[i:i + W]:
            s += x * x
        rms.append(math.sqrt(s / W))
    peak = max(rms) if rms else 1
    thr = max(260.0, peak * 0.055)
    runs = []
    for i, v in enumerate(rms):
        if v > thr:
            t0, t1 = i * W / sr, (i + 1) * W / sr
            if runs and t0 - runs[-1][1] <= 0.16:
                runs[-1][1] = t1
            else:
                runs.append([t0, t1])
    # отбрасываем щелчки короче 80 мс
    return [r for r in runs if r[1] - r[0] >= 0.08]


def choose_boundaries(runs, n, texts):
    """N-1 границ по паузам, ближайших к предсказанным по длине текста долям."""
    if n <= 1:
        return []
    gaps = []
    for i in range(len(runs) - 1):
        g0, g1 = runs[i][1], runs[i + 1][0]
        if g1 - g0 >= GAP_MIN:
            gaps.append((g0, g1, (g0 + g1) / 2))
    if len(gaps) < n - 1:
        # запасной путь: равные доли по времени речи
        t0, t1 = runs[0][0], runs[-1][1]
        return [t0 + (t1 - t0) * k / n for k in range(1, n)]
    total_chars = sum(max(1, len(t)) for t in texts)
    t0, t1 = runs[0][0], runs[-1][1]
    acc, targets = 0, []
    for t in texts[:-1]:
        acc += max(1, len(t))
        targets.append(t0 + (t1 - t0) * acc / total_chars)

    # DP: выбрать n-1 пауз по возрастанию, минимизируя сумму отклонений
    INF = float("inf")
    dp = [[INF] * (n) for _ in range(len(gaps))]
    prev = [[-1] * (n) for _ in range(len(gaps))]
    for i, (_, _, mid) in enumerate(gaps):
        dp[i][1] = abs(mid - targets[0])
        for k in range(2, n):
            for j in range(i):
                if dp[j][k - 1] < INF:
                    cost = dp[j][k - 1] + abs(mid - targets[k - 1])
                    if cost < dp[i][k]:
                        dp[i][k] = cost
                        prev[i][k] = j
    best, best_cost = -1, INF
    for i in range(len(gaps)):
        if dp[i][n - 1] < best_cost:
            best, best_cost = i, dp[i][n - 1]
    chosen, k, i = [], n - 1, best
    while i >= 0 and k >= 1:
        chosen.append(gaps[i])
        i = prev[i][k] if k > 1 else -1
        k -= 1
    chosen.reverse()
    return [c[2] for c in chosen]


def cut(src, dst, t0, t1):
    d = max(0.25, t1 - t0)
    af = f"afade=t=in:st=0:d={FADE},afade=t=out:st={max(0, d - FADE):.3f}:d={FADE},highpass=f=70"
    subprocess.run([ffmpeg(), "-y", "-v", "error", "-ss", f"{t0:.3f}", "-t", f"{d:.3f}",
                    "-i", str(src), "-af", af, "-ac", "1", "-ar", "48000",
                    "-c:a", "libmp3lame", "-b:a", "128k", str(dst)], check=True)
    return d


def mp3_dur(path):
    o = subprocess.run([ffmpeg(), "-i", str(path)], capture_output=True, text=True).stderr
    m = re.search(r"Duration: (\d+):(\d+):([\d.]+)", o)
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="только показать найденные паузы и границы")
    ap.add_argument("--variant", default="", help="суффикс альтернативного тембра: raw-v01 -> v01")
    ap.add_argument("--out-timing", default="", help="куда писать timing json")
    args = ap.parse_args()

    by_id = {l["id"]: l for l in json.loads(LINES.read_text(encoding="utf-8"))}
    placed = []

    global RAW, VOICE, OUT_TIMING, OUT_SRT, OUT_TRACK
    if args.variant:
        v = args.variant
        RAW = RAW.with_name(f"raw-{v}")
        VOICE = VOICE.with_name(f"voice-manifesto-{v}")
        OUT_TIMING = OUT_TIMING.with_name(f"timing-manifest-{v}.json")
        OUT_SRT = OUT_SRT.with_name(f"ru-manifest-{v}.srt")
        OUT_TRACK = OUT_TRACK.with_name(f"voice_track-manifest-{v}.mp3")
    if args.out_timing:
        OUT_TIMING = Path(args.out_timing)

    for b, ids in BLOCKS:
        src = RAW / f"{b}.mp3"
        if not src.exists():
            print(f"! нет {src}", file=sys.stderr)
            continue
        block_lines = [by_id[i] for i in ids]
        best_n = len(block_lines)
        runs = runs_from_pcm(pcm(src))
        speech = runs[-1][1] - runs[0][0]
        bounds = choose_boundaries(runs, best_n, [l["text"] for l in block_lines])
        edges = [runs[0][0]] + bounds + [runs[-1][1]]
        print(f"{b}: {speech:.2f}s речи, лозунгов {best_n}, границы "
              f"{[round(e, 2) for e in edges]}")
        if args.dry_run:
            continue
        for k, ln in enumerate(block_lines):
            s = max(0.0, edges[k] - LEAD)
            e = min(mp3_dur(src), edges[k + 1] + TAIL)
            d = cut(src, VOICE / f"{ln['id']}.mp3", s, e)
            placed.append({**ln, "dur": round(d, 3)})

    if args.dry_run:
        print("dry-run, файлы не пишутся")
        return

    missing = [i for i in by_id if i not in {p["id"] for p in placed}]
    if missing:
        print(f"! не озвучены: {missing}", file=sys.stderr)
        sys.exit(2)

    # --- таймлайн ---
    t = OPENING_BLACK
    out = []
    for ln in placed:
        out.append({**ln, "start": round(t, 3), "end": round(t + ln["dur"], 3)})
        t += ln["dur"] + GAP_AFTER.get(ln["id"], 0.5)
    total = round(t + TITLE_HOLD, 3)

    acts = []
    for a in range(1, 6):
        ls = [l for l in out if l["scene"].startswith(f"{a}.")]
        if ls:
            acts.append({"act": a, "start": ls[0]["start"],
                         "end": ls[-1]["end"] + GAP_AFTER.get(ls[-1]["id"], 0.5)})

    data = {"fps": FPS, "total": total, "lines": out, "acts": acts,
            "title_hold": TITLE_HOLD, "opening_black": OPENING_BLACK,
            "title": "ЭРА ЧЕЛОВЕКА", "subtitle": "начинается с тебя"}
    OUT_TIMING.parent.mkdir(parents=True, exist_ok=True)
    OUT_TIMING.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"timing: {len(out)} реплик, {total:.1f}s = {int(total // 60)}:{total % 60:04.1f} -> {OUT_TIMING.relative_to(ROOT)}")

    # --- srt ---
    def ts(x):
        h, m, s = int(x // 3600), int(x % 3600 // 60), x % 60
        return f"{h:02}:{m:02}:{int(s):02},{int(s * 1000 % 1000):03}"
    OUT_SRT.parent.mkdir(parents=True, exist_ok=True)
    with OUT_SRT.open("w", encoding="utf-8") as fh:
        for i, l in enumerate(out, 1):
            fh.write(f"{i}\n{ts(l['start'])} --> {ts(l['end'])}\n{l['text']}\n\n")
    print(f"srt: {len(out)} cues -> {OUT_SRT.relative_to(ROOT)}")

    # --- дорога голоса ---
    FF = ffmpeg()
    inputs = sum([["-i", str(VOICE / f"{l['id']}.mp3")] for l in out], [])
    fc = "".join(f"[{i}:a]adelay={int(l['start'] * 1000)}|{int(l['start'] * 1000)}[a{i}];"
                 for i, l in enumerate(out))
    fc += "".join(f"[a{i}]" for i in range(len(out)))
    fc += f"amix=inputs={len(out)}:normalize=0,loudnorm=I=-16:TP=-1.5:LRA=11[o]"
    OUT_TRACK.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run([FF, "-y", "-v", "error", *inputs, "-filter_complex", fc,
                    "-t", f"{total:.2f}", "-map", "[o]", "-c:a", "libmp3lame",
                    "-b:a", "160k", str(OUT_TRACK)], check=True)
    print(f"voice track: {mp3_dur(OUT_TRACK):.1f}s {OUT_TRACK.stat().st_size / 1024 / 1024:.1f}MB -> {OUT_TRACK.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
